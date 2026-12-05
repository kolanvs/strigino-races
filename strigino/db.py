"""Хранилище: SQLite.

Три содержательные таблицы:

* ``flights``  — последнее известное состояние каждого рейса;
* ``delays``   — история объявленных времён вылета (по строке на задержку);
* ``messages`` — очередь исходящих сообщений.

Очередь нужна, чтобы оповещение не пропало, если Telegram недоступен или
процесс перезапустили: факт задержки и факт её отправки фиксируются
отдельно. Раз в сутки записи старше 14 дней удаляются.
"""

import sqlite3
import threading
from datetime import timedelta

from .timeutil import iso, now_utc

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS flights (
    leg_key            TEXT PRIMARY KEY,
    kind               TEXT NOT NULL,
    site_uid           TEXT NOT NULL,
    flight_no          TEXT,
    airline            TEXT,
    dest_name          TEXT,
    dest_iata          TEXT,
    route              TEXT,
    scheduled_utc      TEXT NOT NULL,
    expected_utc       TEXT NOT NULL,
    status             TEXT,
    note               TEXT,
    href               TEXT,
    departed           INTEGER NOT NULL DEFAULT 0,
    cancelled          INTEGER NOT NULL DEFAULT 0,
    departed_notified  INTEGER NOT NULL DEFAULT 0,
    first_seen_utc     TEXT NOT NULL,
    last_seen_utc      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_flights_scheduled ON flights(scheduled_utc);

CREATE TABLE IF NOT EXISTS outbound_tracking (
    leg_key TEXT PRIMARY KEY REFERENCES flights(leg_key) ON DELETE CASCADE,
    checked TEXT NOT NULL, state TEXT, landed TEXT
);

CREATE TABLE IF NOT EXISTS delays (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    leg_key               TEXT NOT NULL REFERENCES flights(leg_key) ON DELETE CASCADE,
    previous_expected_utc TEXT,
    new_expected_utc      TEXT NOT NULL,
    detected_utc          TEXT NOT NULL,
    delay_minutes         INTEGER NOT NULL,
    step_minutes          INTEGER NOT NULL,
    UNIQUE(leg_key, new_expected_utc)
);

CREATE INDEX IF NOT EXISTS idx_delays_leg ON delays(leg_key, id);

CREATE TABLE IF NOT EXISTS messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id      TEXT NOT NULL,
    text         TEXT NOT NULL,
    created_utc  TEXT NOT NULL,
    sent_utc     TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_pending ON messages(sent_utc, id);
CREATE INDEX IF NOT EXISTS idx_messages_chat_sent ON messages(chat_id, sent_utc);

CREATE TABLE IF NOT EXISTS preferences (
    chat_id TEXT PRIMARY KEY,
    delay_threshold INTEGER,
    delivery_period INTEGER
);

CREATE TABLE IF NOT EXISTS chats (
    chat_id    TEXT PRIMARY KEY,
    title      TEXT,
    added_utc  TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1,
    deactivated_utc TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    name TEXT,
    username TEXT
);
INSERT OR IGNORE INTO users(user_id, name)
SELECT CAST(chat_id AS INTEGER), title FROM chats
WHERE CAST(chat_id AS INTEGER) > 0 AND CAST(CAST(chat_id AS INTEGER) AS TEXT) = chat_id;
"""


class Database:
    """Тонкая обёртка над sqlite3. Все времена хранятся в UTC ISO-8601."""

    def __init__(self, path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, timeout=30,
                                    check_same_thread=False,
                                    isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            columns = self.conn.execute("PRAGMA table_info(chats)")
            if "deactivated_utc" not in {row["name"] for row in columns}:
                self.conn.execute("ALTER TABLE chats ADD COLUMN deactivated_utc TEXT")
        # Опрос табло и long polling бота пишут из разных потоков; блокировка
        # делает атомарными не только отдельные запросы, но и связки
        # "записать задержку -> прочитать её историю".
        self.lock = threading.RLock()

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    # -- настройки ------------------------------------------------------

    def get_setting(self, key, default=None):
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key, value):
        with self.lock:
            self.conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)))

    def get_int_setting(self, key, default):
        try:
            return int(self.get_setting(key, default))
        except (TypeError, ValueError):
            return default

    # -- чаты -----------------------------------------------------------

    def add_chat(self, chat_id, title=""):
        """Зарегистрировать чат-получатель. Возвращает True, если он новый."""
        with self.lock:
            cursor = self.conn.execute(
                "INSERT INTO chats(chat_id, title, added_utc, active) VALUES(?, ?, ?, 1) "
                "ON CONFLICT(chat_id) DO UPDATE SET active = 1, title = excluded.title",
                (str(chat_id), title, iso(now_utc())))
            return cursor.rowcount == 1

    def deactivate_chat(self, chat_id):
        with self.lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                "UPDATE chats SET active = 0, deactivated_utc = ? WHERE chat_id = ? AND active = 1",
                (iso(now_utc()), str(chat_id)))
            self.conn.execute("DELETE FROM messages WHERE chat_id = ? AND sent_utc IS NULL",
                              (str(chat_id),))

    def preference(self, chat_id, field, default, value=None):
        if field not in ("delivery_period", "delay_threshold"):
            raise ValueError(field)
        with self.lock:
            if value is not None:
                self.conn.execute(
                    f"INSERT INTO preferences(chat_id, {field}) VALUES (?,?) "
                    f"ON CONFLICT(chat_id) DO UPDATE SET {field}=excluded.{field}",
                    (str(chat_id), value))
            row = self.conn.execute(f"SELECT {field} FROM preferences WHERE chat_id=?",
                                    (str(chat_id),)).fetchone()
            return row[0] if row and row[0] is not None else default

    def alert_targets(self, minutes, default_matches):
        return [row[0] for row in self.conn.execute(
            "SELECT c.chat_id FROM chats c LEFT JOIN preferences p USING(chat_id) "
            "WHERE c.active=1 AND COALESCE(p.delay_threshold <= ?, ?)",
            (minutes, default_matches))]

    def is_chat_active(self, chat_id):
        with self.lock:
            return self.conn.execute(
                "SELECT 1 FROM chats WHERE chat_id = ? AND active = 1",
                (str(chat_id),)).fetchone() is not None

    def active_chats(self):
        return [row["chat_id"] for row in
                self.conn.execute("SELECT chat_id FROM chats WHERE active = 1")]

    def remember_user(self, user):
        name = " ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
        with self.lock:
            self.conn.execute(
                "INSERT INTO users(user_id, name, username) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, username=excluded.username",
                (user["id"], name, user.get("username")))

    def user_page(self, active, offset, limit):
        with self.lock:
            return self.conn.execute(
                "SELECT u.user_id, u.name, u.username, c.added_utc, c.deactivated_utc FROM users u "
                "LEFT JOIN chats c ON c.chat_id = CAST(u.user_id AS TEXT) "
                "WHERE COALESCE(c.active, 0) = ? ORDER BY u.user_id LIMIT ? OFFSET ?",
                (int(active), limit, offset)).fetchall()

    # -- рейсы ----------------------------------------------------------

    def get_flight(self, leg_key):
        return self.conn.execute(
            "SELECT * FROM flights WHERE leg_key = ?", (leg_key,)).fetchone()

    def upsert_flight(self, row, departed=None, cancelled=None, observed_at=None):
        """Обновить last_seen_utc только при изменении данных табло."""
        with self.lock:
            now = iso(observed_at or now_utc())
            departed = int(row.is_departed if departed is None else departed)
            cancelled = int(row.is_cancelled if cancelled is None else cancelled)
            self.conn.execute(
                "INSERT INTO flights(leg_key, kind, site_uid, flight_no, airline,"
                " dest_name, dest_iata, route, scheduled_utc, expected_utc, status,"
                " note, href, departed, cancelled, departed_notified,"
                " first_seen_utc, last_seen_utc)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)"
                " ON CONFLICT(leg_key) DO UPDATE SET"
                "   flight_no = excluded.flight_no,"
                "   airline = excluded.airline,"
                "   dest_name = excluded.dest_name,"
                "   route = excluded.route,"
                "   scheduled_utc = excluded.scheduled_utc,"
                "   expected_utc = excluded.expected_utc,"
                "   status = excluded.status,"
                "   note = excluded.note,"
                "   href = excluded.href,"
                "   departed = excluded.departed,"
                "   cancelled = excluded.cancelled,"
                "   last_seen_utc = excluded.last_seen_utc"
                " WHERE (flight_no, airline, dest_name, route, scheduled_utc, expected_utc,"
                "        status, note, href, departed, cancelled) IS NOT"
                "       (excluded.flight_no, excluded.airline, excluded.dest_name, excluded.route,"
                "        excluded.scheduled_utc, excluded.expected_utc, excluded.status,"
                "        excluded.note, excluded.href, excluded.departed, excluded.cancelled)",
                (row.leg_key, row.kind, row.site_uid, row.flight_no, row.airline,
                 row.dest_name, row.dest_iata, row.route, iso(row.scheduled),
                 iso(row.expected), row.status, row.note, row.href,
                 departed, cancelled, now, now))

    def mark_departure_notified(self, leg_key):
        with self.lock:
            self.conn.execute(
                "UPDATE flights SET departed_notified = 1 WHERE leg_key = ?", (leg_key,))

    def outbound_to_check(self, now):
        return self.conn.execute(
            "SELECT f.* FROM flights f LEFT JOIN outbound_tracking t USING(leg_key) "
            "WHERE kind='dep' AND departed=1 AND cancelled=0 AND expected_utc BETWEEN ? AND ? "
            "AND landed IS NULL AND (checked IS NULL OR checked <= ?) "
            "ORDER BY checked ASC, expected_utc DESC LIMIT 20",
            (iso(now - timedelta(days=1)), iso(now), iso(now - timedelta(minutes=5)))).fetchall()

    def record_tracking(self, key, now, state, landed):
        with self.lock:
            self.conn.execute("INSERT OR REPLACE INTO outbound_tracking VALUES(?,?,?,?)",
                              (key, iso(now), state, iso(landed) if landed else None))

    def tracked_outbound(self):
        now = now_utc()
        return self.conn.execute(
            "SELECT f.*, t.state, t.landed FROM flights f JOIN outbound_tracking t USING(leg_key) "
            "WHERE departed=1 AND cancelled=0 AND ((landed BETWEEN ? AND ?) "
            "OR (state='Летит' AND checked >= ? AND (dest_iata IS NOT 'SVX' OR expected_utc > ?))) "
            "ORDER BY expected_utc DESC",
            (iso(now - timedelta(hours=2)), iso(now), iso(now - timedelta(hours=1)),
             iso(now - timedelta(hours=3)))).fetchall()

    def active_flights(self):
        """Рейсы, которые ещё не улетели и не отменены."""
        return self.conn.execute(
            "SELECT * FROM flights WHERE departed = 0 AND cancelled = 0"
            " ORDER BY expected_utc").fetchall()

    def delete_stale_flights(self, cutoff):
        with self.lock:
            return self.conn.execute(
                "DELETE FROM flights WHERE departed = 0 AND cancelled = 0"
                " AND expected_utc <= ? AND last_seen_utc <= ?",
                (iso(cutoff), iso(cutoff))).rowcount

    # -- задержки -------------------------------------------------------

    def add_delay(self, leg_key, previous_expected, new_expected, detected,
                  delay_minutes, step_minutes):
        """Записать объявленное время вылета.

        UNIQUE(leg_key, new_expected_utc) защищает от повторной записи,
        если тот же опрос обработается дважды после перезапуска.
        """
        with self.lock:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO delays(leg_key, previous_expected_utc,"
                " new_expected_utc, detected_utc, delay_minutes, step_minutes)"
                " VALUES(?,?,?,?,?,?)",
                (leg_key,
                 iso(previous_expected) if previous_expected else None,
                 iso(new_expected), iso(detected), int(delay_minutes), int(step_minutes)))
            return cursor.rowcount == 1

    def delays_for(self, leg_key):
        return self.conn.execute(
            "SELECT * FROM delays WHERE leg_key = ? ORDER BY id", (leg_key,)).fetchall()

    # -- очередь сообщений ----------------------------------------------

    def enqueue(self, text, chat_ids=None):
        """Поставить сообщение в очередь всем активным чатам."""
        with self.lock:
            targets = chat_ids if chat_ids is not None else self.active_chats()
            now = iso(now_utc())
            for chat_id in targets:
                self.conn.execute(
                    "INSERT INTO messages(chat_id, text, created_utc) VALUES(?,?,?)",
                    (str(chat_id), text, now))
            return len(targets)

    def pending_messages(self, limit=20, max_attempts=10):
        return self.conn.execute(
            "SELECT m.* FROM messages m JOIN chats c USING(chat_id) "
            "LEFT JOIN preferences p USING(chat_id) WHERE c.active=1 "
            "AND m.sent_utc IS NULL AND m.attempts < ? "
            "AND NOT EXISTS (SELECT 1 FROM messages s WHERE s.chat_id=m.chat_id "
            "AND s.sent_utc > strftime('%Y-%m-%dT%H:%M:%S+00:00', ?, "
            "printf('-%d minutes', COALESCE(p.delivery_period,5)))) "
            "ORDER BY m.id LIMIT ?", (max_attempts, iso(now_utc()), limit)).fetchall()

    def mark_sent(self, message_id):
        with self.lock:
            self.conn.execute("UPDATE messages SET sent_utc = ?, last_error = NULL"
                              " WHERE id = ?", (iso(now_utc()), message_id))

    def give_up(self, message_id, error):
        """Отказаться от сообщения, которое Telegram не примет и при повторе.

        Такое сообщение нельзя оставлять в очереди: оно будет бесконечно
        всплывать первым и задерживать всё, что за ним.
        """
        with self.lock:
            self.conn.execute(
                "UPDATE messages SET attempts = 9999, last_error = ?"
                " WHERE id = ?", (str(error)[:500], message_id))

    def mark_failed(self, message_id, error):
        with self.lock:
            self.conn.execute(
                "UPDATE messages SET attempts = attempts + 1, last_error = ?"
                " WHERE id = ?", (str(error)[:500], message_id))

        # -- обслуживание ---------------------------------------------------

    def cleanup(self, keep_days=14):
        """Удалить рейсы и отправленные сообщения старше keep_days.

        Задержки уходят каскадом вместе с рейсом.
        """
        cutoff = iso(now_utc() - timedelta(days=keep_days))
        with self.lock:
            flights = self.conn.execute(
                "DELETE FROM flights WHERE scheduled_utc < ?", (cutoff,)).rowcount
            messages = self.conn.execute(
                "DELETE FROM messages WHERE sent_utc IS NOT NULL AND sent_utc < ?",
                (cutoff,)).rowcount
            stale = self.conn.execute(
                "DELETE FROM messages WHERE sent_utc IS NULL AND created_utc < ?",
                (cutoff,)).rowcount
            # VACUUM только когда есть что уплотнять: на роутере это лишняя
            # перезапись флеш-памяти.
            if flights or messages or stale:
                self.conn.execute("VACUUM")
        return {"flights": flights, "messages": messages + stale}

    def stats(self):
        one = lambda sql: self.conn.execute(sql).fetchone()[0]
        return {
            "flights": one("SELECT COUNT(*) FROM flights"),
            "delays": one("SELECT COUNT(*) FROM delays"),
            "pending": one("SELECT COUNT(*) FROM messages WHERE sent_utc IS NULL"),
            "sent": one("SELECT COUNT(*) FROM messages WHERE sent_utc IS NOT NULL"),
            "chats": one("SELECT COUNT(*) FROM chats WHERE active = 1"),
        }
