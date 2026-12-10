import os
import time
import threading
from collections import deque
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests
import telebot
from telebot import types

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "8840707429:AAFYUbZK9vJ0p0M0MK9uIRsJ5XQmpr9Lm3M")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "7120490255"))
AUTO_SIGNAL_INTERVAL = 600  # 10 минут

PAIRS = {
    "AUD/USD": "AUDUSD=X",
    "EUR/USD": "EURUSD=X",
    "GBP/USD": "GBPUSD=X",
    "USD/JPY": "USDJPY=X",
    "USD/CAD": "USDCHF=X",
    "EUR/JPY": "EURJPY=X",
    "GBP/JPY": "GBPJPY=X",
    "AUD/JPY": "AUDJPY=X",
}

EXPIRATIONS = ["15 сек", "30 сек", "1 мин", "3 мин", "5 мин"]

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

user_state = {}
auto_signal_enabled = True
session_stats = {"total": 0, "up": 0, "down": 0, "last_auto_ts": 0}
candles_15s = {pair: deque(maxlen=120) for pair in PAIRS}
last_prices = {}


def get_user_cfg(chat_id):
    if chat_id not in user_state:
        user_state[chat_id] = {"pair": "EUR/USD", "exp": "1 мин"}
    return user_state[chat_id]


def fetch_live_price(yahoo_symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}?interval=1m&range=1d"
    headers = {"User-Agent": "Mozilla/5.0"}
    r = requests.get(url, headers=headers, timeout=5)
    data = r.json()
    meta = data["chart"]["result"][0]["meta"]
    return float(meta["regularMarketPrice"])


def fetch_1m_closes(yahoo_symbol, limit=40):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}?interval=1m&range=1d"
    headers = {"User-Agent": "Mozilla/5.0"}
    r = requests.get(url, headers=headers, timeout=6)
    data = r.json()
    res = data["chart"]["result"][0]
    closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
    return closes[-limit:]


def candle_aggregator_loop():
    while True:
        bucket_start = int(time.time() // 15) * 15
        ticks = {pair: [] for pair in PAIRS}

        while int(time.time() // 15) * 15 == bucket_start:
            for pair, sym in PAIRS.items():
                try:
                    price = fetch_live_price(sym)
                    ticks[pair].append(price)
                    last_prices[pair] = price
                except Exception:
                    pass
            time.sleep(2.5)

        for pair, plist in ticks.items():
            if plist:
                candles_15s[pair].append({
                    "o": plist[0],
                    "h": max(plist),
                    "l": min(plist),
                    "c": plist[-1],
                    "ts": bucket_start,
                })


def calc_ema(values, period):
    if len(values) < period:
        return sum(values) / len(values)
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def calc_rsi(values, period=14):
    if len(values) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(-period, 0):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def analyze_pair(pair, expiration, is_auto=False):
    sym = PAIRS[pair]
    s15 = list(candles_15s[pair])

    if len(s15) >= 20:
        closes = [c["c"] for c in s15]
        ranges = [max(c["h"] - c["l"], 1e-8) for c in s15]
        last_c = s15[-1]
        prev_c = s15[-2]
        source_label = f"Свечи S15 ({len(s15)} шт.)"
    else:
        closes = fetch_1m_closes(sym, limit=35)
        if s15:
            closes.extend([c["c"] for c in s15])
        ranges = [abs(closes[i] - closes[i - 1]) for i in range(1, len(closes))] or [1e-5]
        last_c = s15[-1] if s15 else {
            "o": closes[-2],
            "h": max(closes[-2:]),
            "l": min(closes[-2:]),
            "c": closes[-1],
        }
        prev_c = s15[-2] if len(s15) >= 2 else {"o": closes[-3], "c": closes[-2]}
        source_label = f"Свечи S15 ({len(s15)}/20) + поток 1m"

    price = closes[-1]
    ema_fast = calc_ema(closes, 6)
    ema_slow = calc_ema(closes, 14)
    ema_trend = calc_ema(closes, 26)
    rsi = calc_rsi(closes, 9 if expiration in ("15 сек", "30 сек") else 14)

    body = last_c["c"] - last_c["o"]
    full_range = max(last_c["h"] - last_c["l"], 1e-8)
    avg_range = sum(ranges[-12:]) / max(len(ranges[-12:]), 1)
    upper_wick = last_c["h"] - max(last_c["o"], last_c["c"])
    lower_wick = min(last_c["o"], last_c["c"]) - last_c["l"]

    vol_ratio = full_range / max(avg_range, 1e-8)
    if vol_ratio >= 1.35:
        vol_label = "Высокая (активный импульс)"
    elif vol_ratio >= 0.7:
        vol_label = "Рабочая"
    else:
        vol_label = "Низкая (спокойный рынок)"

    score = 0
    reasons = []

    if ema_fast > ema_slow > ema_trend:
        score += 2
        reasons.append("Восходящий веер EMA (6 > 14 > 26)")
    elif ema_fast < ema_slow < ema_trend:
        score -= 2
        reasons.append("Нисходящий веер EMA (6 < 14 < 26)")
    elif ema_fast > ema_slow:
        score += 1
        reasons.append("Локальный толчок вверх (EMA6 > EMA14)")
    else:
        score -= 1
        reasons.append("Локальный толчок вниз (EMA6 < EMA14)")

    if rsi < 32:
        score += 2
        reasons.append(f"RSI {rsi:.1f} — зона перепроданности, возможен отскок вверх")
    elif rsi > 68:
        score -= 2
        reasons.append(f"RSI {rsi:.1f} — зона перекупленности, возможен откат вниз")
    elif rsi > 54:
        score += 1
        reasons.append(f"RSI {rsi:.1f} — преимущество покупателей")
    elif rsi < 46:
        score -= 1
        reasons.append(f"RSI {rsi:.1f} — преимущество продавцов")

    if lower_wick > abs(body) * 1.5 and lower_wick / full_range > 0.45:
        score += 1
        reasons.append("Выраженная нижняя тень S15 — покупатели удержали уровень")
    elif upper_wick > abs(body) * 1.5 and upper_wick / full_range > 0.45:
        score -= 1
        reasons.append("Выраженная верхняя тень S15 — продавцы сбили рост")

    if body > 0 and prev_c["c"] > prev_c["o"]:
        score += 1
        reasons.append("Серия из двух бычьих свечей S15")
    elif body < 0 and prev_c["c"] < prev_c["o"]:
        score -= 1
        reasons.append("Серия из двух медвежьих свечей S15")

    if score >= 2:
        direction = "🟢 ВВЕРХ (CALL)"
        dir_code = "up"
    elif score <= -2:
        direction = "🔴 ВНИЗ (PUT)"
        dir_code = "down"
    else:
        direction = "🟡 ВЫЖДАТЬ (сигнал слабый)"
        dir_code = "wait"

    confidence = min(95, 54 + abs(score) * 8)
    header = "⏰ <b>АВТОСИГНАЛ (раз в 10 мин)</b>\n" if is_auto else ""

    text = (
        f"{header}"
        f"✨ <b>{pair}</b>  |  ⏱ <b>{expiration}</b>\n"
        f"🕯 <i>{source_label}</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>Направление:</b> {direction}\n"
        f"⚡ <b>Уверенность:</b> <b>{confidence}%</b>\n"
        f"💵 <b>Котировка:</b> <code>{price:.5f}</code>\n"
        f"📊 <b>RSI:</b> <code>{rsi:.1f}</code>  •  <b>Волатильность:</b> {vol_label}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💡 <b>Что на графике:</b>\n• " + "\n• ".join(reasons)
    )
    return text, dir_code


def record_signal_stat(dir_code):
    if dir_code in ("up", "down"):
        session_stats["total"] += 1
        session_stats[dir_code] += 1


def pick_best_auto_signal(preferred_pair, expiration):
    try:
        txt, code = analyze_pair(preferred_pair, expiration, is_auto=True)
        if code in ("up", "down"):
            return txt, code
    except Exception:
        pass

    for pair in PAIRS:
        if pair == preferred_pair:
            continue
        try:
            txt, code = analyze_pair(pair, expiration, is_auto=True)
            if code in ("up", "down"):
                return txt, code
        except Exception:
            pass

    return analyze_pair(preferred_pair, expiration, is_auto=True)


def auto_signal_loop():
    while True:
        time.sleep(AUTO_SIGNAL_INTERVAL)
        if not auto_signal_enabled:
            continue

        cfg = get_user_cfg(ADMIN_CHAT_ID)
        try:
            report, dir_code = pick_best_auto_signal(cfg["pair"], cfg["exp"])
            record_signal_stat(dir_code)
            session_stats["last_auto_ts"] = int(time.time())
            bot.send_message(ADMIN_CHAT_ID, report)
        except Exception:
            pass


def build_main_keyboard(chat_id):
    cfg = get_user_cfg(chat_id)
    auto_badge = "🔔 Авто: 10м ВКЛ" if auto_signal_enabled else "🔕 Авто: ВЫКЛ"
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(types.KeyboardButton(f"🚀 Сигнал {cfg['pair']} ({cfg['exp']})"))
    kb.row(
        types.KeyboardButton("💱 Выбрать валюту"),
        types.KeyboardButton("⏱ Интервал ставки"),
    )
    kb.row(
        types.KeyboardButton("🔥 Лучший сигнал сейчас"),
        types.KeyboardButton(auto_badge),
    )
    kb.row(
        types.KeyboardButton("🕯 Свечи S15"),
        types.KeyboardButton("📊 Сводка"),
    )
    return kb


def build_pairs_inline():
    markup = types.InlineKeyboardMarkup(row_width=2)
    buttons = [types.InlineKeyboardButton(p, callback_data=f"pair:{p}") for p in PAIRS]
    markup.add(*buttons)
    return markup


def build_exp_inline():
    markup = types.InlineKeyboardMarkup(row_width=3)
    buttons = [types.InlineKeyboardButton(e, callback_data=f"exp:{e}") for e in EXPIRATIONS]
    markup.add(*
    
