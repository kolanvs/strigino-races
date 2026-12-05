"""Профиль аэропорта выбирается один раз при запуске службы."""
import os
from dataclasses import dataclass
from datetime import timedelta, timezone


@dataclass(frozen=True)
class Airport:
    iata: str
    name: str
    city: str
    site: str
    utc_hours: int

    @property
    def timezone(self):
        return timezone(timedelta(hours=self.utc_hours))


AIRPORTS = {
    "GOJ": Airport("GOJ", "Стригино", "Нижний Новгород", "https://ar-goj.ru", 3),
    "GSV": Airport("GSV", "Гагарин", "Саратов", "https://ar-gsv.ru", 4),
}

AIRPORT = AIRPORTS[os.environ.get("STRIGINO_AIRPORT", "GOJ")]
