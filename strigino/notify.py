"""Формирование текстов оповещений.

Сообщения размечены HTML-разметкой Telegram (parse_mode=HTML), поэтому всё,
что приходит с сайта — номера рейсов, названия городов — обязательно
экранируется: иначе случайный `<` или `&` сломает разбор и Telegram
отклонит сообщение целиком.

Дата у времени печатается только тогда, когда отличается от даты вылета по
расписанию. В сообщении о задержке все времена почти всегда относятся к
одному дню, и повторять «9 сентября» четыре раза — только мешать чтению.
А вот вылет, уехавший за полночь, дату получит.
"""

from html import escape
from datetime import timedelta
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import sqlite3

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python 3.7–3.8
    ZoneInfo = None

from .airport import AIRPORT
from .board import ORIGIN_IATA, ORIGIN_NAME
from .timeutil import (fmt_ru, fmt_ru_date, fmt_ru_time, human_minutes,
                       parse_iso, to_local)


# Разница с Москвой для аэропортов без сезонного перевода часов.
MSK_DIFFERENCE = dict.fromkeys("GOJ AER AYT DME IST KZN LED MRV OGZ SVO VKO ZIA".split(), 0)
MSK_DIFFERENCE.update(EGO=0, KGD=-1, GSV=1, KUF=1, EVN=1, DXB=1,
                      REN=2, SVX=2, SGC=2, CEK=2, UFA=2, TAS=2, OVB=4, RGK=4)


@lru_cache(maxsize=1024)
def _airport_zone(code):
    uri = Path(__file__).with_name("airports.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        zones = db.execute(
            "SELECT DISTINCT timezone FROM airports WHERE iata = ? AND iata <> ''",
            (code,),
        ).fetchall()
    if len(zones) == 1 and zones[0][0] and ZoneInfo:
        try:
            return ZoneInfo(zones[0][0])
        except KeyError:
            pass
    return None


def _origin_clock(clock, airport, arrival):
    if clock == "—":
        return clock
    difference = MSK_DIFFERENCE.get(airport)
    zone = _airport_zone(airport)
    if zone:
        local = arrival.astimezone(zone)
        hour, minute = map(int, clock.split(":"))
        departure = local.replace(hour=hour, minute=minute)
        if departure > local:
            departure -= timedelta(days=1)
        difference = departure.utcoffset().total_seconds() / 3600 - 3
    if difference is None:
        return f"{clock} мест."
    difference -= AIRPORT.utc_hours - 3
    if not difference:
        return clock
    hour, minute = map(int, clock.split(":"))
    board_clock = arrival.replace(hour=hour, minute=minute) - timedelta(hours=difference)
    return f"{board_clock:%H:%M} ({clock} мест.)"


def _same_day(first, second):
    return first and second and to_local(first).date() == to_local(second).date()


def _time(moment, reference=None):
    """Время без даты, если тот же день, что и reference; иначе с датой."""
    if reference is not None and not _same_day(moment, reference):
        return fmt_ru(moment)
    return fmt_ru_time(moment)


def _parts(flight):
    """Составляющие рейса: номер, откуда, куда, коды аэропортов.

    Собирается из отдельных полей, а не разбором готовой строки маршрута:
    в названиях городов встречается дефис («Санкт-Петербург»), и делить
    маршрут по нему было бы миной замедленного действия.
    """
    destination = escape(flight["dest_name"] or "")
    iata = escape(flight["dest_iata"] or "")

    if flight["kind"] == "arr":
        origin, target = destination, ORIGIN_NAME
        codes = "%s-%s" % (iata, ORIGIN_IATA)
    else:
        origin, target = ORIGIN_NAME, destination
        codes = "%s-%s" % (ORIGIN_IATA, iata)

    return {
        "number": escape(flight["flight_no"] or ""),
        "origin": origin,
        "target": target,
        "codes": codes.strip("-"),
    }


def _flight_block(flight, icon, action, include_flight_number=True, suffix=""):
    """Шапка из двух строк: что случилось с рейсом и куда он летит.

    Раздельно, потому что одной строкой «Задержан рейс SU-800 Нижний
    Новгород → Анталья» получается длинно и на телефоне переносится
    в произвольном месте.

    Номер рейса нужен: в один день бывает несколько рейсов по одному
    направлению — в Анталью летают и U6-1579, и SU-800, и ZF-443.
    """
    parts = _parts(flight)
    title = action
    if include_flight_number and parts["number"]:
        title = "%s %s" % (action, parts["number"])

    lines = ["%s <b>%s</b>%s" % (icon, title, suffix)]
    route = "%s → %s" % (parts["origin"], parts["target"])
    if parts["codes"]:
        route += " · <code>%s</code>" % parts["codes"]
    lines.append(route)
    return lines


def origin_delay_message(flight, planned, revised, delay, status, include_flight_number):
    lines = _flight_block(flight, "⚠️", "Задержка вылета рейса", include_flight_number)
    label = "Вылетел" if status == "вылетел" else "Ожидаемый вылет"
    lines.extend(["", f"По расписанию: {planned}", f"{label}: <b>{revised}</b>",
                  f"Задержка: <b>{human_minutes(delay)}</b>", "Время аэропорта отправления."])
    return "\n".join(lines)


def delay_message(flight, delays, include_flight_number=True, show_total=True):
    """Оповещение о задержке. Повторная задержка добавляет историю."""
    current = delays[-1]
    previous = delays[:-1]

    scheduled = parse_iso(flight["scheduled_utc"])
    new_time = parse_iso(current["new_expected_utc"])
    detected = parse_iso(current["detected_utc"])

    suffix = " · задержка №%d" % len(delays) if previous else ""
    action = "Задерживается прилёт рейса" if flight["kind"] == "arr" else "Задержан рейс"
    lines = _flight_block(flight, "⚠️", action,
                          include_flight_number, suffix)

    lines.append("")
    lines.append("По расписанию: <b>%s</b>" % fmt_ru(scheduled))
    lines.append("Новое время: <b>%s</b>" % _time(new_time, scheduled))
    if show_total:
        lines.append("Задержка: <b>%s</b>" % human_minutes(current["delay_minutes"]))

    if previous:
        lines.append("")
        lines.append("Объявляли ранее:")
        for delay in previous:
            lines.append("• %s — обнаружено %s" % (
                _time(parse_iso(delay["new_expected_utc"]), scheduled),
                _time(parse_iso(delay["detected_utc"]), scheduled)))

    lines.append("")
    lines.append("<i>Обнаружено %s</i>" % _time(detected, scheduled))
    return "\n".join(lines)


def departure_message(flight, delays, include_flight_number=True, show_total=True):
    """Оповещение о вылете задержанного рейса — с историей времени."""
    scheduled = parse_iso(flight["scheduled_utc"])
    actual = parse_iso(flight["expected_utc"])

    arrival = flight["kind"] == "arr"
    lines = _flight_block(flight, "🛬" if arrival else "🛫", "Прибыл рейс" if arrival else "Вылетел рейс", include_flight_number)

    lines.append("")
    event = "Фактический прилёт" if arrival else "Фактический вылет"
    lines.append(f"{event}: <b>{fmt_ru(actual)}</b>")
    if show_total:
        total = int((actual - scheduled).total_seconds() // 60)
        lines.append("Итоговая задержка: <b>%s</b>" % human_minutes(total))

    lines.append("")
    lines.append("История:")
    lines.append("• по расписанию — %s" % _time(scheduled, scheduled))
    for delay in delays:
        lines.append("• %s — обнаружено %s" % (
            _time(parse_iso(delay["new_expected_utc"]), scheduled),
            _time(parse_iso(delay["detected_utc"]), scheduled)))
    return "\n".join(lines)


def cancelled_message(flight, include_flight_number=True):
    """Рейс сняли с табло как отменённый."""
    lines = _flight_block(flight, "\U0001f6ab", "Отменён рейс", include_flight_number)
    lines.append("")
    lines.append("Вылет по расписанию: <b>%s</b>"
                 % fmt_ru(parse_iso(flight["scheduled_utc"])))
    return "\n".join(lines)


def flights_message(rows, include_flight_number=True, arrivals=False):
    """Ответ на /flights — ближайшие вылеты, сгруппированные по дням.

    Дата выносится в заголовок группы, а не повторяется в каждой строке:
    в списке из двух десятков рейсов это половина текста.
    """
    heading = "📋 <b>Ближайшие прилёты</b>" if arrivals else "📋 <b>Ближайшие вылеты</b>"
    if not rows:
        return heading + "\n\nНа табло нет предстоящих рейсов."

    lines = [heading]
    current_day = None

    for row in rows:
        scheduled = parse_iso(row["scheduled_utc"])
        expected = parse_iso(row["expected_utc"])
        day = to_local(scheduled).date()

        if day != current_day:
            current_day = day
            lines.append("")
            lines.append("<b>%s</b>" % fmt_ru_date(scheduled))

        parts = _parts(row)
        minutes = int((expected - scheduled).total_seconds() // 60)
        if arrivals:
            origin = row["origin_time"] or ""
            current = origin.split()[0] if origin else "—"
            planned = row["origin_planned"] or (current if "(по расписанию)" in origin else "—")
            title = parts["origin"]
            if include_flight_number and parts["number"]:
                title = f'{parts["number"]} ← {title}'
            airport = row["dest_iata"]
            line = f"{_origin_clock(planned, airport, scheduled)}→{fmt_ru_time(scheduled)} · {title}"
            if expected != scheduled or current != planned:
                line += f"  ⚠️ <b>{_origin_clock(current, airport, expected)}→{_time(expected, scheduled)}</b>"
                if minutes > 0:
                    line += f" (+{human_minutes(minutes)})"
            lines.append(line)
            continue

        title = "%s → %s" % (parts["number"], parts["target"]) if include_flight_number and parts["number"] else parts["target"]
        if minutes > 0:
            mark = "  ⚠️ <b>%s</b> (+%s)" % (
                _time(expected, scheduled), human_minutes(minutes))
        else:
            mark = ""
        lines.append("%s · %s%s" % (fmt_ru_time(scheduled), title, mark))

    return "\n".join(lines)


def status_message(interval_minutes, threshold, stats, last_poll, last_error=None):
    """Ответ на /status."""
    lines = [
        f"\U0001f4ca <b>Мониторинг табло {AIRPORT.name}</b>",
        "",
        "Период опроса: <b>%d мин</b>" % interval_minutes,
        "Порог задержки: <b>%d мин</b>" % threshold,
        "Последний опрос: <b>%s</b>" % (fmt_ru(last_poll) if last_poll else "ещё не было"),
        "",
        "Рейсов в базе: %d" % stats["flights"],
        "Задержек записано: %d" % stats["delays"],
        "Сообщений отправлено: %d, в очереди: %d" % (stats["sent"], stats["pending"]),
        "Активных чатов: %d" % stats["chats"],
    ]
    if last_error:
        lines.append("")
        lines.append("⚠️ Последняя ошибка: <i>%s</i>" % escape(str(last_error)))
    return "\n".join(lines)


HELP_TEXT = (
    f"✈️ <b>Задержки вылетов · {AIRPORT.name}</b>\n"
    "\n"
    "Слежу за онлайн-табло аэропорта и сообщаю, когда рейс задерживают "
    "или когда задержанный рейс наконец вылетает.\n"
    "\n"
    "<b>Команды</b>\n"
    "/arrivals — ближайшие прилёты и задержки\n"
    "/flights — ближайшие вылеты и задержки\n"
    "/myid — мой Telegram ID\n"
    "/help — эта справка\n"
    "/stop — отписаться от оповещений"
)

ADMIN_HELP = (
    "\n\n<b>Управление</b>\n"
    "/admin — переключить режим администратора и пользователя\n"
    "/status — состояние бота и статистика\n"
    "/intervals — период опроса и порог задержки\n"
    "/users — пользователи с включёнными оповещениями\n"
    "/inactive_users — пользователи без оповещений\n"
    "/threshold N — оповещать о задержках от N минут\n"
    "Пришлите <b>число от 2 до 30</b>, чтобы изменить период опроса в минутах."
)

SUBSCRIBED_TEXT = (
    "✅ <b>Подписка оформлена.</b> Оповещения о задержках будут приходить сюда.\n"
)
