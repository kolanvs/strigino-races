"""Подтверждённые статусы вылетов из GOJ в публичной карточке FlightStats."""

import json
import re

from .board import BoardError, fetch
from .timeutil import parse_iso, to_msk


def outbound_status(row, now):
    day = to_msk(parse_iso(row["scheduled_utc"])).date()
    for number in row["flight_no"].split(" / "):
        match = re.fullmatch(r"([A-Z0-9]{2})-(\d{1,4}[A-Z]?)", number)
        if not match:
            continue
        url = "https://www.flightstats.com/v2/flight-tracker/%s/%s" % match.groups()
        try:
            page = fetch(url, {"year": day.year, "month": day.month, "date": day.day},
                         timeout=5, retries=1)
            marker = re.search(r"__NEXT_DATA__\s*=\s*", page)
            if not marker:
                continue
            data, _ = json.JSONDecoder().raw_decode(page[marker.end():])
            flight = data["props"]["initialState"]["flightTracker"]["flight"]
            if (flight["departureAirport"]["iata"] != "GOJ"
                    or flight["arrivalAirport"]["iata"] != row["dest_iata"]
                    or flight.get("divertedAirport") or flight["flightNote"].get("canceled")):
                continue
            schedule = flight["schedule"]
            if schedule["scheduledDeparture"][:10] != day.isoformat():
                continue
            if flight["flightNote"].get("landed"):
                if schedule.get("estimatedActualArrivalTitle") == "Actual":
                    landing = parse_iso(schedule["estimatedActualArrivalUTC"].replace("Z", "+00:00"))
                    if parse_iso(row["expected_utc"]) <= landing <= now:
                        return "Сел", landing
            elif flight["status"]["statusCode"] == "A" and flight["flightNote"].get("hasDepartedRunway"):
                return "Летит", None
        except (BoardError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return None, None
