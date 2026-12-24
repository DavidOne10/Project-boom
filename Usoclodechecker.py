"""WTI CLODE TEST - rottura MM40, ritest e ripartenza con RSI.
Stop largo (livello, MM o volatilità); target sul livello o sull'escursione possibile.
  python usoclodechecker_mm.py          controllo (ogni 15 minuti)
  python usoclodechecker_mm.py --test   prova Telegram
"""
import os
import sys
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID")
ALPACA_KEY = os.environ.get("ALPACA_API_KEY") or os.environ.get("API_KEY")
ALPACA_SECRET = os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("SECRET_KEY")

# ---------- MOTORE ----------

NY = "America/New_York"
BAR = pd.Timedelta("15min")
WINDOW_START, WINDOW_END = time(9, 45), time(12, 30)   # chiusura candela, New York
MIN_RR, MAX_RR = 1.0, 3.0


def prepare(raw):
    df = raw.copy()
    df.index = pd.DatetimeIndex(pd.to_datetime(df.index, utc=True)).tz_convert(NY)
    df = df.sort_index()
    df = df[(df.index.time >= time(9, 30)) & (df.index.time < time(16, 0))].copy()
    c = df["close"]
    for n in (20, 40, 200):
        df[f"ma{n}"] = c.rolling(n).mean()
    df["atr"] = (df["high"] - df["low"]).rolling(20).mean()
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 20, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 20, adjust=False).mean()
    df["rsi"] = 100 - 100 / (1 + gain / loss)

    day = pd.Series(df.index.date, index=df.index)
    g = df.groupby(day.values)
    ranges = g["high"].max() - g["low"].min()
    df["adr"] = day.map(ranges.shift().rolling(14, min_periods=5).mean())  # escursione tipica
    df["used"] = g["high"].cummax() - g["low"].cummin()                     # già percorsa oggi

    h = c.resample("1h", offset="30min").last().dropna()
    ma = h.rolling(40).mean()
    trend = pd.Series(0, index=h.index)
    trend[(h > ma) & (ma > ma.shift())] = 1
    trend[(h < ma) & (ma < ma.shift())] = -1
    trend.index = trend.index + pd.Timedelta("1h")
    df["trend"] = trend.reindex(df.index + BAR, method="ffill").to_numpy()

    hi, lo = df["high"], df["low"]
    df["top"] = hi == hi.rolling(7, center=True).max()
    df["bottom"] = lo == lo.rolling(7, center=True).min()
    return df


class Market:
    """Colonne come array, per calcoli veloci."""
    def __init__(self, df):
        self.df, self.index = df, df.index
        self.n = len(df)
        for col in df.columns:
            if col in ("open", "high", "low", "close", "atr", "rsi", "adr", "used",
                       "trend", "ma20", "ma40", "ma200", "top", "bottom"):
                setattr(self, col, df[col].to_numpy())
        self.closed = [(t + BAR).time() for t in df.index]

    def levels(self, i):
        """Zone con almeno 3 inversioni nelle ultime 192 candele, già confermate."""
        a, b = max(0, i - 192), i - 2
        prices = np.sort(np.r_[self.high[a:b][self.top[a:b]], self.low[a:b][self.bottom[a:b]]])
        width = self.atr[i]
        found, group = [], []
        for p in prices:
            if group and p - group[0] > width:
                if len(group) >= 3:
                    found.append(sum(group) / len(group))
                group = []
            group.append(p)
        if len(group) >= 3:
            found.append(sum(group) / len(group))
        return found


def plan(m, i, s, n):
    """Stop, target e RR. Ritorna (piano, motivo dello scarto)."""
    c, atr = m.close[i], m.atr[i]
    ma = getattr(m, f"ma{n}")[i]
    min_dist = max(2.25 * atr, 0.009 * c)          # volatilità: spazio minimo allo stop
    levels = m.levels(i)

    behind = [x for x in levels if s * (c - x) > 0]
    stop_from = "livello statico"
    base = (max(behind) if s == 1 else min(behind)) if behind else None
    if base is None or s * (c - base) + 0.25 * atr < atr:
        base, stop_from = ma, f"MM{n}"             # livello assente o troppo vicino
    dist = s * (c - base) + 0.25 * atr
    if dist < min_dist:
        dist, stop_from = min_dist, "volatilità"
    if dist > max(5 * atr, 2 * min_dist):
        return None, "stop troppo lontano"

    if not m.adr[i] > 0:
        return None, "storico insufficiente"
    reward = max(m.adr[i] - m.used[i], 0.35 * m.adr[i])   # estensione ancora possibile
    target_from = "escursione giornaliera"
    ahead = [s * (x - c) for x in levels if s * (x - c) > 0]
    if ahead and min(ahead) - 0.1 * atr < reward:
        reward, target_from = min(ahead) - 0.1 * atr, "livello statico"
    rr = reward / dist
    if rr < MIN_RR:
        return None, f"RR {rr:.2f} troppo basso"
    reward = min(reward, MAX_RR * dist)
    return {"sign": s, "entry": c, "stop": c - s * dist, "target": c + s * reward,
            "rr": reward / dist, "stop_from": stop_from, "target_from": target_from,
            "rsi": m.rsi[i]}, ""


def retest(m, i):
    """Rottura della MM40, ritest della media, ripartenza con RSI oltre 50."""
    ma = m.ma40
    for k in range(i - 2, i - 13, -1):
        if m.close[k] > ma[k] and m.close[k - 1] <= ma[k - 1]:
            sign = 1
        elif m.close[k] < ma[k] and m.close[k - 1] >= ma[k - 1]:
            sign = -1
        else:
            continue
        tol = 0.25 * m.atr[i]
        if any(sign * (m.close[j] - ma[j]) < -tol for j in range(k, i)):
            return 0  # è rientrato: falsa rottura
        edge = m.low if sign == 1 else m.high
        tested = any(sign * (edge[j] - ma[j]) <= tol for j in range(k + 1, i))
        previous = m.high[i - 1] if sign == 1 else m.low[i - 1]
        restart = sign * (m.close[i] - previous) > 0 and sign * (m.close[i] - ma[i]) > 0
        rsi_ok = 50 < m.rsi[i] < 65 if sign == 1 else 35 < m.rsi[i] < 50
        return sign if tested and restart and rsi_ok else 0
    return 0


def signal(m, i):
    sign = retest(m, i)
    if not sign:
        return None, "nessuna rottura con ritest"
    return plan(m, i, sign, 40)


# ---------- BOT ----------
def log(text):
    print(text, flush=True)


def send_telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log(f"⚠️ Credenziali Telegram non trovate. Messaggio non inviato:\n{message}")
        return False
    try:
        res = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                            json={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=15)
        if res.status_code == 200:
            log("✅ Messaggio Telegram inviato!")
            return True
        log(f"❌ Errore Telegram: {res.text}")
    except requests.RequestException as e:
        log(f"❌ Errore connessione Telegram: {type(e).__name__}")
    return False


def download(now):
    from alpaca.data.enums import DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    request = StockBarsRequest(symbol_or_symbols="USO",
                               timeframe=TimeFrame(15, TimeFrameUnit.Minute),
                               start=now - timedelta(days=60), feed=DataFeed.IEX)
    df = StockHistoricalDataClient(ALPACA_KEY, ALPACA_SECRET).get_stock_bars(request).df
    return df.xs("USO") if isinstance(df.index, pd.MultiIndex) else df


def build_message(p, closed_at):
    c = p["entry"]
    side = "LONG 📈" if p["sign"] == 1 else "SHORT 📉"
    stop_pct = 100 * abs(c - p["stop"]) / c
    target_pct = 100 * abs(p["target"] - c) / c
    rome = closed_at.astimezone(ZoneInfo("Europe/Rome"))
    return (f"🧪 WTI CLODE TEST: {side} (USO)\n"
            f"🕒 Candela chiusa alle {rome:%H:%M}\n"
            f"📌 Ingresso circa {c:.2f} | RSI {p['rsi']:.0f}\n"
            f"🛑 Stop {p['stop']:.2f} ({stop_pct:.2f}%) - da {p['stop_from']}\n"
            f"🎯 Target {p['target']:.2f} ({target_pct:.2f}%) - da {p['target_from']}\n"
            f"⚖️ RR 1:{p['rr']:.2f}\n"
            f"⏰ Chiudi entro le 22:00\n"
            f"Sul WTI usa le stesse percentuali dal tuo prezzo. Solo demo.")


def check(now):
    now = pd.Timestamp(now).tz_convert(NY)
    log(f"\n🧪 [{now.astimezone(ZoneInfo('Europe/Rome')):%d/%m %H:%M} ora italiana] WTI CLODE TEST...")
    if now.weekday() >= 5:
        log("🌙 Weekend: mercato chiuso.")
        return
    if not WINDOW_START <= now.time() <= time(12, 44):
        log("⏸️ Fuori dalla finestra 15:45-18:30.")
        return
    if not ALPACA_KEY or not ALPACA_SECRET:
        log("❌ Alpaca API Keys mancanti.")
        return

    df = prepare(download(now))
    df = df[df.index + BAR <= now]
    if len(df) < 300 or now - (df.index[-1] + BAR) > pd.Timedelta("14min"):
        log("⏳ Nessuna candela recente.")
        return
    m = Market(df)
    i = m.n - 1
    log(f"📊 USO {m.close[i]:.2f} | MM40 {m.ma40[i]:.2f} | RSI {m.rsi[i]:.1f} | ATR {m.atr[i]:.2f}")
    levels = sorted(sorted(m.levels(i), key=lambda x: abs(x - m.close[i]))[:4])
    log("📐 Livelli vicini: " + (", ".join(f"{x:.2f}" for x in levels) or "nessuno"))

    plan_now, reason = signal(m, i)
    if not plan_now or not WINDOW_START <= m.closed[i] <= WINDOW_END:
        log(f"⚖️ Nessun segnale: {reason or 'fuori finestra'}.")
        return
    # solo il primo segnale della giornata (senza bisogno di file su Render)
    for k in range(i - 1, 0, -1):
        if df.index[k].date() != now.date():
            break
        if WINDOW_START <= m.closed[k] <= WINDOW_END and signal(m, k)[0]:
            log("ℹ️ Segnale di oggi già dato. Saltato.")
            return
    send_telegram(build_message(plan_now, df.index[i] + BAR))


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(0 if send_telegram("🧪 WTI CLODE TEST — TELEGRAM OPERATIVO") else 1)
    try:
        check(datetime.now(ZoneInfo("America/New_York")))
    except Exception as e:
        log(f"❌ Errore durante la scansione: {type(e).__name__}: {e}")
        sys.exit(1)
