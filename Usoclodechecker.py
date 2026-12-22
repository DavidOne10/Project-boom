"""Segnale ORB 15m su USO, inviato su Telegram.
Uso: python segnale_uso.py          (da eseguire ogni 15 minuti, in orario di Wall Street)
     python segnale_uso.py --test   (prova Telegram)
"""
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests

SYMBOL = "USO"
NY = ZoneInfo("America/New_York")
CACHE_FILE = "sent_alerts.json"
DIST_THRESHOLD = 1.50
BAR = timedelta(minutes=15)
MAX_DELAY = timedelta(minutes=14)  # scarta segnali più vecchi di così
# Giornate con chiusura alle 13:00: aggiorna l'elenco ogni anno
EARLY_CLOSES = {date(2026, 11, 27), date(2026, 12, 24)}

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID")


def send_telegram(message):
    """Ritorna True solo se Telegram ha accettato il messaggio."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("❌ Token o chat ID Telegram mancanti.")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"},
            timeout=15,
        )
        if r.ok:
            return True
        print(f"❌ Errore Telegram {r.status_code}: {r.text}")
    except requests.RequestException as e:
        # non stampo l'eccezione intera: contiene l'URL con il token
        print(f"❌ Errore connessione Telegram: {type(e).__name__}")
    return False


def load_cache():
    try:
        with open(CACHE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def download_bars(now):
    from alpaca.data.enums import DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    key = os.environ.get("ALPACA_API_KEY") or os.environ.get("API_KEY")
    secret = os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("SECRET_KEY")
    if not key or not secret:
        raise RuntimeError("chiavi Alpaca mancanti")
    request = StockBarsRequest(
        symbol_or_symbols=SYMBOL,
        timeframe=TimeFrame(15, TimeFrameUnit.Minute),
        start=now - timedelta(days=45),
        feed=DataFeed.IEX,
    )
    df = StockHistoricalDataClient(key, secret).get_stock_bars(request).df
    if isinstance(df.index, pd.MultiIndex):
        df = df.xs(SYMBOL)
    return df


def prepare(df, now):
    """Solo candele chiuse della sessione regolare, con gli indicatori."""
    df = df.tz_convert(NY).sort_index()
    df = df[(df.index.time >= time(9, 30)) & (df.index.time < time(16, 0))]
    early = pd.Series(df.index.date, index=df.index).isin(EARLY_CLOSES)
    df = df[~(early.to_numpy() & (df.index.time >= time(13, 0)))]
    df = df[df.index + BAR <= now].copy()

    df["EMA200"] = df["close"].ewm(span=200, adjust=False).mean()
    df["SMA50"] = df["close"].rolling(50).mean()
    delta = df["close"].diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    df["RSI"] = 100 - 100 / (1 + gain / loss)
    return df


def find_signal(df, now):
    if len(df) < 200:
        print(f"⚠️ Storico insufficiente: {len(df)} candele.")
        return None
    today = df[df.index.date == now.date()]
    if len(today) < 2 or today.index[0].time() != time(9, 30):
        print("⏳ Range di apertura o candele successive non ancora disponibili.")
        return None
    bar, prev = today.iloc[-1], today.iloc[-2]
    if now - (today.index[-1] + BAR) > MAX_DELAY:
        print("⏳ Ultima candela troppo vecchia: nessun segnale.")
        return None

    orb_high, orb_low = today["high"].iloc[0], today["low"].iloc[0]
    c, prev_c = bar["close"], prev["close"]
    ema200, sma50, rsi = bar["EMA200"], bar["SMA50"], bar["RSI"]
    print(f"📊 {SYMBOL}: {c:.2f} | ORB {orb_low:.2f}-{orb_high:.2f} | RSI {rsi:.1f}")

    if not 25 <= rsi <= 75:
        return None
    if c > orb_high and prev_c <= orb_high and c > ema200 and c > sma50:
        direction, level = "LONG", orb_high
    elif c < orb_low and prev_c >= orb_low and c < ema200 and c < sma50:
        direction, level = "SHORT", orb_low
    else:
        return None

    # Stesse regole di prima: il messaggio mostra direttamente cosa fare
    opposite = "SHORT" if direction == "LONG" else "LONG"
    stretched = abs(c - sma50) >= DIST_THRESHOLD
    extreme = rsi > 70 if direction == "LONG" else rsi < 30
    aligned = c > sma50 > ema200 if direction == "LONG" else c < sma50 < ema200
    if extreme and stretched:
        action = f"*ENTRA {opposite}* (REVERSE contro la rottura)"
    elif 40 <= rsi <= 60 and aligned:
        action = f"*ENTRA {direction}* (FOLLOW)"
    else:
        action = "*NESSUN INGRESSO* (neutro)"

    close_time = today.index[-1] + BAR
    message = (
        f"🚨 *USO ORB 15M*\n\n"
        f"🎯 Operatività: {action}\n"
        f"📐 Rottura: {direction} di `{level:.2f}`\n"
        f"📌 Chiusura candela: `{c:.2f}` alle {close_time:%H:%M} di New York\n"
        f"📊 EMA200 `{ema200:.2f}` | SMA50 `{sma50:.2f}` | RSI `{rsi:.1f}`"
    )
    return direction, message


def run(now, loader=download_bars):
    if now.weekday() >= 5:
        print("🌙 Mercato chiuso.")
        return
    signal = find_signal(prepare(loader(now), now), now)
    if signal is None:
        print("⚖️ Nessun nuovo segnale.")
        return
    direction, message = signal
    cache = load_cache()
    key, today = f"{SYMBOL}_{direction}", now.strftime("%Y-%m-%d")
    if cache.get(key) == today:
        print("ℹ️ Segnale già inviato oggi.")
        return
    if send_telegram(message):
        cache[key] = today
        with open(CACHE_FILE, "w") as f:
            json.dump(cache, f)


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(0 if send_telegram("🧪 *TEST - Telegram operativo*") else 1)
    run(datetime.now(NY))
