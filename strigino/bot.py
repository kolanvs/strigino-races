"""Обработка входящих сообщений бота.

Главная команда по ТЗ — просто число от 2 до 30: период опроса табло в
минутах. Остальное — вспомогательные команды.
"""

import logging
import re
from html import escape

from . import notify
from .telegram import TelegramError
from .timeutil import parse_iso, to_local

log = logging.getLogger("strigino.bot")

MIN_INTERVAL = 2
MAX_INTERVAL = 30
CHOICES = (5, 10, 15, 30, 60)
PERSONAL = {
    "/period": ("delivery_period", "🕒 Период уведомлений"),
    "/mythreshold": ("delay_threshold", "⏳ Мой порог задержки"),
}

BUTTON_LABELS = {
    "/arrivals": "🛬 Табло прилётов",
    "/flights": "✈️ Табло вылетов",
    "/status": "📊 Статус бота",
    "/intervals": "⏱ Интервалы",
    "/users": "👥 Активные",
    "/inactive_users": "🔕 Неактивные",
    "/threshold": "🔔 Порог задержки",
    "/help": "❓ Справка",
    "/stop": "🔕 Отключить оповещения",
    "/start": "🔔 Включить оповещения",
}
BUTTON_LABELS.update({cmd: label for cmd, (_, label) in PERSONAL.items()})
BUTTON_COMMANDS = {label: command for command, label in BUTTON_LABELS.items()}
def choice_label(command, minutes):
    icon = PERSONAL[command][1].split()[0]
    return icon + (" 1 час" if minutes == 60 else f" {minutes} мин")


for cmd in PERSONAL:
    for minutes in CHOICES:
        BUTTON_COMMANDS[choice_label(cmd, minutes)] = f"{cmd} {minutes}"
BUTTON_COMMANDS["👥 Пользователи"] = "/users"  # ранее отправленная клавиатура

_NUMBER_RE = re.compile(r"^\s*(\d{1,3})\s*$")


class BotHandler:
    """Разбирает команды и обновляет настройки в базе."""

    def __init__(self, db, monitor, config):
        self.db = db
        self.monitor = monitor
        self.config = config

    # -- доступ ----------------------------------------------------------

    def _is_allowed(self, chat_id):
        """Пускать либо перечисленные в конфиге чаты, либо любые.

        Если allowed_chat_ids пуст, бот открыт: это удобно для личного
        бота, чей токен известен только владельцу.
        """
        if not self.config.allowed_chat_ids:
            return True
        return str(chat_id) in {str(x) for x in self.config.allowed_chat_ids}

    def _private_owner(self, message):
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        return (bool(self.config.admin_user_id) and not sender.get("is_bot")
                and not message.get("sender_chat") and chat.get("type") == "private"
                and sender.get("id") == chat.get("id") == self.config.admin_user_id)

    def _mode_key(self):
        return f"admin_mode:{self.config.admin_user_id}"

    def _private_admin(self, message):
        return (self._private_owner(message)
                and self.db.get_setting(self._mode_key(), "admin") == "admin")

    def reply_keyboard(self, update):
        message = update["message"]
        chat = message["chat"]
        if chat.get("type") != "private" or not self._is_allowed(chat["id"]):
            return None
        if self._private_admin(message):
            rows = [["/flights", "/status"], ["/users", "/inactive_users"], ["/threshold", "/help"]]
        else:
            rows = [["/flights", "/help"]]
        subscription_command = "/stop" if self.db.is_chat_active(chat["id"]) else "/start"
        rows.extend([["/arrivals"], list(PERSONAL), [subscription_command]])
        keyboard = [[BUTTON_LABELS[command] for command in row] for row in rows]
        text = message.get("text", "").strip()
        command = BUTTON_COMMANDS.get(text, text).lower().split("@")[0]
        if command in PERSONAL:
            choices = [choice_label(command, n) for n in CHOICES]
            keyboard = [choices[:3], choices[3:], [BUTTON_LABELS["/help"]]]
        return {"keyboard": keyboard, "resize_keyboard": True}

    # -- обработка -------------------------------------------------------

    def handle_update(self, update):
        """Вернуть текст ответа (или None, если отвечать не нужно)."""
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip()
        if chat_id is None or not text:
            return None, None

        if not self._is_allowed(chat_id):
            log.warning("сообщение из неразрешённого чата %s", chat_id)
            return chat_id, "Этот чат не в списке разрешённых."

        title = chat.get("title") or " ".join(
            filter(None, [chat.get("first_name"), chat.get("last_name")])) or ""

        text = BUTTON_COMMANDS.get(text, text)
        command = text.split()[0].lower().split("@")[0]
        sender = message.get("from") or {}
        user_id = sender.get("id")
        known_user = (type(user_id) is int and user_id > 0
                      and not sender.get("is_bot") and not message.get("sender_chat"))
        if known_user:
            self.db.remember_user(sender)
        private = known_user and chat.get("type") == "private" and chat_id == user_id
        admin = self._private_admin(message)
        if command == "/admin" and self._private_owner(message):
            self.db.set_setting(self._mode_key(), "user" if admin else "admin")
            if admin:
                return chat_id, "Включён режим пользователя. Вернуться к управлению — /admin."
            return chat_id, "Включён режим администратора."
        help_text = notify.HELP_TEXT + (notify.ADMIN_HELP if admin else "")

        if private and command in PERSONAL:
            field, label = PERSONAL[command]
            parts = text.split()
            default = 5 if command == "/period" else self.monitor.threshold
            if len(parts) == 1:
                current = self.db.preference(chat_id, field, default)
                return chat_id, f"{label} · сейчас {current} мин. Выберите значение."
            if len(parts) != 2 or parts[1] not in {str(n) for n in CHOICES}:
                return chat_id, "Доступные значения: 5, 10, 15, 30 или 60 минут."
            value = self.db.preference(chat_id, field, default, int(parts[1]))
            return chat_id, f"{label}: {value} мин. Настройка сохранена."

        if command == "/myid" and private:
            return chat_id, "Ваш Telegram ID: <code>%d</code>" % user_id

        if command in ("/start", "/subscribe"):
            self.db.add_chat(chat_id, title)
            return chat_id, notify.SUBSCRIBED_TEXT + "\n" + help_text

        if command in ("/stop", "/unsubscribe"):
            self.db.deactivate_chat(chat_id)
            return chat_id, "Оповещения отключены. /start — включить снова."

        if command == "/help":
            return chat_id, help_text

        if admin and command == "/intervals":
            return chat_id, ("Период опроса: <b>%d мин</b>\nПорог задержки: <b>%d мин</b>"
                             % (self.monitor.interval_minutes, self.monitor.threshold))

        if admin and command == "/status":
            self.db.add_chat(chat_id, title)
            return chat_id, notify.status_message(
                self.monitor.interval_minutes,
                self.monitor.threshold,
                self.db.stats(),
                parse_iso(self.db.get_setting("last_poll_utc")),
                self.monitor.last_error,
            )

        if command in ("/flights", "/arrivals"):
            self.db.add_chat(chat_id, title)
            arrivals = command == "/arrivals"
            rows = self.db.active_flights("arr" if arrivals else "dep")
            return chat_id, notify.flights_message(
                rows[:20], self.config.include_flight_number, arrivals)

        if admin and command == "/threshold":
            return chat_id, self._set_threshold(text)

        number = _NUMBER_RE.match(text)
        if admin and number:
            self.db.add_chat(chat_id, title)
            return chat_id, self._set_interval(int(number.group(1)))

        if admin:
            match = re.fullmatch(r"(/users|/inactive_users)(?:_([1-9][0-9]{0,8}))?", command)
            if match:
                return chat_id, self._users(match.group(1), int(match.group(2) or 1))

        return chat_id, ("Не понял команду.\n\n" + help_text)

    def _users(self, command, page):
        size = 15
        active = command == "/users"
        rows = self.db.user_page(active, (page - 1) * size, size + 1)
        title = "Активные пользователи" if active else "Неактивные пользователи"
        lines = ["<b>%s</b> · стр. %d · время аэропорта" % (title, page)]
        for row in rows[:size]:
            user_id = row["user_id"]
            url = ("https://t.me/" + row["username"] if row["username"]
                   else "tg://user?id=%d" % user_id)
            name = escape((row["name"] or str(user_id))[:80])
            lines.append('\n<a href="%s">%s</a> · <code>%d</code>' % (escape(url), name, user_id))
            if row["added_utc"]:
                first = to_local(parse_iso(row["added_utc"])).strftime("%d.%m.%Y %H:%M")
                lines.append("Первая подписка: " + first)
                if not active:
                    stopped = parse_iso(row["deactivated_utc"])
                    when = to_local(stopped).strftime("%d.%m.%Y %H:%M") if stopped else "дата неизвестна"
                    lines.append("Отключение: " + when)
            else:
                lines.append("Подписки ещё не было")
        if not rows:
            lines.append("На этой странице нет пользователей.")
        if len(rows) > size:
            lines.append("Дальше → %s_%d" % (command, page + 1))
        return "\n".join(lines)

    def _set_interval(self, minutes):
        if not MIN_INTERVAL <= minutes <= MAX_INTERVAL:
            return ("Период опроса задаётся числом от %d до %d минут."
                    % (MIN_INTERVAL, MAX_INTERVAL))
        self.db.set_setting("poll_interval_minutes", minutes)
        log.info("период опроса изменён на %d мин.", minutes)
        return "Период проверки табло: %d мин. Изменения применятся к следующему циклу." % minutes

    def _set_threshold(self, text):
        parts = text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            return ("Укажите порог в минутах, например: /threshold 10\n"
                    "Сейчас: %d мин." % self.monitor.threshold)
        value = int(parts[1])
        if not 1 <= value <= 600:
            return "Порог задержки задаётся числом от 1 до 600 минут."
        self.db.set_setting("min_delay_minutes", value)
        return "Оповещать о задержках от %d мин." % value


def poll_updates(client, db, handler, offset_key="telegram_offset", timeout=25):
    """Один цикл long polling: забрать обновления и ответить на них."""
    offset = db.get_setting(offset_key)
    offset = int(offset) if offset else None

    updates = client.get_updates(offset=offset, timeout=timeout)
    for update in updates or []:
        db.set_setting(offset_key, update["update_id"] + 1)
        try:
            chat_id, reply = handler.handle_update(update)
        except Exception:
            log.exception("ошибка обработки обновления %s", update.get("update_id"))
            continue
        if chat_id is not None and reply:
            try:
                client.send_message(chat_id, reply, reply_markup=handler.reply_keyboard(update))
            except TelegramError as exc:
                log.error("не удалось ответить в чат %s: %s", chat_id, exc)
    return len(updates or [])
