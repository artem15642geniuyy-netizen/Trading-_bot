import os
import re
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
        reasons.append("Восходящий веер EMA (6 &gt; 14 &gt; 26)")
    elif ema_fast < ema_slow < ema_trend:
        score -= 2
        reasons.append("Нисходящий веер EMA (6 &lt; 14 &lt; 26)")
    elif ema_fast > ema_slow:
        score += 1
        reasons.append("Локальный толчок вверх (EMA6 &gt; EMA14)")
    else:
        score -= 1
        reasons.append("Локальный толчок вниз (EMA6 &lt; EMA14)")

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


def send_safe_message(chat_id, text, reply_markup=None):
    try:
        return bot.send_message(chat_id, text, reply_markup=reply_markup)
    except Exception:
        clean_text = re.sub(r"<[^>]+>", "", text)
        clean_text = clean_text.replace("&gt;", ">").replace("&lt;", "<").replace("&amp;", "&")
        return bot.send_message(chat_id, clean_text, parse_mode=None, reply_markup=reply_markup)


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
            send_safe_message(ADMIN_CHAT_ID, report)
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
    markup.add(*buttons)
    return markup


@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    cfg = get_user_cfg(message.chat.id)
    send_safe_message(
        message.chat.id,
        f"✨ <b>Торговый ассистент запущен!</b>\n\n"
        f"• График: <b>Японские свечи 15 сек (S15)</b>\n"
        f"• Валютная пара: <b>{cfg['pair']}</b>\n"
        f"• Интервал ставки: <b>{cfg['exp']}</b>\n"
        f"• Автосигнал: <b>каждые 10 минут</b>\n\n"
        f"Настрой пару и экспирацию или запроси сигнал прямо сейчас 👇",
        reply_markup=build_main_keyboard(message.chat.id),
    )


@bot.message_handler(func=lambda m: m.text == "💱 Выбрать валюту")
def choose_pair(message):
    send_safe_message(message.chat.id, "💱 <b>Выберите валютную пару:</b>", reply_markup=build_pairs_inline())


@bot.message_handler(func=lambda m: m.text == "⏱ Интервал ставки")
def choose_exp(message):
    send_safe_message(message.chat.id, "⏱ <b>Выберите время экспирации:</b>", reply_markup=build_exp_inline())


@bot.callback_query_handler(func=lambda c: c.data.startswith("pair:"))
def on_pair_selected(call):
    pair = call.data.split(":", 1)[1]
    cfg = get_user_cfg(call.message.chat.id)
    cfg["pair"] = pair
    bot.answer_callback_query(call.id, f"Пара: {pair}")
    send_safe_message(
        call.message.chat.id,
        f"✅ Выбрана пара <b>{pair}</b>\n⏱ Интервал ставки: <b>{cfg['exp']}</b>",
        reply_markup=build_main_keyboard(call.message.chat.id),
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("exp:"))
def on_exp_selected(call):
    exp = call.data.split(":", 1)[1]
    cfg = get_user_cfg(call.message.chat.id)
    cfg["exp"] = exp
    bot.answer_callback_query(call.id, f"Интервал: {exp}")
    send_safe_message(
        call.message.chat.id,
        f"✅ Установлен интервал <b>{exp}</b>\n💱 Пара: <b>{cfg['pair']}</b>",
        reply_markup=build_main_keyboard(call.message.chat.id),
    )


@bot.message_handler(func=lambda m: m.text and m.text.startswith(("🔔 Авто:", "🔕 Авто:")))
def toggle_auto_signal(message):
    global auto_signal_enabled
    auto_signal_enabled = not auto_signal_enabled
    status_txt = (
        "🔔 <b>Автосигнал включён!</b> Буду присылать сигнал каждые 10 минут."
        if auto_signal_enabled
        else "🔕 <b>Автосигнал на паузе.</b> Ручные кнопки продолжают работать."
    )
    send_safe_message(message.chat.id, status_txt, reply_markup=build_main_keyboard(message.chat.id))


@bot.message_handler(func=lambda m: m.text == "🕯 Свечи S15")
def status_s15(message):
    lines = ["🕯 <b>Состояние 15-секундных свечей (S15):</b>\n"]
    for pair in PAIRS:
        cnt = len(candles_15s[pair])
        lp = last_prices.get(pair)
        p_str = f"{lp:.5f}" if lp else "синхронизация..."
        lines.append(f"• <b>{pair}</b> — <code>{cnt}</code> свечей | <code>{p_str}</code>")
    send_safe_message(message.chat.id, "\n".join(lines))


@bot.message_handler(func=lambda m: m.text == "📊 Сводка")
def show_summary(message):
    cfg = get_user_cfg(message.chat.id)
    if session_stats["last_auto_ts"]:
        mins_ago = max(0, int((time.time() - session_stats["last_auto_ts"]) // 60))
        last_auto_str = f"{mins_ago} мин назад"
    else:
        last_auto_str = "ещё не отправлялся (ждём первый цикл 10 мин)"

    text = (
        f"📊 <b>Сводка работы бота</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• Текущая пара: <b>{cfg['pair']}</b>\n"
        f"• Интервал ставки: <b>{cfg['exp']}</b>\n"
        f"• Автосигнал (10 мин): <b>{'Включён' if auto_signal_enabled else 'Выключен'}</b>\n"
        f"• Последний автосигнал: <i>{last_auto_str}</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• Выдано сигналов: <b>{session_stats['total']}</b>\n"
        f"  — 🟢 ВВЕРХ: <b>{session_stats['up']}</b>\n"
        f"  — 🔴 ВНИЗ: <b>{session_stats['down']}</b>"
    )
    send_safe_message(message.chat.id, text)


@bot.message_handler(func=lambda m: m.text == "🔥 Лучший сигнал сейчас")
def scan_all_pairs(message):
    cfg = get_user_cfg(message.chat.id)
    wait_msg = send_safe_message(message.chat.id, "🔎 Ищу самый сильный сигнал по 8 парам на S15...")
    best_report = None
    best_code = "wait"

    for pair in PAIRS:
        try:
            txt, code = analyze_pair(pair, cfg["exp"], is_auto=False)
            if code in ("up", "down"):
                best_report = txt
                best_code = code
                break
        except Exception:
            pass

    try:
        bot.delete_message(message.chat.id, wait_msg.message_id)
    except Exception:
        pass

    if best_report:
        record_signal_stat(best_code)
        send_safe_message(message.chat.id, best_report)
    else:
        send_safe_message(
            message.chat.id,
            "🟡 Сейчас по всем парам на S15 спокойный рынок без чёткого перевеса. Загляни через полминуты.",
        )


@bot.message_handler(func=lambda m: m.text and m.text.startswith("🚀 Сигнал"))
def single_signal(message):
    cfg = get_user_cfg(message.chat.id)
    try:
        report, dir_code = analyze_pair(cfg["pair"], cfg["exp"], is_auto=False)
    except Exception as e:
        send_safe_message(message.chat.id, f"⚠️ Не удалось получить котировки: {e}")
        return

    record_signal_stat(dir_code)
    send_safe_message(message.chat.id, report, reply_markup=build_main_keyboard(message.chat.id))


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def run_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


if __name__ == "__main__":
    threading.Thread(target=run_health_server, daemon=True).start()
    threading.Thread(target=candle_aggregator_loop, daemon=True).start()
    threading.Thread(target=auto_signal_loop, daemon=True).start()

    try:
        bot.remove_webhook()
        time.sleep(2)
    except Exception:
        pass

    while True:
        try:
            bot.infinity_polling(timeout=20, long_polling_timeout=20, skip_pending=True)
        except Exception as e:
            if "409" in str(e):
                time.sleep(8)
            else:
                time.sleep(3)
    
