"""Модуль інтеграції із зовнішнім API погоди (Open-Meteo).

Це єдине місце застосунку, яке знає про HTTP: адреси сервісів, параметри
запиту, коди відповіді й формат JSON. Веб-рівень (`app/main.py`) отримує
звідси готовий результат або виняток із ієрархії `WeatherError` і нічого
не знає про `requests`.

Ухвалені рішення (коротко, докладно — у розборі для захисту):

* параметри передаються словником через `params=`, URL не склеюється;
* кожен запит має timeout: (connect, read) — зависання сервісу не вішає застосунок;
* 4xx і 5xx розрізняються: 5xx/мережа/таймаут — «спробуйте пізніше»,
  4xx від Open-Meteo — це наш неправильний запит, тобто баг у коді;
* відповідь не береться наосліп: кожне потрібне поле перевіряється;
* текст `reason` із відповіді сервера пишеться в лог, але користувачу не віддається;
* помилки типізовані — від типу залежить HTTP-статус на веб-рівні.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import requests

logger = logging.getLogger(__name__)

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# (connect, read) у секундах. Окремо: підключитися має бути швидко,
# а на читання відповіді залишаємо трохи більше.
TIMEOUT = (3.05, 8)


# --------------------------------------------------------------------------
# Помилки
# --------------------------------------------------------------------------
class WeatherError(Exception):
    """Базова помилка отримання погоди; `message` безпечне для показу користувачу."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidCityError(WeatherError):
    """Некоректний ввід: порожня назва міста."""


class CityNotFoundError(WeatherError):
    """Геокодер не знайшов місто з такою назвою."""


class ServiceUnavailableError(WeatherError):
    """Сервіс недоступний: мережа, 5xx. Тимчасова проблема — можна повторити пізніше."""


class UpstreamTimeoutError(WeatherError):
    """Сервіс не відповів за відведений час (timeout)."""


class UpstreamRequestError(WeatherError):
    """Open-Meteo відхилив наш запит (4xx). Це помилка в нашому коді, а не користувача."""


class BadResponseError(WeatherError):
    """Відповідь не JSON або в ній немає очікуваних полів/типів."""


# --------------------------------------------------------------------------
# Типи результату
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class City:
    name: str
    country: str | None
    latitude: float
    longitude: float


# --------------------------------------------------------------------------
# Низькорівневий запит
# --------------------------------------------------------------------------
def _get_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    """Виконати GET і повернути тіло як словник або кинути типізовану помилку."""
    try:
        response = requests.get(url, params=params, timeout=TIMEOUT)
    except requests.Timeout as exc:
        logger.warning("Timeout при зверненні до %s: %s", url, exc)
        raise UpstreamTimeoutError("Сервіс погоди не відповів вчасно. Спробуйте пізніше.") from exc
    except requests.RequestException as exc:
        logger.warning("Мережева помилка при зверненні до %s: %s", url, exc)
        raise ServiceUnavailableError("Сервіс погоди недоступний. Спробуйте пізніше.") from exc

    status = response.status_code

    if status >= 500:
        logger.warning("%s повернув %s", url, status)
        raise ServiceUnavailableError("Сервіс погоди тимчасово недоступний. Спробуйте пізніше.")

    if 400 <= status < 500:
        # Open-Meteo в тілі помилки віддає `reason` — корисно для діагностики,
        # але це технічний текст англійською: у лог — так, користувачу — ні.
        reason = _extract_reason(response)
        logger.error("%s відхилив запит (%s): %s; params=%s", url, status, reason, params)
        raise UpstreamRequestError("Не вдалося виконати запит до сервісу погоди.")

    if status != 200:
        # 1xx/3xx — несподівано для цього API.
        logger.error("%s повернув неочікуваний статус %s", url, status)
        raise BadResponseError("Сервіс погоди повернув неочікувану відповідь.")

    try:
        data = response.json()
    except ValueError as exc:
        logger.error("%s: тіло відповіді не є JSON", url)
        raise BadResponseError("Сервіс погоди повернув відповідь у неочікуваному форматі.") from exc

    if not isinstance(data, dict):
        logger.error("%s: JSON не є об'єктом (%s)", url, type(data).__name__)
        raise BadResponseError("Сервіс погоди повернув відповідь у неочікуваному форматі.")

    return data


def _extract_reason(response: requests.Response) -> str:
    try:
        body = response.json()
        if isinstance(body, dict):
            return str(body.get("reason", ""))
    except ValueError:
        pass
    return ""


def _is_number(value: Any) -> bool:
    # bool — підклас int, але як координата/температура він нам не підходить.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --------------------------------------------------------------------------
# Публічні функції
# --------------------------------------------------------------------------
def find_city(name: str) -> City:
    """Знайти місто за назвою. Повертає `City` або кидає `WeatherError`.

    * порожній ввід → `InvalidCityError` (до мережі навіть не звертаємось);
    * немає ключа `results` (так відповідає API, а не порожнім списком) →
      `CityNotFoundError`.
    """
    name = (name or "").strip()
    if not name:
        raise InvalidCityError("Введіть назву міста.")

    data = _get_json(
        GEOCODING_URL,
        {"name": name, "count": 1, "language": "uk", "format": "json"},
    )

    results = data.get("results")
    if not results:  # ключа немає, або None, або []
        raise CityNotFoundError(f"Місто «{name}» не знайдено.")

    if not isinstance(results, list) or not isinstance(results[0], dict):
        raise BadResponseError("Сервіс погоди повернув відповідь у неочікуваному форматі.")

    first = results[0]
    latitude, longitude = first.get("latitude"), first.get("longitude")
    if not (_is_number(latitude) and _is_number(longitude)):
        logger.error("Геокодування: некоректні координати у відповіді: %r", first)
        raise BadResponseError("Сервіс погоди повернув відповідь у неочікуваному форматі.")

    return City(
        name=str(first.get("name") or name),
        country=first.get("country"),
        latitude=float(latitude),
        longitude=float(longitude),
    )


def get_current_weather(city: str) -> dict[str, Any]:
    """Поточна погода в місті: температура й швидкість вітру.

    Повертає плаский словник, готовий до `jsonify`; жодних деталей HTTP
    чи структури відповіді Open-Meteo назовні не просочується.
    """
    found = find_city(city)

    data = _get_json(
        FORECAST_URL,
        {
            "latitude": found.latitude,
            "longitude": found.longitude,
            "current": "temperature_2m,wind_speed_10m",
        },
    )

    current = data.get("current")
    units = data.get("current_units")
    if not isinstance(current, dict) or not isinstance(units, dict):
        logger.error("Прогноз: немає current/current_units: %r", data)
        raise BadResponseError("Сервіс погоди повернув відповідь у неочікуваному форматі.")

    temperature = current.get("temperature_2m")
    wind = current.get("wind_speed_10m")
    if not (_is_number(temperature) and _is_number(wind)):
        logger.error("Прогноз: некоректні значення у current: %r", current)
        raise BadResponseError("Сервіс погоди повернув відповідь у неочікуваному форматі.")

    return {
        "city": found.name,
        "country": found.country,
        "temperature": temperature,
        "temperature_unit": units.get("temperature_2m", "°C"),
        "wind_speed": wind,
        "wind_speed_unit": units.get("wind_speed_10m", "km/h"),
        "observed_at": current.get("time"),
    }
