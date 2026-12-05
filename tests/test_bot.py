"""Управление ботом: главное — задать период опроса числом от 2 до 30."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from strigino import config as config_module
from strigino.bot import BotHandler
from strigino.db import Database
from strigino.monitor import Monitor


def message(text, chat_id=100500, update_id=1):
    return {"update_id": update_id,
            "message": {"chat": {"id": chat_id, "type": "private",
                                 "first_name": "Николай"},
                        "from": {"id": chat_id, "first_name": "Николай"},
                        "text": text}}


class TestBotHandler(unittest.TestCase):
    def setUp(self):
        handle, self.path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        os.unlink(self.path)
        self.db = Database(self.path)
        self.config = config_module.load(None)
        self.config.admin_user_id = 100500
        self.monitor = Monitor(self.db, self.config)
        self.handler = BotHandler(self.db, self.monitor, self.config)

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.path + suffix)
            except OSError:
                pass

    def reply(self, text, chat_id=100500):
        return self.handler.handle_update(message(text, chat_id))[1]

    # -- периодичность ---------------------------------------------------

    def test_number_sets_poll_interval(self):
        self.assertEqual(self.monitor.interval_minutes, 5)
        reply = self.reply("15")
        self.assertIn("15 мин", reply)
        self.assertEqual(self.monitor.interval_minutes, 15)

    def test_interval_bounds(self):
        for value in ("2", "30"):
            self.reply(value)
            self.assertEqual(self.monitor.interval_minutes, int(value))

        for value in ("1", "31", "0", "100"):
            reply = self.reply(value)
            self.assertIn("от 2 до 30", reply)
        self.assertEqual(self.monitor.interval_minutes, 30)  # не изменился

    def test_interval_survives_whitespace(self):
        self.reply("  7  ")
        self.assertEqual(self.monitor.interval_minutes, 7)

    def test_interval_persists_in_database(self):
        self.reply("12")
        other = Database(self.path)
        self.assertEqual(other.get_int_setting("poll_interval_minutes", 5), 12)
        other.close()

    def test_sending_number_also_subscribes(self):
        self.reply("10")
        self.assertEqual(self.db.active_chats(), ["100500"])

    # -- прочие команды ---------------------------------------------------

    def test_start_subscribes_and_stop_unsubscribes(self):
        self.reply("/start")
        self.assertEqual(self.db.active_chats(), ["100500"])
        self.reply("/stop")
        self.assertEqual(self.db.active_chats(), [])

    def test_command_with_bot_suffix(self):
        reply = self.reply("/status@strigino_bot")
        self.assertIn("Период опроса", reply)

    def test_threshold(self):
        self.assertIn("10 мин", self.reply("/threshold 10"))
        self.assertEqual(self.monitor.threshold, 10)
        self.assertIn("от 1 до 600", self.reply("/threshold 900"))
        self.assertIn("Укажите порог", self.reply("/threshold"))

    def test_unknown_text_gets_help(self):
        self.assertIn("число от 2 до 30", self.reply("привет"))

    def test_flights_on_empty_database(self):
        self.assertIn("нет предстоящих", self.reply("/flights"))

    def test_ignores_updates_without_text(self):
        chat_id, reply = self.handler.handle_update(
            {"update_id": 2, "message": {"chat": {"id": 1}}})
        self.assertIsNone(chat_id)
        self.assertIsNone(reply)

    # -- ограничение доступа ----------------------------------------------

    def test_allowed_chat_ids_block_strangers(self):
        self.config.allowed_chat_ids = ["100500"]
        self.assertIn("Период опроса", self.reply("/status", chat_id=100500))
        self.assertIn("не в списке", self.reply("/status", chat_id=999))

    def test_empty_allow_list_permits_everyone(self):
        self.assertIn("нет предстоящих", self.reply("/flights", chat_id=999))

    def test_reader_menu_and_direct_commands(self):
        for cmd in ("/start", "/help", "/users", "/users_2", "/inactive_users", "/inactive_users_2", "/threshold 33", "27"):
            result = self.reply(cmd, 999)
            for hidden in ("/users", "/inactive_users", "/threshold", "число от 2 до 30", "tg://user"):
                self.assertNotIn(hidden, result)
        self.assertEqual(self.monitor.interval_minutes, 5)
        self.assertEqual(self.monitor.threshold, 1)
        self.assertIn("999", self.reply("/myid", 999))
        self.assertIn("Порог задержки", self.reply("/intervals"))
        for cmd in ("/status", "/status@strigino_bot", "📊 Статус бота",
                    "/intervals", "/intervals@strigino_bot", "⏱ Интервалы"):
            self.assertEqual(self.reply(cmd, 999), self.reply("?", 999))
        self.assertNotIn("/status", self.reply("/help", 999))
        self.assertNotIn("/intervals", self.reply("/help", 999))

    def test_admin_mode_toggle(self):
        self.assertIn("режим пользователя", self.reply("/admin"))
        self.assertEqual(self.handler.reply_keyboard(message("/admin")),
                         self.handler.reply_keyboard(message("/help", 999)))
        for cmd in ("/help", "/users", "/intervals", "/status", "/threshold 20", "25"):
            self.assertEqual(self.reply(cmd), self.reply(cmd, 999))
        self.assertEqual(self.monitor.interval_minutes, 5)
        self.assertEqual(self.monitor.threshold, 1)
        self.assertEqual(self.reply("/admin", 999), self.reply("?", 999))
        with Database(self.path) as reopened:
            handler = BotHandler(reopened, Monitor(reopened, self.config), self.config)
            self.assertNotIn("/admin", handler.handle_update(message("/help"))[1])
        self.assertIn("режим администратора", self.reply("/admin"))
        self.assertIn("/admin", self.reply("/help"))
        self.assertIn("Рейсов в базе", self.reply("/status"))

    def test_private_sender_required(self):
        for chat, sender in (({"id": -5, "type": "group"}, {"id": 100500}),
                             ({"id": 100500, "type": "private"}, {"id": 999}),
                             ({"id": 100500, "type": "private"}, {})):
            for cmd in ("/admin", "/users", "/threshold 15", "20", "/status", "/intervals"):
                _, reply = self.handler.handle_update(
                    {"message": {"chat": chat, "from": sender, "text": cmd}})
                self.assertNotIn("/users", reply)
                self.assertNotIn("Включён режим", reply)
                self.assertNotIn("Рейсов в базе", reply)
                self.assertNotIn("Период опроса:", reply)
            self.assertEqual(self.monitor.interval_minutes, 5)
            self.assertEqual(self.monitor.threshold, 1)
        self.config.admin_user_id = 0
        self.assertNotIn("/users", self.reply("/help"))
        self.reply("20")
        self.assertEqual(self.monitor.interval_minutes, 5)

    def test_user_profiles_and_pagination(self):
        for user_id in range(1, 33):
            self.reply("/start" if user_id <= 17 else "/help", user_id)
        update = message("/stop", 1)
        update["message"]["from"].update(username="test_user", first_name="<Тест>")
        self.handler.handle_update(update)
        self.assertIn("/users", self.reply("/start"))
        result = self.reply("/users")
        self.assertNotIn("test_user", result)
        inactive = self.reply("/inactive_users")
        self.assertIn('href="https://t.me/test_user">&lt;Тест&gt;', inactive)
        self.assertIn("/inactive_users_2", inactive)
        self.assertIn('href="tg://user?id=32"', self.reply("/inactive_users_2"))
        self.assertNotIn('href="tg://user?id=2"', inactive)
        self.assertIn('href="tg://user?id=2"', result)
        self.assertIn("/users_2", result)
        self.assertIn('href="tg://user?id=17"', self.reply("/users_2"))
        self.reply("/start", 1)
        self.assertIn("<code>1</code>", self.reply("/users"))
        self.assertNotIn("<code>1</code>", self.reply("/inactive_users"))

    def test_keyboard_visibility(self):
        settings = [["🛬 Табло прилётов"], ["🕒 Период уведомлений", "⏳ Мой порог задержки"], ["🔔 Включить оповещения"]]
        public = [["✈️ Табло вылетов", "❓ Справка"]] + settings
        admin_first = ["✈️ Табло вылетов", "📊 Статус бота"]
        admin_row = ["👥 Активные", "🔕 Неактивные"]
        self.assertEqual(self.handler.reply_keyboard(message("/help"))["keyboard"],
                         [admin_first, admin_row, ["🔔 Порог задержки", "❓ Справка"]] + settings)
        self.assertEqual(self.handler.reply_keyboard(message("/help", 999))["keyboard"], public)
        for label in admin_row:
            self.assertEqual(self.reply(label, 999), self.reply("?", 999))
        for label, cmd in zip(admin_first + admin_row + ["❓ Справка"],
                              ["/flights", "/status", "/users", "/inactive_users", "/help"]):
            self.assertEqual(self.reply(label), self.reply(cmd))
        group = message("/start")
        group["message"]["chat"].update(id=-5, type="group")
        self.assertIsNone(self.handler.reply_keyboard(group))

    def test_subscription_button_tracks_each_chat(self):
        for chat in (999, self.config.admin_user_id):
            for label, expected in (("🔔 Включить оповещения", "🔕 Отключить оповещения"),
                                    ("🔕 Отключить оповещения", "🔔 Включить оповещения"),
                                    ("🔔 Включить оповещения", "🔕 Отключить оповещения")):
                self.reply(label, chat)
                self.assertEqual(self.handler.reply_keyboard(message(label, chat))["keyboard"][-1],
                                 [expected])

    def test_personal_delivery(self):
        for chat in (111, 222):
            self.reply("/start", chat)
        self.reply("⏳ 30 мин", 111)
        self.reply("🕒 1 час", 111)
        self.assertEqual(self.db.alert_targets(15, True), ["222"])
        self.assertEqual(set(self.db.alert_targets(30, True)), {"111", "222"})
        with patch("strigino.db.now_utc", return_value=datetime(2026, 12, 1, 8, tzinfo=timezone.utc)):
            self.db.enqueue("first")
            for row in self.db.pending_messages():
                self.db.mark_sent(row["id"])
            self.db.enqueue("next")
        with patch("strigino.db.now_utc", return_value=datetime(2026, 12, 1, 8, 5, tzinfo=timezone.utc)):
            self.assertEqual([r["chat_id"] for r in self.db.pending_messages()], ["222"])
        with patch("strigino.db.now_utc", return_value=datetime(2026, 12, 1, 9, tzinfo=timezone.utc)):
            self.assertEqual(len(self.db.pending_messages()), 2)
            self.reply("🔕 Отключить оповещения", 111)
            self.assertEqual([r["chat_id"] for r in self.db.pending_messages()], ["222"])

    def test_subscription_dates(self):
        def at(hour):
            return patch("strigino.db.now_utc", return_value=datetime(2026, 11, 30, hour, tzinfo=timezone.utc))
        with at(8):
            self.reply("/start", 123)
        with at(10):
            self.reply("/stop", 123)
        with at(11):
            self.reply("/stop", 123)
        inactive = self.reply("/inactive_users")
        self.assertIn("Первая подписка: 30.11.2026 11:00", inactive)
        self.assertIn("Отключение: 30.11.2026 13:00", inactive)
        with at(12):
            self.reply("/start", 123)
        self.assertIn("Первая подписка: 30.11.2026 11:00", self.reply("/users"))
        with at(13):
            self.db.deactivate_chat(123)
        self.assertIn("Отключение: 30.11.2026 16:00", self.reply("/inactive_users"))

    def test_existing_private_chats_appear_after_upgrade(self):
        self.db.add_chat(123, "Ранее подписан")
        self.db.deactivate_chat(123)
        self.db.add_chat(-456, "Группа")
        with Database(self.path) as upgraded:
            self.assertEqual([row["user_id"] for row in upgraded.user_page(False, 0, 15)], [123])
            self.assertEqual(upgraded.active_chats(), ["-456"])


if __name__ == "__main__":
    unittest.main()
