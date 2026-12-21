import os
import json
import requests
import pandas as pd
import numpy as np
from datetime import datetime
import pytz
import yfinance as yf

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID")
TIMEZONE = pytz.timezone("Europe/Rome")
STATE_FILE = "mib_state.json"
MIB_OFFSET = +225  # Differenza fissa per Plus500 (da verificare all'apertura)

# Parametri operativi e Money Management (15m)
SPIKE_LOOKBACK = 3        # Ultime 3 candele chiuse (inclusa candela di segnale)
SL_BUFFER_PTS = 10.0      # Buffer minimo in punti oltre la spike
SL_ATR_BUFFER_MULT = 0.2  # Buffer adattivo minimo in quota ATR
TP_ATR_MULT = 3.0         # Estensione target base su ATR(14)
MIN_RR = 1.25             # Rapporto Rischio/Rendimento minimo richiesto (1:1.25)
TOLERANCE_ATR_MULT = 0.3  # Tolleranza massima ingresso su ATR

# Parametri filtro contesto MA(100)
MA100_PERIOD = 100
MA100_SLOPE_LOOKBACK = 4  # Barre a 15m per valutare inclinazione MA(100)
MA100_TEST_LOOKBACK = 4   # Barre precedenti per rilevare test/respinta su MA(100)

# Parametri anti-eccesso e anti-doppio segnale sulle CONTINUAZIONI
MAX_RSI_CONT_LONG = 66.0        # Tetto massimo RSI per continuazione LONG
MIN_RSI_CONT_SHORT = 0.0        # 0.0 per non tagliare gli SHORT con RSI basso
COOLDOWN_BARS_SAME_DIR = 2    # Candele a 15m di attesa prima di ripetere continuazione stessa dir.

# Parametri identificativi setup 1K (60gg)
ADX_PERIOD = 14
MIN_ADX_1K = 22.0
ATR_MA_PERIOD = 20
MIN_ATR_RATIO20_1K = 1.05

# ==============================================================================
# CONFIGURAZIONE MODIFICABILE - SEGNALE MTF_15M_1H (TP SOLO SU ATR)
# ==============================================================================
MTF_15M_1H_CONFIG = {
    "enabled": True,
    "tipo_segnale": "MTF_15M_1H",
    "cooldown_bars": 2,                   # Candele 15m di attesa dedicate a MTF_15M_1H
    "min_hour_start": (10, 0),            # Nessun segnale prima delle 10:00

    # Innesco 15m e guardia candela
    "rsi_short_max": 50.0,
    "rsi_long_min": 50.0,
    "rsi_long_max": 68.0,
    "block_short_on_green_candle": True,  # Evita SHORT su candela 15m verde (Close > Open)
    "block_long_on_red_candle": True,     # Evita LONG su candela 15m rossa (Close < Open)

    # Verifica 1h (anti-contro-trend e margine verso media 1h)
    "use_h1_check": True,
    "h1_ema_fast": 9,
    "h1_ema_slow": 21,
    "h1_ema_anchor": 100,                 # Riferimento area media 1h (es. ~49900)
    "h1_rsi_short_max": 55.0,             # Su SHORT 15m, blocca se 1h è troppo rialzista
    "h1_rsi_long_min": 45.0,              # Su LONG 15m, blocca se 1h è troppo ribassista
    "check_h1_margin": True,              # Controlla margine disponibile verso media 1h
    "min_h1_margin_vs_risk": 1.25,        # Margine verso ostacolo 1h / rischio SL

    # TP basato SOLO su ATR (senza range di ieri) + controllo R:R
    "tp_atr_mult": 1.50,                  # TP base = tp_atr_mult * ATR(14) 15m
    "min_tp_atr_mult": 0.80,              # Minimo fattibile intraday in multipli di ATR
    "max_tp_atr_mult": 1.80,              # Tetto intraday per evitare target esorbitanti

    # Avvisi automatici su blocco guardrail
    "notify_blocked_telegram": False,     # Metti True se vuoi anche l'avviso su Telegram oltre al log
}


def send_telegram(message):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        print("⚠️ Credenziali Telegram mancanti.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": message, "parse_mode": "Markdown"}
    try:
        response = requests.post(url, json=payload, timeout=10)
        if response.status_code == 200:
            print("✅ Messaggio Telegram inviato con successo!")
            return True
        print(f"❌ Errore Telegram ({response.status_code}): {response.text}")
        return False
    except Exception as e:
        print(f"❌ Eccezione nell'invio Telegram: {e}")
        return False


def _load_state_data():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                data = json.load(f)
                saved_date = data.get("date")
                today_str = datetime.now(TIMEZONE).strftime('%Y-%m-%d')
                if saved_date != today_str:
                    return None
                return data
        except Exception:
            pass
    return None


def get_last_state():
    data = _load_state_data()
    if data is None:
        if os.path.exists(STATE_FILE):
            print("🔄 Nuovo giorno rilevato: reset dello stato precedente.")
        return None
    return data.get("signal")


def get_last_continuation_info():
    data = _load_state_data()
    if not data:
        return None, None
    cont_dir = data.get("last_cont_signal")
    cont_candle_iso = data.get("last_cont_candle")
    if not cont_dir or not cont_candle_iso:
        return None, None
    try:
        cont_dt = datetime.fromisoformat(cont_candle_iso)
        if cont_dt.tzinfo is None:
            cont_dt = TIMEZONE.localize(cont_dt)
        else:
            cont_dt = cont_dt.astimezone(TIMEZONE)
        return cont_dir, cont_dt
    except Exception:
        return None, None


def get_last_mtf_info():
    data = _load_state_data()
    if not data:
        return None, None
    mtf_dir = data.get("last_mtf_signal")
    mtf_candle_iso = data.get("last_mtf_candle")
    if not mtf_dir or not mtf_candle_iso:
        return None, None
    try:
        mtf_dt = datetime.fromisoformat(mtf_candle_iso)
        if mtf_dt.tzinfo is None:
            mtf_dt = TIMEZONE.localize(mtf_dt)
        else:
            mtf_dt = mtf_dt.astimezone(TIMEZONE)
        return mtf_dir, mtf_dt
    except Exception:
        return None, None


def save_state(signal, tipo_segnale=None, candle_dt=None):
    try:
        today_str = datetime.now(TIMEZONE).strftime('%Y-%m-%d')
        existing = _load_state_data() or {}

        last_cont_signal = existing.get("last_cont_signal")
        last_cont_candle = existing.get("last_cont_candle")
        last_mtf_signal = existing.get("last_mtf_signal")
        last_mtf_candle = existing.get("last_mtf_candle")

        if tipo_segnale == "CONTINUAZIONE (Pullback Pro)":
            last_cont_signal = signal
            if candle_dt is not None:
                last_cont_candle = candle_dt.astimezone(TIMEZONE).isoformat()
        elif tipo_segnale == MTF_15M_1H_CONFIG["tipo_segnale"]:
            last_mtf_signal = signal
            if candle_dt is not None:
                last_mtf_candle = candle_dt.astimezone(TIMEZONE).isoformat()

        with open(STATE_FILE, "w") as f:
            json.dump({
                "signal": signal,
                "date": today_str,
                "updated_at": datetime.now(TIMEZONE).strftime('%Y-%m-%d %H:%M:%S'),
                "last_cont_signal": last_cont_signal,
                "last_cont_candle": last_cont_candle,
                "last_mtf_signal": last_mtf_signal,
                "last_mtf_candle": last_mtf_candle,
            }, f)
    except Exception as e:
        print(f"Errore salvataggio stato MIB: {e}")


def _calc_rsi_series(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def _build_h1_context(df_closed, cfg):
    """Costruisce la vista 1h ricampionando df_closed (senza richieste extra a Yahoo)."""
    if len(df_closed) < 20:
        return None
    h1 = df_closed.resample("1h").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
    }).dropna(how="any")
    if len(h1) < 2:
        return None
    h1["EMA_FAST"] = h1["Close"].ewm(span=cfg["h1_ema_fast"], adjust=False).mean()
    h1["EMA_SLOW"] = h1["Close"].ewm(span=cfg["h1_ema_slow"], adjust=False).mean()
    h1["EMA_ANCHOR"] = h1["Close"].ewm(span=cfg["h1_ema_anchor"], adjust=False).mean()
    h1["RSI_14"] = _calc_rsi_series(h1["Close"], 14)
    return h1


def calc_trade_levels(direction, entry_price, atr_val, df_closed, y_high, y_low):
    """
    Calcola SL su spike recenti + buffer adattivo e TP coerente con MIN_RR.
    Restituisce (sl, tp, rr_effettivo, reject_reason).
    """
    window = df_closed.iloc[-SPIKE_LOOKBACK:]
    adaptive_buffer = max(SL_BUFFER_PTS, SL_ATR_BUFFER_MULT * atr_val)

    if direction == "LONG":
        spike_low = float(window['Low'].min())
        sl = spike_low - adaptive_buffer
        if sl >= entry_price:
            return None, None, None, f"SL ({sl:.2f}) >= Entry ({entry_price:.2f})"

        risk = entry_price - sl
        tp_atr = entry_price + (TP_ATR_MULT * atr_val)
        tp = tp_atr

        if pd.notna(y_high) and y_high > entry_price and y_high < tp_atr:
            if (y_high - entry_price) >= (MIN_RR * risk):
                tp = float(y_high)

        reward = tp - entry_price
        rr = reward / risk if risk > 0 else 0.0
        if rr < MIN_RR:
            return None, None, None, f"R:R insufficiente (1:{rr:.2f} < 1:{MIN_RR:.2f} | Risk: {risk:.1f} pt, Reward: {reward:.1f} pt)"

        return sl, tp, rr, None

    elif direction == "SHORT":
        spike_high = float(window['High'].max())
        sl = spike_high + adaptive_buffer
        if sl <= entry_price:
            return None, None, None, f"SL ({sl:.2f}) <= Entry ({entry_price:.2f})"

        risk = sl - entry_price
        tp_atr = entry_price - (TP_ATR_MULT * atr_val)
        tp = tp_atr

        if pd.notna(y_low) and y_low < entry_price and y_low > tp_atr:
            if (entry_price - y_low) >= (MIN_RR * risk):
                tp = float(y_low)

        reward = entry_price - tp
        rr = reward / risk if risk > 0 else 0.0
        if rr < MIN_RR:
            return None, None, None, f"R:R insufficiente (1:{rr:.2f} < 1:{MIN_RR:.2f} | Risk: {risk:.1f} pt, Reward: {reward:.1f} pt)"

        return sl, tp, rr, None

    return None, None, None, "Direzione non valida"


def calc_mtf_atr_levels(direction, entry_price, atr_val, df_closed, h1_anchor_val, cfg):
    """
    Calcola SL su spike recenti + buffer adattivo e TP basato SOLO su ATR (senza range di ieri).
    Restituisce (sl, tp, rr_effettivo, reject_reason).
    """
    window = df_closed.iloc[-SPIKE_LOOKBACK:]
    adaptive_buffer = max(SL_BUFFER_PTS, SL_ATR_BUFFER_MULT * atr_val)
    tp_mult = float(np.clip(cfg["tp_atr_mult"], cfg["min_tp_atr_mult"], cfg["max_tp_atr_mult"]))
    tp_dist = tp_mult * atr_val

    if direction == "SHORT":
        spike_high = float(window['High'].max())
        sl = spike_high + adaptive_buffer
        if sl <= entry_price:
            return None, None, None, f"SL ({sl:.2f}) <= Entry ({entry_price:.2f})"
        risk = sl - entry_price
        tp = entry_price - tp_dist

        if cfg.get("use_h1_check") and cfg.get("check_h1_margin") and h1_anchor_val is not None and not pd.isna(h1_anchor_val):
            room_to_anchor = entry_price - float(h1_anchor_val)
            min_room = cfg["min_h1_margin_vs_risk"] * risk
            if 0 < room_to_anchor < min_room:
                return None, None, None, f"Poco margine verso media 1h ({room_to_anchor:.1f} pt < {min_room:.1f} pt richiesti)"

        reward = entry_price - tp
        rr = reward / risk if risk > 0 else 0.0
        if rr < MIN_RR:
            return None, None, None, f"R:R insufficiente (1:{rr:.2f} < 1:{MIN_RR:.2f} | Risk: {risk:.1f} pt, TP ATR: {reward:.1f} pt)"
        return sl, tp, rr, None

    elif direction == "LONG":
        spike_low = float(window['Low'].min())
        sl = spike_low - adaptive_buffer
        if sl >= entry_price:
            return None, None, None, f"SL ({sl:.2f}) >= Entry ({entry_price:.2f})"
        risk = entry_price - sl
        tp = entry_price + tp_dist

        if cfg.get("use_h1_check") and cfg.get("check_h1_margin") and h1_anchor_val is not None and not pd.isna(h1_anchor_val):
            room_to_anchor = float(h1_anchor_val) - entry_price
            min_room = cfg["min_h1_margin_vs_risk"] * risk
            if 0 < room_to_anchor < min_room:
                return None, None, None, f"Poco margine verso media 1h ({room_to_anchor:.1f} pt < {min_room:.1f} pt richiesti)"

        reward = tp - entry_price
        rr = reward / risk if risk > 0 else 0.0
        if rr < MIN_RR:
            return None, None, None, f"R:R insufficiente (1:{rr:.2f} < 1:{MIN_RR:.2f} | Risk: {risk:.1f} pt, TP ATR: {reward:.1f} pt)"
        return sl, tp, rr, None

    return None, None, None, "Direzione non valida"


def evaluate_mtf_15m_1h(df_closed, current_price, rsi_val, atr_val, last_candle_dt, cfg=MTF_15M_1H_CONFIG):
    """
    Valuta il segnale MTF_15M_1H (LONG / SHORT).
    Ritorna (status, signal_dir, sl, tp, rr, reason) dove status è "SIGNAL", "BLOCKED" o "NONE".
    """
    if not cfg.get("enabled", True):
        return "NONE", None, None, None, None, None

    min_h, min_m = cfg["min_hour_start"]
    if (last_candle_dt.hour, last_candle_dt.minute) < (min_h, min_m):
        return "NONE", None, None, None, None, None

    last = df_closed.iloc[-1]
    e9_now = float(last['EMA_9'])
    e21_now = float(last['EMA_21'])
    e9_prev = float(df_closed.iloc[-2]['EMA_9'])
    c_open = float(last['Open'])
    c_close = float(last['Close'])

    short_setup = (c_close < e9_now) and (c_close < e21_now) and (rsi_val < cfg["rsi_short_max"]) and (e9_now <= e21_now or e9_now < e9_prev)
    long_setup = (c_close > e9_now) and (c_close > e21_now) and (cfg["rsi_long_min"] < rsi_val <= cfg["rsi_long_max"]) and (e9_now >= e21_now or e9_now > e9_prev)

    if not short_setup and not long_setup:
        return "NONE", None, None, None, None, None

    direction = "SHORT" if short_setup else "LONG"

    # Guardia candela 15m
    if direction == "SHORT" and cfg["block_short_on_green_candle"] and c_close > c_open:
        return "BLOCKED", direction, None, None, None, f"Guardrail candela: SHORT bloccato su candela 15m verde (O:{c_open:.2f} -> C:{c_close:.2f})"
    if direction == "LONG" and cfg["block_long_on_red_candle"] and c_close < c_open:
        return "BLOCKED", direction, None, None, None, f"Guardrail candela: LONG bloccato su candela 15m rossa (O:{c_open:.2f} -> C:{c_close:.2f})"

    # Cooldown dedicato in mib_state.json
    last_mtf_dir, last_mtf_dt = get_last_mtf_info()
    if last_mtf_dir == direction and last_mtf_dt is not None:
        elapsed = int((df_closed.index > last_mtf_dt).sum())
        if elapsed < cfg["cooldown_bars"]:
            return "NONE", None, None, None, None, f"Cooldown attivo ({elapsed}/{cfg['cooldown_bars']} barre)"

    # Controllo 1h (non blocca se a favore; blocca se contro-trend netto)
    h1_anchor_val = None
    if cfg.get("use_h1_check", True):
        h1_df = _build_h1_context(df_closed, cfg)
        if h1_df is not None:
            h1_last = h1_df.iloc[-1]
            h1_rsi = float(h1_last["RSI_14"]) if pd.notna(h1_last["RSI_14"]) else None
            h1_fast = float(h1_last["EMA_FAST"])
            h1_slow = float(h1_last["EMA_SLOW"])
            h1_close = float(h1_last["Close"])
            h1_anchor_val = float(h1_last["EMA_ANCHOR"]) if pd.notna(h1_last["EMA_ANCHOR"]) else None

            if direction == "SHORT":
                if h1_rsi is not None and h1_rsi > cfg["h1_rsi_short_max"]:
                    return "BLOCKED", direction, None, None, None, f"Filtro 1h contro-trend: RSI 1h a {h1_rsi:.1f} (> {cfg['h1_rsi_short_max']})"
                if h1_close > h1_fast and h1_fast > h1_slow and (h1_rsi is None or h1_rsi > 55.0):
                    return "BLOCKED", direction, None, None, None, "Filtro 1h contro-trend: struttura 1h rialzista"
            else:
                if h1_rsi is not None and h1_rsi < cfg["h1_rsi_long_min"]:
                    return "BLOCKED", direction, None, None, None, f"Filtro 1h contro-trend: RSI 1h a {h1_rsi:.1f} (< {cfg['h1_rsi_long_min']})"
                if h1_close < h1_fast and h1_fast < h1_slow and (h1_rsi is None or h1_rsi < 45.0):
                    return "BLOCKED", direction, None, None, None, "Filtro 1h contro-trend: struttura 1h ribassista"

    sl_m, tp_m, rr_m, reason_m = calc_mtf_atr_levels(direction, current_price, atr_val, df_closed, h1_anchor_val, cfg)
    if sl_m is None or tp_m is None:
        return "BLOCKED", direction, None, None, None, reason_m

    return "SIGNAL", direction, sl_m, tp_m, rr_m, None


def check_ma100_context(direction, tipo_segnale, current_price, atr_val, df_closed):
    """
    Verifica pendenza della MA(100) ed eventuali test/respinte recenti.
    Restituisce (is_valid, reason).
    """
    if 'MA_100' not in df_closed.columns or pd.isna(df_closed['MA_100'].iloc[-1]):
        return True, None

    if len(df_closed) <= MA100_SLOPE_LOOKBACK or pd.isna(df_closed['MA_100'].iloc[-MA100_SLOPE_LOOKBACK]):
        return True, None

    ma100_now = float(df_closed['MA_100'].iloc[-1])
    ma100_prev = float(df_closed['MA_100'].iloc[-MA100_SLOPE_LOOKBACK])
    ma100_slope = ma100_now - ma100_prev

    recent_bars = df_closed.iloc[-(MA100_TEST_LOOKBACK + 1):-1]
    tested_ma100 = False
    if not recent_bars.empty and pd.notna(recent_bars['MA_100']).all():
        touch_zone = 0.25 * atr_val
        touched_from_below = (recent_bars['High'] >= (recent_bars['MA_100'] - touch_zone)).any() and (recent_bars['Close'] < recent_bars['MA_100']).any()
        touched_from_above = (recent_bars['Low'] <= (recent_bars['MA_100'] + touch_zone)).any() and (recent_bars['Close'] > recent_bars['MA_100']).any()
        tested_ma100 = touched_from_below or touched_from_above

    if direction == "LONG":
        if ma100_slope <= 0:
            return False, f"MA100 inclinata al ribasso ({ma100_slope:+.2f} pt su {MA100_SLOPE_LOOKBACK} barre)"
        if tipo_segnale == "CONTINUAZIONE (Pullback Pro)" and tested_ma100 and current_price <= ma100_now:
            return False, f"MA100 ({ma100_now:.2f}) già testata e prezzo ancora sotto"
        return True, None

    elif direction == "SHORT":
        if ma100_slope >= 0:
            return False, f"MA100 inclinata al rialzo ({ma100_slope:+.2f} pt su {MA100_SLOPE_LOOKBACK} barre)"
        if tipo_segnale == "CONTINUAZIONE (Pullback Pro)" and tested_ma100 and current_price >= ma100_now:
            return False, f"MA100 ({ma100_now:.2f}) già testata e prezzo ancora sopra"
        return True, None

    return True, None


def run_mib_check():
    now = datetime.now(TIMEZONE)
    if now.weekday() >= 5:
        print("MIB: Mercato chiuso (weekend).")
        return

    market_open = now.replace(hour=9, minute=0, second=0, microsecond=0)
    market_close = now.replace(hour=17, minute=30, second=0, microsecond=0)

    if not (market_open <= now <= market_close):
        print("MIB: Fuori orario di borsa.")
        return

    try:
        print("Analisi FTSE MIB / Minifib in corso (via Yahoo .MI)...")

        session = requests.Session()
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        })

        ticker = yf.Ticker("FTSEMIB.MI", session=session)
        df_15m = ticker.history(period="5d", interval="15m")
        df_daily = ticker.history(period="5d", interval="1d")

        if df_15m.empty or len(df_15m) < 40:
            ticker = yf.Ticker("EXXT.MI", session=session)
            df_15m = ticker.history(period="5d", interval="15m")
            df_daily = ticker.history(period="5d", interval="1d")

        if isinstance(df_15m.columns, pd.MultiIndex):
            df_15m.columns = df_15m.columns.get_level_values(0)
        if isinstance(df_daily.columns, pd.MultiIndex):
            df_daily.columns = df_daily.columns.get_level_values(0)

        if df_15m.empty or df_daily.empty or len(df_15m) < 40:
            print("MIB: Dati insufficienti da Yahoo (.MI).")
            return

        if df_15m.index.tz is None:
            df_15m.index = df_15m.index.tz_localize("UTC").tz_convert(TIMEZONE)
        else:
            df_15m.index = df_15m.index.tz_convert(TIMEZONE)

        if df_daily.index.tz is None:
            df_daily.index = df_daily.index.tz_localize("UTC").tz_convert(TIMEZONE)
        else:
            df_daily.index = df_daily.index.tz_convert(TIMEZONE)

        yesterday = df_daily.iloc[-2]
        y_high = float(yesterday['High'])
        y_low = float(yesterday['Low'])
        y_range = y_high - y_low

        df_closed = df_15m.iloc[:-1].copy()

        df_closed['EMA_9'] = df_closed['Close'].ewm(span=9, adjust=False).mean()
        df_closed['EMA_21'] = df_closed['Close'].ewm(span=21, adjust=False).mean()
        df_closed['MA_100'] = df_closed['Close'].rolling(window=MA100_PERIOD).mean()

        delta = df_closed['Close'].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
        rs = gain / loss
        df_closed['RSI'] = 100 - (100 / (1 + rs))

        high_low = df_closed['High'] - df_closed['Low']
        high_close = (df_closed['High'] - df_closed['Close'].shift(1)).abs()
        low_close = (df_closed['Low'] - df_closed['Close'].shift(1)).abs()
        true_range = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        df_closed['ATR'] = true_range.rolling(window=14).mean()

        # Indicatori setup 1K (ADX 14 e rapporto ATR14 / media ATR20)
        up_move = df_closed['High'].diff()
        down_move = -df_closed['Low'].diff()
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

        atr_w = true_range.ewm(alpha=1 / ADX_PERIOD, adjust=False).mean()
        plus_di = 100.0 * pd.Series(plus_dm, index=df_closed.index).ewm(alpha=1 / ADX_PERIOD, adjust=False).mean() / atr_w.replace(0, np.nan)
        minus_di = 100.0 * pd.Series(minus_dm, index=df_closed.index).ewm(alpha=1 / ADX_PERIOD, adjust=False).mean() / atr_w.replace(0, np.nan)
        dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)

        df_closed['ADX14'] = dx.ewm(alpha=1 / ADX_PERIOD, adjust=False).mean()
        df_closed['ATR_RATIO20'] = df_closed['ATR'] / df_closed['ATR'].rolling(ATR_MA_PERIOD).mean().replace(0, np.nan)

        last = df_closed.iloc[-1]
        prev = df_closed.iloc[-2]

        current_price = float(last['Close'])
        last_candle_dt = df_closed.index[-1].to_pydatetime()
        timestamp_candela = df_closed.index[-1].strftime('%H:%M - %d/%m/%Y')
        rsi_val = float(last['RSI'])
        atr_val = float(last['ATR'])
        adx_val = float(last['ADX14']) if pd.notna(last['ADX14']) else 0.0
        atr_ratio_val = float(last['ATR_RATIO20']) if pd.notna(last['ATR_RATIO20']) else 0.0

        ma100_info = "N/D"
        if pd.notna(last['MA_100']) and len(df_closed) > MA100_SLOPE_LOOKBACK and pd.notna(df_closed['MA_100'].iloc[-MA100_SLOPE_LOOKBACK]):
            ma100_now = float(last['MA_100'])
            ma100_slope = ma100_now - float(df_closed['MA_100'].iloc[-MA100_SLOPE_LOOKBACK])
            arrow = "↗️" if ma100_slope > 0 else ("↘️" if ma100_slope < 0 else "➡️")
            ma100_info = f"{ma100_now:.2f} ({arrow} {ma100_slope:+.1f})"

        sl_l, tp_l, rr_l, reason_l = calc_trade_levels("LONG", current_price, atr_val, df_closed, y_high, y_low)
        sl_s, tp_s, rr_s, reason_s = calc_trade_levels("SHORT", current_price, atr_val, df_closed, y_high, y_low)

        long_log = f"SL: {sl_l:.2f} | TP: {tp_l:.2f} (1:{rr_l:.2f})" if sl_l is not None else f"SCARTATO ({reason_l})"
        short_log = f"SL: {sl_s:.2f} | TP: {tp_s:.2f} (1:{rr_s:.2f})" if sl_s is not None else f"SCARTATO ({reason_s})"

        print(f"📊 MIB Spot: {current_price:.2f} | EMA9: {last['EMA_9']:.2f} | EMA21: {last['EMA_21']:.2f} | MA100: {ma100_info} | RSI: {rsi_val:.1f} | ATR: {atr_val:.1f} | ADX14: {adx_val:.1f} | ATR20x: {atr_ratio_val:.2f}")
        print(f"🎯 Livelli in attesa -> LONG [{long_log}] | SHORT [{short_log}]")

        # --- ANALISI SEGNALI (Incrocio + Trend Following Avanzato con Pullback e Slope) ---
        candidate_signal = None
        tipo_segnale = "INCROCIO"
        cont_blocked_reason = None

        ema9_slope = float(last['EMA_9'] - df_closed.iloc[-2]['EMA_9'])

        # 1. Controllo INCROCIO INIZIALE
        if prev['EMA_9'] <= prev['EMA_21'] and last['EMA_9'] > last['EMA_21'] and rsi_val > 50:
            candidate_signal = "LONG"

        elif prev['EMA_9'] >= prev['EMA_21'] and last['EMA_9'] < last['EMA_21'] and rsi_val < 50:
            candidate_signal = "SHORT"

        else:
            # 2. CONTINUAZIONE DI TREND (Trend Following Avanzato sui Pullback)
            if last['EMA_9'] > last['EMA_21'] and ema9_slope > 0:
                tocca_ema = (df_closed.iloc[-3]['Low'] <= df_closed.iloc[-3]['EMA_9']) or (df_closed.iloc[-2]['Low'] <= df_closed.iloc[-2]['EMA_9'])
                rompe_massimo = last['Close'] > df_closed.iloc[-2]['High']

                if tocca_ema and rompe_massimo and rsi_val > 50:
                    if rsi_val > MAX_RSI_CONT_LONG:
                        cont_blocked_reason = f"RSI troppo tirato per continuazione LONG ({rsi_val:.1f} > {MAX_RSI_CONT_LONG:.1f})"
                    else:
                        candidate_signal = "LONG"
                        tipo_segnale = "CONTINUAZIONE (Pullback Pro)"

            elif last['EMA_9'] < last['EMA_21'] and ema9_slope < 0:
                tocca_ema = (df_closed.iloc[-3]['High'] >= df_closed.iloc[-3]['EMA_9']) or (df_closed.iloc[-2]['High'] >= df_closed.iloc[-2]['EMA_9'])
                rompe_minimo = last['Close'] < df_closed.iloc[-2]['Low']

                if tocca_ema and rompe_minimo and rsi_val < 50:
                    if rsi_val < MIN_RSI_CONT_SHORT:
                        cont_blocked_reason = f"RSI troppo tirato per continuazione SHORT ({rsi_val:.1f} < {MIN_RSI_CONT_SHORT:.1f})"
                    else:
                        candidate_signal = "SHORT"
                        tipo_segnale = "CONTINUAZIONE (Pullback Pro)"

        if cont_blocked_reason:
            print(f"⛔ Continuazione bloccata: {cont_blocked_reason}")

        # Controllo cooldown sulle continuazioni nella stessa direzione
        if candidate_signal and tipo_segnale == "CONTINUAZIONE (Pullback Pro)":
            last_cont_dir, last_cont_dt = get_last_continuation_info()
            if last_cont_dir == candidate_signal and last_cont_dt is not None:
                elapsed_bars = int((df_closed.index > last_cont_dt).sum())
                if elapsed_bars < COOLDOWN_BARS_SAME_DIR:
                    print(
                        f"⛔ Segnale {candidate_signal} ({tipo_segnale}) SCARTATO da cooldown "
                        f"({elapsed_bars}/{COOLDOWN_BARS_SAME_DIR} barre trascorse dall'ultima continuazione)"
                    )
                    candidate_signal = None

        signal = None
        stop_loss = None
        take_profit = None
        rr_val = None

        if candidate_signal:
            ma100_ok, ma100_reason = check_ma100_context(candidate_signal, tipo_segnale, current_price, atr_val, df_closed)
            if not ma100_ok:
                print(f"⛔ Segnale {candidate_signal} ({tipo_segnale}) SCARTATO da filtro MA100: {ma100_reason}")
            else:
                sl_c, tp_c, rr_c, reject_reason = calc_trade_levels(candidate_signal, current_price, atr_val, df_closed, y_high, y_low)
                if sl_c is not None and tp_c is not None:
                    signal = candidate_signal
                    stop_loss = sl_c
                    take_profit = tp_c
                    rr_val = rr_c
                else:
                    print(f"⛔ Segnale {candidate_signal} ({tipo_segnale}) SCARTATO: {reject_reason}")

        # 3. SEGNALE AGGIUNTIVO MTF_15M_1H (se non è già uscito un segnale sopra)
        if not signal:
            mtf_status, mtf_dir, mtf_sl, mtf_tp, mtf_rr, mtf_reason = evaluate_mtf_15m_1h(
                df_closed, current_price, rsi_val, atr_val, last_candle_dt, MTF_15M_1H_CONFIG
            )
            if mtf_status == "SIGNAL":
                signal = mtf_dir
                tipo_segnale = MTF_15M_1H_CONFIG["tipo_segnale"]
                stop_loss = mtf_sl
                take_profit = mtf_tp
                rr_val = mtf_rr
            elif mtf_status == "BLOCKED" and mtf_reason:
                print(f"⚠️ {MTF_15M_1H_CONFIG['tipo_segnale']} ({mtf_dir}) BLOCCATO: {mtf_reason}")
                if MTF_15M_1H_CONFIG.get("notify_blocked_telegram"):
                    send_telegram(f"⚠️ *{MTF_15M_1H_CONFIG['tipo_segnale']}* ({mtf_dir}) bloccato: {mtf_reason}")

        last_sent_signal = get_last_state()

        if signal:
            allow_repeat = tipo_segnale in ("CONTINUAZIONE (Pullback Pro)", MTF_15M_1H_CONFIG["tipo_segnale"])
            if signal != last_sent_signal or allow_repeat:
                emoji = "🟢" if signal == "LONG" else "🔴"

                p_operativo = current_price + MIB_OFFSET
                sl_operativo = stop_loss + MIB_OFFSET
                tp_operativo = take_profit + MIB_OFFSET

                risk_pts = abs(current_price - stop_loss)
                tolleranza = min(TOLERANCE_ATR_MULT * atr_val, 0.5 * risk_pts)

                if signal == "LONG":
                    limite_ingresso = (current_price + tolleranza) + MIB_OFFSET
                    regola_tolleranza = f"• **Max Ingresso Consentito**: `{limite_ingresso:.2f}`"
                else:
                    limite_ingresso = (current_price - tolleranza) + MIB_OFFSET
                    regola_tolleranza = f"• **Min Ingresso Consentito**: `{limite_ingresso:.2f}`"

                setup_1k_tags = []
                if adx_val >= MIN_ADX_1K:
                    setup_1k_tags.append("ADX>=22")
                if atr_ratio_val >= MIN_ATR_RATIO20_1K:
                    setup_1k_tags.append("ATR_EXP>=1.05x")

                if setup_1k_tags:
                    setup_badge = f"⭐ *Setup 1K*: `{' + '.join(setup_1k_tags)}`"
                else:
                    setup_badge = "ℹ️ *Setup 1K*: `BASE`"

                message = (
                    f"🚨 *SEGNALE MINIFIB / MIB (15m)*\n"
                    f"• Tipo: *{tipo_segnale}*\n"
                    f"• {setup_badge}\n\n"
                    f"• Direzione: {emoji} *{signal}*\n"
                    f"• **Trigger (Ingresso)**: `{p_operativo:.2f}`\n"
                    f"{regola_tolleranza}\n"
                    f"• **Stop Loss (SL)**: `{sl_operativo:.2f}`\n"
                    f"• **Take Profit (TP)**: `{tp_operativo:.2f}`\n"
                    f"• **R:R Stimato**: `1:{rr_val:.2f}`\n\n"
                    f"📊 *Metriche e Contesto:*\n"
                    f"• EMA 9/21: `{last['EMA_9']:.2f}` / `{last['EMA_21']:.2f}`\n"
                    f"• MA 100: `{ma100_info}`\n"
                    f"• RSI: `{rsi_val:.1f}` | ATR: `{atr_val:.1f} pt`\n"
                    f"• ADX(14): `{adx_val:.1f}` | ATR/MA20: `{atr_ratio_val:.2f}x`\n"
                    f"• Range Ieri (Daily): `{y_range:.1f} pt`\n"
                    f"• Orario candela: `{timestamp_candela}`"
                )

                if send_telegram(message):
                    save_state(signal, tipo_segnale=tipo_segnale, candle_dt=last_candle_dt)
                    print(f"✅ Segnale MIB {signal} ({tipo_segnale}) inviato correttamente!")
                else:
                    print(f"⚠️ Segnale MIB {signal} ({tipo_segnale}) NON inviato per problemi Telegram.")
            else:
                print(f"ℹ️ Segnale {signal} già registrato oggi.")
        else:
            print(f"MIB: Nessun nuovo segnale valido rilevato (Ultimo stato: {last_sent_signal})")

    except Exception as e:
        print(f"❌ Errore esecuzione mib_checker: {e}")


if __name__ == "__main__":
    run_mib_check()
