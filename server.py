"""Telegram-уведомления для онлайн-записи. Хостинг: Render (web service).

Переменные окружения (задаются в Render, в код и в чат не вставляются):
  BOT_TOKEN                 токен от @BotFather
  FIREBASE_SERVICE_ACCOUNT  JSON ключа сервисного аккаунта Firebase
  CRON_KEY                  случайная строка, ею GitHub Actions вызывает /tick
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import request

import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
CRON_KEY = os.environ["CRON_KEY"].strip()
ORIGIN = os.environ.get("ALLOWED_ORIGIN", "https://webstudio-kz.github.io")
BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "")
TZ = dt.timezone(dt.timedelta(hours=5))  # Казахстан
TICK_SECONDS = 300  # как часто бот сам проверяет, кому пора напомнить
HOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]
BID = re.compile(r"[a-z0-9-]{1,40}_m\d{1,2}_\d{4}-\d{2}-\d{2}_\d{4}")
HEX = re.compile(r"[0-9a-f]{32}")

firebase_admin.initialize_app(credentials.Certificate(json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])))
db = firestore.client()


def tg(method, **data):
    req = request.Request(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                          json.dumps(data).encode(), {"Content-Type": "application/json"})
    try:
        with request.urlopen(req, timeout=15) as r:
            return r.status == 200
    except Exception as e:  # токен не должен попасть в логи
        print("telegram error:", method, type(e).__name__, getattr(e, "code", ""))
        return False


def send(chat, text):
    return tg("sendMessage", chat_id=chat, text=text)


def when(b):
    d = dt.date.fromisoformat(b["date"])
    return f'{d:%d.%m} в {b["t"][:2]}:{b["t"][2:]}'


def claim(ref, field, allow):
    """Атомарно помечает документ, чтобы одно сообщение не ушло дважды."""
    @firestore.transactional
    def run(tx):
        snap = ref.get(transaction=tx)
        data = snap.to_dict() if snap.exists else None
        if not data or data.get(field) or not allow(data):
            return None
        tx.update(ref, {field: firestore.SERVER_TIMESTAMP})
        return data
    return run(db.transaction())


def fresh(ts, hours):
    return ts is not None and dt.datetime.now(dt.timezone.utc) - ts < dt.timedelta(hours=hours)


def on_new(bid):
    b = claim(db.collection("bookings").document(bid), "notifiedAt",
              lambda d: d.get("status") == "new" and fresh(d.get("createdAt"), 1))
    if not b:
        return
    subs = db.collection("tgchats").document(b["site"]).get().to_dict() or {}
    master = f', мастер {b["master"]}' if b.get("master") else ""
    # "chats" получают все записи, поле с id мастера (m1, m2...) только его записи
    for chat in set(subs.get("chats", []) + subs.get(b.get("m", ""), [])):
        send(chat, f'Новая запись: {when(b)}\n{b["svc"]}{master}\n{b["name"]}, {b["phone"]}')


def on_cancel(bid):
    b = claim(db.collection("bookings").document(bid), "cancelNotifiedAt",
              lambda d: d.get("status") == "canceled" and d.get("clientChat"))
    if b:
        send(b["clientChat"], f'Ваша запись {when(b)} отменена. Чтобы выбрать другое время, зайдите на сайт.')


def on_start(chat, payload):
    kind, _, code = payload.partition("_")
    if kind == "c" and HEX.fullmatch(code):  # клиент: напоминание о визите
        found = list(db.collection("bookings").where(filter=FieldFilter("rk", "==", code)).limit(1).stream())
        if found and found[0].to_dict().get("status") == "new":
            found[0].reference.update({"clientChat": chat})
            b = found[0].to_dict()
            return send(chat, f'Готово! Напомню о визите {when(b)} ({b["svc"]}) примерно за 2 часа.\nОтключить: /stop')
    if kind == "m" and HEX.fullmatch(code):  # мастер: код из кабинета, действует сутки
        ref = db.collection("tglinks").document(code)
        link = ref.get().to_dict()
        if link and not fresh(link.get("createdAt"), 24):
            ref.delete()
        if link and fresh(link.get("createdAt"), 24):
            target = db.collection("tgchats").document(link["site"])
            unsubscribe(target.get(), chat)  # у одного чата на сайте одна роль: действует последняя ссылка
            target.set({link.get("m") or "chats": firestore.ArrayUnion([chat])}, merge=True)
            ref.delete()
            what = "записи только к вашему мастеру" if link.get("m") else "все новые записи"
            return send(chat, f"Подключено. Сюда будут приходить {what}.\nОтключить: /stop")
    send(chat, "Ссылка не подошла или устарела. Откройте её заново с сайта или из кабинета.")


def unsubscribe(snap, chat):
    fields = [k for k, v in (snap.to_dict() or {}).items() if isinstance(v, list) and chat in v]
    if fields:
        snap.reference.update({k: firestore.ArrayRemove([chat]) for k in fields})


def on_stop(chat):
    for snap in db.collection("tgchats").stream():
        unsubscribe(snap, chat)
    for doc in db.collection("bookings").where(filter=FieldFilter("clientChat", "==", chat)).stream():
        doc.reference.update({"clientChat": firestore.DELETE_FIELD})
    send(chat, "Уведомления отключены.")


def tick():
    """Напоминания клиентам за ~2 часа. Расписание не точное, поэтому окно с запасом."""
    now = dt.datetime.now(TZ)
    sent = 0
    # повтор уведомлений мастеру, если запрос с сайта не дошёл (сервер спал)
    hour_ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    for doc in db.collection("bookings").where(filter=FieldFilter("createdAt", ">", hour_ago)).stream():
        if not doc.to_dict().get("notifiedAt"):
            on_new(doc.id)
    for day in {now.date(), (now + dt.timedelta(days=1)).date()}:
        for doc in db.collection("bookings").where(filter=FieldFilter("date", "==", day.isoformat())).stream():
            d = doc.to_dict()
            if d.get("status") != "new" or not d.get("clientChat") or d.get("remindedAt"):
                continue
            start = dt.datetime.combine(day, dt.time(int(d["t"][:2]), int(d["t"][2:])), TZ)
            if dt.timedelta(0) < start - now <= dt.timedelta(minutes=135):
                b = claim(doc.reference, "remindedAt", lambda x: x.get("status") == "new")
                if b and send(b["clientChat"], f'Напоминание: вы записаны {when(b)}, {b["svc"]}. Ждём вас!'):
                    sent += 1
    return sent


def ticker():
    """Своё расписание: cron в GitHub запускается нерегулярно, на него полагаться нельзя."""
    while True:
        try:
            sent = tick()
            if sent:
                print("reminders sent:", sent, flush=True)
        except Exception as e:  # сбой базы не должен останавливать расписание
            print("tick error:", type(e).__name__, flush=True)
        time.sleep(TICK_SECONDS)


class Handler(BaseHTTPRequestHandler):
    def reply(self, code=200, text="ok"):
        self.send_response(code)
        self.send_header("Access-Control-Allow-Origin", ORIGIN)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        self.reply()

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        length = self.headers.get("Content-Length") or "0"
        size = int(length) if length.isdigit() else -1
        if not 0 <= size <= 20000:
            return self.reply(413, "too big")
        body = self.rfile.read(size).decode("utf-8", "replace")
        try:
            if self.path in ("/new", "/cancel"):
                if not BID.fullmatch(body):
                    return self.reply(400, "bad id")
                (on_new if self.path == "/new" else on_cancel)(body)
            elif self.path == "/tick":
                if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {CRON_KEY}".encode()):
                    return self.reply(403, "no")
                return self.reply(200, f"sent {tick()}")
            elif self.path == "/tg":
                if not hmac.compare_digest(self.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode(), HOOK_SECRET.encode()):
                    return self.reply(403, "no")
                update = json.loads(body)
                msg = (update.get("message") if isinstance(update, dict) else None) or {}
                text, chat = str(msg.get("text") or ""), (msg.get("chat") or {}).get("id")
                if chat and text.startswith("/start"):
                    on_start(chat, text[6:].strip())
                elif chat and text.startswith("/stop"):
                    on_stop(chat)
            else:
                return self.reply(404, "not found")
        except Exception as e:
            print("error:", self.path, type(e).__name__)
            return self.reply(500, "error")
        self.reply()


if __name__ == "__main__":
    if BASE_URL:
        tg("setWebhook", url=BASE_URL + "/tg", secret_token=HOOK_SECRET, allowed_updates=["message"])
    threading.Thread(target=ticker, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Handler).serve_forever()
