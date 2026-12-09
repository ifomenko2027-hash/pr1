"""Тести без мережі: Open-Meteo підміняється збереженими зразками з samples/.

Запуск з папки pr1:  python -m pytest -q
"""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from fastapi.testclient import TestClient

from app import weather
from app.main import app

SAMPLES = Path(__file__).parent.parent / "samples"
client = TestClient(app)


def sample(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


def fake_response(status: int = 200, body=None, json_error: bool = False) -> Mock:
    r = Mock(spec=requests.Response)
    r.status_code = status
    if json_error:
        r.json.side_effect = ValueError("not json")
    else:
        r.json.return_value = body
    return r


def route(geo: Mock, forecast: Mock | None = None):
    """Підмінити requests.get: за URL віддає геокодування або прогноз."""

    def _get(url, params=None, timeout=None):
        assert timeout is not None, "кожен запит має мати timeout"
        return geo if url == weather.GEOCODING_URL else forecast

    return patch("app.weather.requests.get", side_effect=_get)


# ---------- успіх ----------
def test_success_kyiv():
    with route(fake_response(200, sample("geocoding-kyiv.json")),
               fake_response(200, sample("forecast-kyiv.json"))):
        result = weather.get_current_weather("Київ")
    assert result["city"] == "Київ"
    assert result["temperature"] == 23.6 and result["temperature_unit"] == "°C"
    assert result["wind_speed"] == 5.2 and result["wind_speed_unit"] == "km/h"


def test_params_are_passed_structured():
    with route(fake_response(200, sample("geocoding-kyiv.json")),
               fake_response(200, sample("forecast-kyiv.json"))) as m:
        weather.get_current_weather("Київ")
    geo_call, forecast_call = m.call_args_list
    assert geo_call.kwargs["params"]["name"] == "Київ"
    assert forecast_call.kwargs["params"]["latitude"] == 50.45466
    assert "temperature_2m" in forecast_call.kwargs["params"]["current"]


# ---------- ввід ----------
@pytest.mark.parametrize("bad", ["", "   ", None])
def test_empty_input_does_not_hit_network(bad):
    with patch("app.weather.requests.get") as m:
        with pytest.raises(weather.InvalidCityError):
            weather.find_city(bad)
        m.assert_not_called()


def test_city_not_found_when_results_key_missing():
    with route(fake_response(200, sample("geocoding-not-found.json"))):
        with pytest.raises(weather.CityNotFoundError):
            weather.find_city("asdkjhqwe")


@pytest.mark.parametrize("body", [{"results": []}, {"results": None}])
def test_city_not_found_other_shapes(body):
    with route(fake_response(200, body)):
        with pytest.raises(weather.CityNotFoundError):
            weather.find_city("x")


# ---------- збої мережі ----------
def test_timeout():
    with patch("app.weather.requests.get", side_effect=requests.Timeout()):
        with pytest.raises(weather.UpstreamTimeoutError):
            weather.find_city("Київ")


def test_connection_error():
    with patch("app.weather.requests.get", side_effect=requests.ConnectionError()):
        with pytest.raises(weather.ServiceUnavailableError):
            weather.find_city("Київ")


@pytest.mark.parametrize("status", [500, 502, 503])
def test_5xx(status):
    with route(fake_response(status, {})):
        with pytest.raises(weather.ServiceUnavailableError):
            weather.find_city("Київ")


def test_4xx_from_forecast_is_upstream_request_error():
    with route(fake_response(200, sample("geocoding-kyiv.json")),
               fake_response(400, sample("forecast-error-400.json"))):
        with pytest.raises(weather.UpstreamRequestError) as e:
            weather.get_current_weather("Київ")
    # технічний reason не має потрапити до користувача
    assert "latitude" not in e.value.message


# ---------- несподівана відповідь ----------
def test_not_json():
    with route(fake_response(200, json_error=True)):
        with pytest.raises(weather.BadResponseError):
            weather.find_city("Київ")


def test_json_not_object():
    with route(fake_response(200, [1, 2, 3])):
        with pytest.raises(weather.BadResponseError):
            weather.find_city("Київ")


def test_geocoding_without_coordinates():
    with route(fake_response(200, {"results": [{"name": "X"}]})):
        with pytest.raises(weather.BadResponseError):
            weather.find_city("X")


@pytest.mark.parametrize("forecast", [{}, {"current": {}}, {"current": {"temperature_2m": 1}},
                                      {"current": {"temperature_2m": "hot", "wind_speed_10m": 1},
                                       "current_units": {}}])
def test_forecast_missing_fields(forecast):
    with route(fake_response(200, sample("geocoding-kyiv.json")), fake_response(200, forecast)):
        with pytest.raises(weather.BadResponseError):
            weather.get_current_weather("Київ")


# ---------- веб-рівень: статуси ----------
def test_endpoint_ok():
    with route(fake_response(200, sample("geocoding-kyiv.json")),
               fake_response(200, sample("forecast-kyiv.json"))):
        r = client.get("/api/weather", params={"city": "Київ"})
    assert r.status_code == 200 and r.json()["temperature"] == 23.6


@pytest.mark.parametrize("params,status", [({"city": ""}, 400), ({"city": "  "}, 400), ({}, 400)])
def test_endpoint_empty_input(params, status):
    r = client.get("/api/weather", params=params)
    assert r.status_code == status and "message" in r.json()


def test_endpoint_not_found():
    with route(fake_response(200, sample("geocoding-not-found.json"))):
        r = client.get("/api/weather", params={"city": "qqqq"})
    assert r.status_code == 404


@pytest.mark.parametrize("exc,status", [(requests.Timeout(), 504), (requests.ConnectionError(), 503)])
def test_endpoint_network_errors(exc, status):
    with patch("app.weather.requests.get", side_effect=exc):
        r = client.get("/api/weather", params={"city": "Київ"})
    assert r.status_code == status


def test_endpoint_5xx_and_bad_format():
    with route(fake_response(503, {})):
        assert client.get("/api/weather", params={"city": "Київ"}).status_code == 503
    with route(fake_response(200, json_error=True)):
        assert client.get("/api/weather", params={"city": "Київ"}).status_code == 502


def test_endpoint_safety_net():
    with patch("app.weather.get_current_weather", side_effect=RuntimeError("boom")):
        r = TestClient(app, raise_server_exceptions=False).get("/api/weather", params={"city": "x"})
    assert r.status_code == 500 and r.json()["error"] == "internal_error"


def test_index_page():
    assert client.get("/").status_code == 200
