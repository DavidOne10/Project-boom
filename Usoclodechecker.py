"""WTI CLODE TEST - rottura MM40 a 15m col trend orario, RSI(20) e livelli statici.
I prezzi sono convertiti in valori WTI. Avvisi su Telegram.
  python usoclodechecker_mm.py          controllo (ogni 15 minuti)
  python usoclodechecker_mm.py --test   prova Telegram
"""
import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

# --- 1. CONFIGURAZIONE ---
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID")
ALPACA_KEY = os.environ.get("ALPACA_API_KEY") or os.environ.get("API_KEY")
ALPACA_SECRET = os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("SECRET_KEY")

TZ = "Europe/Rome"
CACHE_FILE = "sent_alerts.json"
RR = 1.25            # target massimo
SWING = 8            # stop sul minimo/massimo delle ultime 8 candele
LOOKBACK = 192       # candele in cui cercare i livelli
WING = 3
MIN_TOUCHES = 3
ZONE = 1.0
BAR = pd.Timedelta("15min")
# finestra dei segnali: orario italiano di chiusura della candela
WINDOW_START, WINDOW_END = time(15, 45), time(18, 30)


def log(text):
    print(text, flush=True)


# --- 2. TELEGRAM ---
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


# --- 3. DATI ---
def download_uso():
    from alpaca.data.enums import DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    request = StockBarsRequest(
        symbol_or_symbols="USO", timeframe=TimeFrame(15, TimeFrameUnit.Minute),
        start=datetime.now(timezone.utc) - timedelta(days=45), feed=DataFeed.IEX)
    df = StockHistoricalDataClient(ALPACA_KEY, ALPACA_SECRET).get_stock_bars(request).df
    return df.xs("USO") if isinstance(df.index, pd.MultiIndex) else df


def wti_ratio(uso):
    """WTI = USO x rapporto, calcolato sulle ultime candele in comune."""
    cl = yf.download("CL=F", period="5d", interval="15m", progress=False,
                     auto_adjust=False, multi_level_index=False)["Close"]
    cl.index = pd.to_datetime(cl.index, utc=True)
    u = uso["close"].copy()
    u.index = pd.to_datetime(u.index, utc=True)
    both = pd.concat([cl, u], axis=1, join="inner").dropna()
    if len(both) < 5:
        raise RuntimeError("dati insufficienti per il rapporto WTI/USO (Yahoo)")
    return float((both.iloc[:, 0] / both.iloc[:, 1]).tail(20).median())


# --- 4. INDICATORI E LIVELLI ---
def prepare(raw, ratio):
    df = raw.copy()
    df.index = pd.to_datetime(df.index, utc=True)
    df = df[~df.index.duplicated()].sort_index()
    df = df[df["volume"] > 0]
    for col in ("open", "high", "low", "close"):
        df[col] = df[col] * ratio
    df = df.tz_convert(TZ)

    close = df["close"]
    df["ma40"] = close.rolling(40).mean()
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 20, adjust=False, min_periods=20).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 20, adjust=False, min_periods=20).mean()
    df["rsi"] = 100 - 100 / (1 + gain / loss)

    # trend orario: conta solo l'ultima ora già chiusa
    h = close.tz_convert("UTC").resample("1h").last().dropna()
    ma = h.rolling(40).mean()
    trend = pd.Series(0, index=h.index)
    trend[(h > ma) & (ma > ma.shift())] = 1
    trend[(h < ma) & (ma < ma.shift())] = -1
    trend.index = trend.index + pd.Timedelta("1h")
    closed_at = df.index.tz_convert("UTC") + BAR
    df["trend"] = trend.reindex(closed_at, method="ffill").to_numpy()
    return df


def find_levels(df):
    """Zone dove il prezzo ha girato almeno 3 volte (solo punti già confermati)."""
    i = len(df) - 1
    n = 2 * WING + 1
    h, l = df["high"], df["low"]
    top = (h == h.rolling(n, center=True).max()).to_numpy()
    bottom = (l == l.rolling(n, center=True).min()).to_numpy()
    pos = np.r_[np.flatnonzero(top), np.flatnonzero(bottom)]
    price = np.r_[h.to_numpy()[top], l.to_numpy()[bottom]]
    recent = price[(pos >= i - LOOKBACK) & (pos <= i - WING)]
    width = ZONE * (h - l).iloc[-20:].mean()

    found, group = [], []
    for p in np.sort(recent):
        if group and p - group[0] > width:
            if len(group) >= MIN_TOUCHES:
                found.append(float(sum(group) / len(group)))
            group = []
        group.append(p)
    if len(group) >= MIN_TOUCHES:
        found.append(float(sum(group) / len(group)))
    return found


# --- 5. SEGNALE ---
def evaluate(df):
    """Valuta l'ultima candela. Ritorna (segnale, motivo)."""
    bar, prev = df.iloc[-1], df.iloc[-2]
    if not WINDOW_START <= (df.index[-1] + BAR).time() <= WINDOW_END:
        return None, "fuori dalla finestra 15:45-18:30"
    c = bar["close"]
    if c > bar["ma40"] and prev["close"] <= prev["ma40"]:
        sign = 1
    elif c < bar["ma40"] and prev["close"] >= prev["ma40"]:
        sign = -1
    else:
        return None, "nessuna rottura della MM40"
    side = "LONG" if sign == 1 else "SHORT"
    if bar["trend"] != sign:
        return None, f"rottura {side} contro il trend orario"
    if not (50 < bar["rsi"] < 70 if sign == 1 else 30 < bar["rsi"] < 50):
        return None, f"rottura {side} scartata dall'RSI ({bar['rsi']:.0f})"

    window = df.iloc[-SWING:]
    stop = float(window["low"].min() if sign == 1 else window["high"].max())
    risk = sign * (c - stop)
    if risk < 0.10:
        return None, "stop troppo vicino"
    reward, level = risk * RR, None
    ahead = [x for x in find_levels(df) if sign * (x - c) > 0]
    if ahead:
        nearest = min(ahead, key=lambda x: sign * (x - c))
        if sign * (nearest - c) < 0.5 * risk:
            return None, f"rottura {side}: livello {nearest:.2f} troppo vicino"
        if sign * (nearest - c) < reward:
            reward, level = sign * (nearest - c), nearest
    return {"sign": sign, "side": side, "entry": float(c), "stop": stop, "risk": float(risk),
            "reward": float(reward), "level": level, "rsi": float(bar["rsi"])}, "segnale"


def build_message(s, closed_at, ratio):
    target = s["entry"] + s["sign"] * s["reward"]
    kind = "sul livello" if s["level"] is not None else "1,25R"
    arrow = "📈" if s["sign"] == 1 else "📉"
    return (f"🧪 WTI CLODE TEST: {s['side']} {arrow} (da USO)\n"
            f"🕒 Candela chiusa alle {closed_at:%H:%M}\n"
            f"📌 Ingresso circa {s['entry']:.2f}\n"
            f"🛑 Stop {s['stop']:.2f} ({s['risk']:.2f} $)\n"
            f"🎯 Target {target:.2f} ({s['reward']:.2f} $, {kind})\n"
            f"📊 RSI {s['rsi']:.0f} | rapporto {ratio:.4f}\n"
            f"Usa le distanze in $ dal tuo prezzo reale.")


# --- 6. SCANSIONE ---
def check_uso():
    now = pd.Timestamp.now(tz=TZ)
    log(f"\n🧪 [{now:%d/%m %H:%M} ora italiana] WTI CLODE TEST - scansione USO 15m...")
    if now.weekday() >= 5:
        log("🌙 Weekend: mercato chiuso. Scansione saltata.")
        return
    if not ALPACA_KEY or not ALPACA_SECRET:
        log("❌ Alpaca API Keys mancanti. Scansione saltata.")
        return

    uso = download_uso()
    ratio = wti_ratio(uso)
    df = prepare(uso, ratio)
    df = df[df.index + BAR <= now]
    if len(df) < 250:
        log(f"⚠️ Dati insufficienti: {len(df)} candele.")
        return
    closed_at = df.index[-1] + BAR
    if now - closed_at > pd.Timedelta("14min"):
        log(f"⏳ Nessuna candela recente (ultima chiusa: {closed_at:%d/%m %H:%M}).")
        return

    bar = df.iloc[-1]
    trend = {1: "RIALZISTA", -1: "RIBASSISTA"}.get(bar["trend"], "NEUTRO")
    log(f"📊 USO {bar['close'] / ratio:.2f} -> WTI {bar['close']:.2f} | MM40: {bar['ma40']:.2f} | "
        f"RSI: {bar['rsi']:.1f} | Trend 1h: {trend} | candela {closed_at:%H:%M}")
    levels = find_levels(df)
    near = sorted(levels, key=lambda x: abs(x - bar["close"]))[:4]
    log("📐 Livelli vicini: " + (", ".join(f"{x:.2f}" for x in sorted(near)) or "nessuno"))

    signal, reason = evaluate(df)
    if signal is None:
        log(f"⚖️ Nessun segnale: {reason}.")
        return

    cache = {}
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE) as f:
                cache = json.load(f)
        except (OSError, ValueError):
            pass
    if cache.get("uso_last") == str(closed_at):
        log("ℹ️ Segnale già inviato. Saltato.")
        return
    log(f"🚨 Segnale {signal['side']} trovato.")
    if send_telegram(build_message(signal, closed_at, ratio)):
        cache["uso_last"] = str(closed_at)
        with open(CACHE_FILE, "w") as f:
            json.dump(cache, f)


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(0 if send_telegram("🧪 WTI CLODE TEST — TELEGRAM OPERATIVO") else 1)
    try:
        check_uso()
    except Exception as e:
        log(f"❌ Errore durante la scansione: {type(e).__name__}: {e}")
        sys.exit(1)
