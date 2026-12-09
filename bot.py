import os
import time
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
import telebot
from telebot import types

# === НАСТРОЙКИ ===
BOT_TOKEN = "8840707429:AAFYUbZK9vJ0p0M0MK9uIRsJ5XQmpr9Lm3M"
CHAT_ID = 7120490255

SYMBOL = "AUDUSD=X"
INTERVAL = "1m"
CHECK_EVERY = 30
WEB_PORT = int(os.environ.get("PORT", "8080"))

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
auto_mode = True
last_alert_state = None
scan_counter = 0
state_lock = threading.Lock()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), HealthHandler)
    server.serve_forever()


def main_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(
        types.KeyboardButton("📊 Полный разбор"),
        types.KeyboardButton("⚡ Быстрый сигнал"),
    )
    kb.row(
        types.KeyboardButton("🎯 Уровни и зоны"),
        types.KeyboardButton("📰 Инфо из сети"),
    )
    kb.row(
        types.KeyboardButton("🔄 Авто: Вкл/Выкл"),
        types.KeyboardButton("❓ Справка"),
    )
    return kb


def sma(values, period):
    if len(values) < period:
        return None
    out = [None] * len(values)
    running_sum = sum(values[:period])
    out[period - 1] = running_sum / period
    for i in range(period, len(values)):
        running_sum += values[i] - values[i - period]
        out[i] = running_sum / period
    return out


def ema(values, period):
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    out = [None] * len(values)
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    prev = seed
    for i in range(period, len(values)):
        val = (values[i] - prev) * k + prev
        out[i] = val
        prev = val
    return out


def calc_rsi(closes, period=14):
    if len(closes) <= period:
        return None
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(diff if diff > 0 else 0.0)
        losses.append(-diff if diff < 0 else 0.0)

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def fetch_market_data():
    ts_bust = int(time.time())
    endpoints = [
        f"https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}?_={ts_bust}",
        f"https://query2.finance.yahoo.com/v8/finance/chart/{SYMBOL}?_={ts_bust}",
    ]
    params = {"range": "1d", "interval": INTERVAL}
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Cache-Control": "no-cache",
    }

    last_err = None
    for _ in range(2):
        for url in endpoints:
            try:
                resp = requests.get(url, params=params, headers=headers, timeout=8)
                resp.raise_for_status()
                data = resp.json()
                result = data.get("chart", {}).get("result")
                if not result:
                    continue

                quote = result[0].get("indicators", {}).get("quote", [{}])[0]
                raw_closes = quote.get("close", [])
                raw_highs = quote.get("high", [])
                raw_lows = quote.get("low", [])

                closes, highs, lows = [], [], []
                for idx, c_val in enumerate(raw_closes):
                    if c_val is not None:
                        c_f = float(c_val)
                        h_f = (
                            float(raw_highs[idx])
                            if idx < len(raw_highs) and raw_highs[idx] is not None
                            else c_f
                        )
                        l_f = (
                            float(raw_lows[idx])
                            if idx < len(raw_lows) and raw_lows[idx] is not None
                            else c_f
                        )
                        closes.append(c_f)
                        highs.append(h_f)
                        lows.append(l_f)

                if len(closes) >= 35:
                    return closes, highs, lows
            except Exception as e:
                last_err = e
        time.sleep(0.5)

    raise RuntimeError(f"Не удалось получить свечи из сети ({last_err})")


def fetch_web_headlines(limit=3):
    ts_bust = int(time.time())
    rss_urls = [
        f"https://feeds.marketwatch.com/marketwatch/marketpulse/?_={ts_bust}",
        f"https://www.fxstreet.com/rss/news?_={ts_bust}",
    ]
    headers = {"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"}
    headlines = []

    for url in rss_urls:
        try:
            resp = requests.get(url, headers=headers, timeout=7)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            for item in root.findall(".//item"):
                title_el = item.find("title")
                if title_el is not None and title_el.text:
                    title = title_el.text.strip()
                    low_t = title.lower()
                    if any(
                        k in low_t
                        for k in (
                            "aud",
                            "usd",
                            "dollar",
                            "fed",
                            "rba",
                            "forex",
                            "rate",
                            "inflation",
                        )
                    ):
                        if title not in headlines:
                            headlines.append(title)
                    if len(headlines) >= limit:
                        break
            if len(headlines) >= limit:
                break
        except Exception:
            continue

    return headlines


def compute_metrics(closes, highs, lows):
    jaw = sma(closes, 13)
    teeth = sma(closes, 8)
    lips = sma(closes, 5)

    ema12 = ema(closes, 12)
    ema26 = ema(closes, 26)
    if not ema12 or not ema26 or ema26[-1] is None:
        return None, "Недостаточно данных для MACD."

    macd_line = [
        (a - b) if (a is not None and b is not None) else None
        for a, b in zip(ema12, ema26)
    ]
    valid_macd = [x for x in macd_line if x is not None]
    sig_line = ema(valid_macd, 9)
    if not sig_line or sig_line[-1] is None:
        return None, "Недостаточно данных для сигнальной линии MACD."

    rsi_val = calc_rsi(closes, 14)
    if rsi_val is None:
        return None, "Недостаточно данных для RSI."

    c = closes[-1]
    c_5 = closes[-6] if len(closes) >= 6 else closes[-2]
    move_5 = c - c_5

    j, t, l = jaw[-1], teeth[-1], lips[-1]
    m, s = valid_macd[-1], sig_line[-1]
    m_prev = valid_macd[-2] if len(valid_macd) >= 2 else m
    s_prev = sig_line[-2] if len(sig_line) >= 2 else s
    hist_now = m - s
    hist_prev = m_prev - s_prev

    recent_high = max(highs[-20:])
    recent_low = min(lows[-20:])
    range_20 = recent_high - recent_low
    range_pips = range_20 * 10000
    spread = max(j, t, l) - min(j, t, l)

    if range_20 > 0:
        pos_pct = ((c - recent_low) / range_20) * 100.0
    else:
        pos_pct = 50.0

    if spread < 0.00015:
        ma_state = "сжаты / боковик"
    elif l > t > j:
        ma_state = "веер вверх (5 > 8 > 13)"
    elif l < t < j:
        ma_state = "веер вниз (5 < 8 < 13)"
    else:
        ma_state = "переход / пересечение"

    if rsi_val >= 70:
        rsi_note = "перекупленность (высокий риск отката)"
        rsi_zone = "HIGH"
    elif rsi_val <= 30:
        rsi_note = "перепроданность (возможен отскок)"
        rsi_zone = "LOW"
    else:
        rsi_note = "рабочая зона"
        rsi_zone = "MID"

    up_pts = 0
    if l > t > j:
        up_pts += 1
    if m > s:
        up_pts += 1
    if hist_now > hist_prev:
        up_pts += 1
    if 48 < rsi_val < 72:
        up_pts += 1
    if spread >= 0.00015:
        up_pts += 1

    dn_pts = 0
    if l < t < j:
        dn_pts += 1
    if m < s:
        dn_pts += 1
    if hist_now < hist_prev:
        dn_pts += 1
    if 28 < rsi_val < 52:
        dn_pts += 1
    if spread >= 0.00015:
        dn_pts += 1

    if spread < 0.00015:
        sig_type = "FLAT"
        verdict = "⏸ ФЛЭТ — лучше пропустить"
        action_tip = "Рынок зажат, скользящие рядом — много ложных дёрганий."
    elif up_pts >= 4 and rsi_val < 72:
        sig_type = "UP"
        verdict = f"🟢 ИМПУЛЬС ВВЕРХ ({up_pts}/5)"
        action_tip = "Тренд и импульс на стороне роста, но смотри на сопротивление сверху."
    elif dn_pts >= 4 and rsi_val > 28:
        sig_type = "DOWN"
        verdict = f"🔴 ИМПУЛЬС ВНИЗ ({dn_pts}/5)"
        action_tip = "Тренд и импульс на стороне снижения, следи за поддержкой снизу."
    else:
        sig_type = "WAIT"
        verdict = f"⏳ НЕОПРЕДЕЛЁННОСТЬ (UP {up_pts}/5 | DN {dn_pts}/5)"
        action_tip = "Сигналы противоречат друг другу — лучше дождаться чёткого перевеса."

    return {
        "price": c,
        "move_5": move_5,
        "recent_high": recent_high,
        "recent_low": recent_low,
        "range_pips": range_pips,
        "pos_pct": pos_pct,
        "ma_state": ma_state,
        "macd_above": m > s,
        "hist_growing": hist_now > hist_prev,
        "rsi": rsi_val,
        "rsi_note": rsi_note,
        "rsi_zone": rsi_zone,
        "up_pts": up_pts,
        "dn_pts": dn_pts,
        "sig_type": sig_type,
        "verdict": verdict,
        "action_tip": action_tip,
        "price_bucket": round(c, 4),
    }, None


def build_analysis(mode="full"):
    global scan_counter
    with state_lock:
        scan_counter += 1
        current_scan = scan_counter

    now_str = time.strftime("%H:%M:%S")

    try:
        closes, highs, lows = fetch_market_data()
    except Exception as e:
        return "ERROR", f"⚠️ Ошибка получения данных [{now_str} #{current_scan}]:\n{e}", None, None

    info, err = compute_metrics(closes, highs, lows)
    if err:
        return "ERROR", f"⚠️ [{now_str} #{current_scan}] {err}", None, None

    if mode == "fast":
        msg = (
            f"⚡ БЫСТРЫЙ СИГНАЛ • AUD/USD ({INTERVAL})\n"
            f"🕒 [{now_str}] • Проверка #{current_scan}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"• Цена: {info['price']:.5f} (за 5 свечей: {info['move_5']:+.5f})\n"
            f"• Итог: {info['verdict']}\n"
            f"• RSI (14): {info['rsi']:.1f} ({info['rsi_note']})\n"
            f"• Скользящие: {info['ma_state']}\n"
            f"• Диапазон 20: {info['recent_low']:.5f} — {info['recent_high']:.5f}"
        )
        return info["sig_type"], msg, info["price_bucket"], info["rsi_zone"]

    if mode == "levels":
        msg = (
            f"🎯 УРОВНИ И ЗОНЫ • AUD/USD ({INTERVAL})\n"
            f"🕒 [{now_str}] • Проверка #{current_scan}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"• Текущая цена: {info['price']:.5f}\n"
            f"• Сопротивление (хай 20): {info['recent_high']:.5f}\n"
            f"• Поддержка (лоу 20): {info['recent_low']:.5f}\n"
            f"• Ширина диапазона: {info['range_pips']:.1f} п.\n"
            f"• Положение в диапазоне: {info['pos_pct']:.0f}%\n"
            f"• Зона RSI (14): {info['rsi']:.1f} — {info['rsi_note']}\n\n"
            f"💡 Подсказка: чем ближе цена к 100% диапазона и RSI ≥ 70, "
            f"тем выше риск остановки или отката; у 0% и RSI ≤ 30 — возможен отскок."
        )
        return info["sig_type"], msg, info["price_bucket"], info["rsi_zone"]

    macd_line_txt = "выше сигнальной" if info["macd_above"] else "ниже сигнальной"
    hist_txt = "импульс усиливается" if info["hist_growing"] else "импульс ослабевает"

    msg = (
        f"📊 ПОЛНЫЙ РАЗБОР • AUD/USD ({INTERVAL})\n"
        f"🕒 [{now_str}] • Проверка #{current_scan}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• Итог: {info['verdict']}\n"
        f"• Цена: {info['price']:.5f} (за 5 свечей: {info['move_5']:+.5f})\n"
        f"• Ориентиры (20 свечей): {info['recent_low']:.5f} — {info['recent_high']:.5f} ({info['range_pips']:.1f} п.)\n\n"
        f"📌 Разбор индикаторов:\n"
        f"1. Скользящие (5/8/13): {info['ma_state']}\n"
        f"2. MACD: {macd_line_txt}, {hist_txt}\n"
        f"3. RSI (14): {info['rsi']:.1f} — {info['rsi_note']}\n"
        f"4. Оценка баллов: Вверх {info['up_pts']}/5 | Вниз {info['dn_pts']}/5\n\n"
        f"💡 Вывод: {info['action_tip']}"
    )
    return info["sig_type"], msg, info["price_bucket"], info["rsi_zone"]


def background_scanner():
    global last_alert_state
    while True:
        try:
            with state_lock:
                is_auto = auto_mode
            if is_auto:
                sig_type, msg, price_bucket, rsi_zone = build_analysis(mode="fast")
                state_now = (sig_type, price_bucket, rsi_zone)
                with state_lock:
                    prev_state = last_alert_state
                if sig_type in ("UP", "DOWN") and state_now != prev_state:
                    bot.send_message(
                        CHAT_ID,
                        f"🔔 АВТО-СИГНАЛ\n\n{msg}",
                        reply_markup=main_keyboard(),
                    )
                    with state_lock:
                        last_alert_state = state_now
                elif sig_type in ("FLAT", "WAIT"):
                    with state_lock:
                        last_alert_state = None
                elif sig_type == "ERROR":
                    print(msg)
        except Exception as e:
            print("Ошибка в фоновом сканере:", e)
        time.sleep(CHECK_EVERY)


@bot.message_handler(commands=["start"])
def cmd_start(message):
    bot.send_message(
        message.chat.id,
        "🤖 Бот по AUD/USD готов к работе.\n\n"
        "Все ответы обновляются в реальном времени с отметкой времени и номера проверки — "
        "перезапускать скрипт каждый раз не нужно.\n\n"
        "Выбери нужную кнопку в меню снизу 👇",
        reply_markup=main_keyboard(),
    )


@bot.message_handler(commands=["help"])
def cmd_help(message):
    send_help(message.chat.id)


def send_help(chat_id):
    help_text = (
        "❓ СПРАВКА ПО ФУНКЦИЯМ БОТА\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• 📊 Полный разбор — цена, движение за 5 свечей, диапазон 20 свечей, "
        "состояние скользящих (5/8/13), MACD, RSI (14), баллы UP/DOWN и вывод.\n"
        "• ⚡ Быстрый сигнал — короткая сводка по текущему импульсу и RSI.\n"
        "• 🎯 Уровни и зоны — ближайшие хай/лоу за 20 свечей, ширина диапазона в пунктах, "
        "позиция цены в % и зоны перекупленности/перепроданности.\n"
        "• 📰 Инфо из сети — свежие рыночные заголовки по USD / AUD / ставкам / инфляции.\n"
        "• 🔄 Авто: Вкл/Выкл — включает или выключает авто-уведомления при сильных импульсах "
        "и смене ценовой/RSI зоны.\n"
        "• ❓ Справка — эта подсказка."
    )
    bot.send_message(chat_id, help_text, reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: m.text == "📊 Полный разбор" or m.text == "/check")
def handle_full(message):
    _, text, _, _ = build_analysis(mode="full")
    bot.send_message(message.chat.id, text, reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: m.text == "⚡ Быстрый сигнал" or m.text == "/fast")
def handle_fast(message):
    _, text, _, _ = build_analysis(mode="fast")
    bot.send_message(message.chat.id, text, reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: m.text == "🎯 Уровни и зоны" or m.text == "/levels")
def handle_levels(message):
    _, text, _, _ = build_analysis(mode="levels")
    bot.send_message(message.chat.id, text, reply_markup=main_keyboard())


@bot.message_handler(func=lambda m: m.text == "📰 Инфо из сети" or m.text == "/news")
def handle_news(message):
    headlines = fetch_web_headlines(limit=3)
    now_str = time.strftime("%H:%M:%S")
    if not headlines:
        bot.send_message(
            message.chat.id,
            f"📰 [{now_str}] Сейчас не удалось подтянуть свежие заголовки по USD/AUD из внешних лент.",
            reply_markup=main_keyboard(),
        )
        return
    formatted = "\n".join(f"• {h}" for h in headlines)
    bot.send_message(
        message.chat.id,
        f"📰 Свежие заголовки из сети [{now_str}]:\n\n{formatted}\n\n"
        f"💡 Новости по ставкам ФРС/РБА и инфляции часто вызывают резкие импульсы на графике.",
        reply_markup=main_keyboard(),
    )


@bot.message_handler(
    func=lambda m: m.text == "🔄 Авто: Вкл/Выкл" or m.text in ("/auto_on", "/auto_off")
)
def handle_auto(message):
    global auto_mode
    with state_lock:
        if message.text == "/auto_on":
            auto_mode = True
        elif message.text == "/auto_off":
            auto_mode = False
        else:
            auto_mode = not auto_mode
        status = "ВКЛЮЧЕНЫ ✅" if auto_mode else "ВЫКЛЮЧЕНЫ 🔕"

    bot.send_message(
        message.chat.id,
        f"🔄 Авто-уведомления {status}.",
        reply_markup=main_keyboard(),
    )


@bot.message_handler(func=lambda m: m.text == "❓ Справка")
def handle_help_btn(message):
    send_help(message.chat.id)


if __name__ == "__main__":
    print("Запуск фонового сканера и health-сервера...")
    threading.Thread(target=start_health_server, daemon=True).start()
    threading.Thread(target=background_scanner, daemon=True).start()
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=20, long_polling_timeout=20)
        except Exception as e:
            print("Перезапуск polling после сбоя:", e)
            time.sleep(3)
              
