"""API мини-приложения. Пользователь проверяется по подписи Telegram."""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
from urllib.parse import parse_qsl, urlparse

import requests

import event
import features
import media
import monitor
import pages
from core import (ALLOWED_USERS, BOT_TOKEN, DEVELOPER, STYLES, VERSION, BotError, bot_name,
                  chat_info, chat_locks, chat_style, history, is_owner, log, safe, save_style, send, set_talk, state,
                  state_lock, transcribe, update_chat)

last_request = {}
# поиск Google для куба: ключи хранятся только в переменных Render, в страницу они не попадают
GOOGLE_KEY = os.environ.get("GOOGLE_API_KEY", "").strip()
GOOGLE_CX = os.environ.get("GOOGLE_CX", "").strip()


def google_search(query, start=1):
    """Пять результатов Google Custom Search. Ключ не попадает ни в ответ, ни в логи."""
    if not (GOOGLE_KEY and GOOGLE_CX):
        raise BotError("Поиск Google не подключён.")
    try:
        r = requests.get("https://www.googleapis.com/customsearch/v1", timeout=15, params={
            "key": GOOGLE_KEY, "cx": GOOGLE_CX, "q": query[:300], "num": 5, "lr": "lang_ru",
            "start": max(1, min(91, start))})
    except requests.RequestException:
        raise BotError("Google не ответил, попробуй чуть позже.")
    if r.status_code == 429:
        raise BotError("Лимит запросов Google на сегодня исчерпан.")
    if not r.ok:
        log.warning("Google Search: HTTP %s", r.status_code)
        raise BotError("Поиск Google сейчас недоступен.")
    items = []
    for item in r.json().get("items", []):
        link = str(item.get("link", ""))
        if not link.startswith(("http://", "https://")):
            continue
        meta = ((item.get("pagemap") or {}).get("metatags") or [{}])[0]
        items.append({"title": str(item.get("title", "Без названия"))[:200], "url": link[:500],
                      "domain": (urlparse(link).hostname or "").removeprefix("www."),
                      "snippet": str(item.get("snippet", ""))[:300],
                      "date": str(meta.get("article:published_time") or meta.get("og:updated_time") or "")[:10]})
    return {"items": items, "next": start + 5}


def check_init_data(init_data):
    """Возвращает данные пользователя, если подпись верна и не старше суток."""
    try:
        fields = dict(parse_qsl(init_data, strict_parsing=True))
        received = fields.pop("hash")
        check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            return None
        if time.time() - int(fields["auth_date"]) > 86400:
            return None
        user = json.loads(fields["user"])
        return user if isinstance(user.get("id"), int) else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def throttle(user_id):
    if time.time() - last_request.get(user_id, 0) < 2:
        raise BotError("Не так быстро.")
    last_request[user_id] = time.time()


def read_upload(body):
    try:
        data = base64.b64decode(str(body.get("data", "")), validate=True)
    except ValueError:
        data = b""
    if not data:
        raise BotError("Файл пустой или не прочитался.")
    if len(data) > 5 * 1024 * 1024:
        raise BotError("В приложении файлы до 5 МБ. Побольше пришли боту в чат.")
    return data


def api(action, body, ask, ask_file):
    """Возвращает (HTTP-код, ответ). ask и ask_file отвечают на сообщения и файлы."""
    user = check_init_data(str(body.get("initData", "")))
    if not user:
        return 401, {"error": "Открой приложение из Telegram заново."}
    uid, owner = user["id"], is_owner(user)
    if ALLOWED_USERS and str(uid) not in ALLOWED_USERS and not owner:
        return 403, {"error": "Доступ закрыт."}
    if action.startswith("admin_") and not owner:
        return 403, {"error": "Только для владельца."}
    text = str(body.get("text", "")).strip()[:3500]
    try:
        if action == "me":
            saved = state["chats"].get(str(uid), {})
            return 200, {"name": bot_name(uid), "owner": owner, "style": chat_style(uid),
                         "news": saved.get("news", False), "talk": saved.get("talk", False),
                         "developer": DEVELOPER, "version": VERSION, "lang": pages.chat_language(uid),
                         "google": bool(GOOGLE_KEY and GOOGLE_CX), "event": bool(event.current),
                         "reminders": features.list_reminders(uid, uid)}
        if action == "chat":
            if not text:
                raise BotError("Напиши что-нибудь.")
            throttle(uid)
            with chat_locks[uid]:
                return 200, ask(uid, user, text)
        if action == "gsearch":
            if not text:
                raise BotError("Напиши, что искать.")
            throttle(uid)
            return 200, google_search(text, int(body.get("start", 1)))
        if action == "file":
            data = read_upload(body)
            throttle(uid)
            with chat_locks[uid]:
                return 200, ask_file(uid, str(body.get("name", "file"))[:150],
                                     str(body.get("mime", "")), data, text)
        if action == "voice":
            data = read_upload(body)
            throttle(uid)
            return 200, {"text": transcribe(media.to_ogg(data))}
        if action == "reset":
            history[uid].clear()
            return 200, {"ok": True}
        if action == "settings":
            changes = {k: body[k] for k in ("news",) if isinstance(body.get(k), bool)}
            if isinstance(body.get("talk"), bool):
                set_talk(uid, body["talk"])
            if body.get("style") in STYLES:
                save_style(uid, body["style"])
                history[uid].clear()
            chat_info(uid)
            if body.get("lang") == "auto":
                changes["lang"] = None
            elif body.get("lang") in pages.LANGUAGES:
                changes["lang"] = body["lang"]
            update_chat(uid, **changes)
            return 200, {"ok": True}
        if action == "remind":
            message = features.add_reminder(uid, user, text)
            return 200, {"message": message, "reminders": features.list_reminders(uid, uid)}
        if action == "delremind":
            features.delete_reminder(uid, uid, int(body.get("id", 0)))
            return 200, {"reminders": features.list_reminders(uid, uid)}
        if action == "admin_stats":
            with state_lock:
                saved = [(i, dict(c)) for i, c in state["chats"].items()]
                reminders = len(state["reminders"])
            # режим может читаться из Telegram, поэтому уже без общей блокировки
            chats = [{"id": i, "title": c["title"] or i, "group": int(i) < 0, "news": c["news"],
                      "talk": c["talk"], "style": chat_style(int(i)), "name": bot_name(int(i))}
                     for i, c in saved]
            return 200, {"chats": chats, "reminders": reminders}
        if action == "admin_set":
            chat_id = int(body.get("id", 0))
            if str(chat_id) not in state["chats"]:
                raise BotError("Нет такого чата.")
            changes = {}
            if body.get("style") in STYLES:
                save_style(chat_id, body["style"])
                history[chat_id].clear()
            if isinstance(body.get("talk"), bool):
                set_talk(chat_id, body["talk"])
            update_chat(chat_id, **changes)
            return 200, {"ok": True}
        if action == "admin_panel":
            return 200, {"url": monitor.link()}
        if action == "admin_broadcast":
            if not text:
                raise BotError("Пустая новость.")

            def run():
                result = features.broadcast(text)
                message = ("Другая рассылка ещё идёт, эта не отправлена." if result is None
                           else f"Рассылка завершена. Доставлено: {result[0]}, ошибок: {result[1]}.")
                try:
                    send(uid, message)
                except Exception as e:
                    log.warning("Отчёт о рассылке: %s", safe(e))

            threading.Thread(target=run, daemon=True).start()
            return 200, {"message": "Рассылка запущена, отчёт придёт в личку."}
        if action == "event":  # что показывать пользователю на вкладке «Ивент»
            return 200, {"event": event.public()}
        if action == "event_game":
            code = event.game_code()
            if code is None:
                raise BotError("В этом ивенте нет игры.")
            return 200, {"code": code}
        if action == "event_polls":  # опросы и тест приходят в личку бота
            throttle(uid)
            try:
                count = event.send_polls(uid)
            except BotError:
                raise
            except Exception as e:
                log.warning("Ивент: опросы из приложения: %s", safe(e))
                raise BotError("Не смог прислать вопросы. Напиши мне в чат /start и повтори.")
            return 200, {"message": f"Прислал в чат: {count}. Закрой приложение и отвечай там."}
        if action == "admin_event_get":
            return 200, {"event": event.meta()}
        if action == "admin_event_save":
            return 200, {"event": event.set_event(body.get("event"))}
        if action == "admin_event_clear":
            event.clear()
            return 200, {"event": None, "message": "Ивент выключен."}
        if action == "admin_event_send":
            if not event.current:
                raise BotError("Сначала сохрани ивент.")
            if body.get("target") != "all":  # проверка на себе
                event.send_to(uid)
                return 200, {"message": "Отправил тебе в чат с ботом."}

            def run_event():
                result = event.broadcast()
                message = ("Другая рассылка ещё идёт, ивент не разослан." if result is None
                           else f"Ивент разослан. Доставлено: {result[0]}, ошибок: {result[1]}.")
                try:
                    send(uid, message)
                except Exception as e:
                    log.warning("Отчёт о рассылке ивента: %s", safe(e))

            threading.Thread(target=run_event, daemon=True).start()
            return 200, {"message": "Рассылка ивента запущена, отчёт придёт в личку."}
        return 404, {"error": "Неизвестный запрос."}
    except BotError as e:
        return 400, {"error": str(e)}
    except (ValueError, TypeError):
        return 400, {"error": "Неверный запрос."}
    except Exception as e:
        log.error("Приложение: %s", safe(e))
        return 500, {"error": "Что-то пошло не так."}
