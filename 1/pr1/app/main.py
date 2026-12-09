"""Веб-рівень застосунку: сторінка з формою і JSON-ендпоінт.

Цей файл не має знати про `requests`, адреси сервісів і коди їхніх
відповідей — усе це лишається в `app/weather.py`. Тут вирішується інше:
що застосунок віддає клієнтові та з яким HTTP-статусом.

Запуск із папки pr1:

    uvicorn app.main:app --reload

Далі відкрийте http://127.0.0.1:8000
"""

import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from . import weather

logger = logging.getLogger(__name__)

app = FastAPI(title="Погода — ПР1")

INDEX_PAGE = Path(__file__).parent / "templates" / "index.html"

# Відповідність «тип помилки інтеграції → HTTP-статус для клієнта».
#   400 — користувач надіслав некоректний ввід
#   404 — міста не існує
#   502 — зовнішній сервіс відповів, але не так, як треба (або ми його неправильно спитали)
#   503 — зовнішній сервіс недоступний
#   504 — зовнішній сервіс не відповів вчасно
STATUS_BY_ERROR: list[tuple[type[weather.WeatherError], int, str]] = [
    (weather.InvalidCityError, 400, "invalid_city"),
    (weather.CityNotFoundError, 404, "city_not_found"),
    (weather.UpstreamTimeoutError, 504, "upstream_timeout"),
    (weather.ServiceUnavailableError, 503, "service_unavailable"),
    (weather.UpstreamRequestError, 502, "upstream_request_error"),
    (weather.BadResponseError, 502, "bad_upstream_response"),
]


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    """Віддати сторінку з формою вводу міста."""
    return INDEX_PAGE.read_text(encoding="utf-8")


@app.get("/api/weather")
def api_weather(city: str = ""):
    """Повернути поточну погоду в місті у форматі JSON.

    Успіх: 200 і JSON із погодою.
    Помилка: відповідний HTTP-статус і JSON `{"error": <код>, "message": <текст>}`.
    Застосунок не «падає»: усі очікувані збої перетворюються на відповідь,
    а неочікуваний виняток ловиться як остання сітка безпеки.
    """
    try:
        return weather.get_current_weather(city)
    except weather.WeatherError as exc:
        for error_type, status, code in STATUS_BY_ERROR:
            if isinstance(exc, error_type):
                return JSONResponse(status_code=status, content={"error": code, "message": exc.message})
        # WeatherError, якого немає в таблиці, — теж не повинен давати «голу» 500.
        return JSONResponse(status_code=502, content={"error": "weather_error", "message": exc.message})
    except Exception:  # noqa: BLE001 — свідома остання сітка безпеки
        logger.exception("Неочікувана помилка в /api/weather")
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "message": "Внутрішня помилка сервера."},
        )
