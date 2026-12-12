"""Async Open-Meteo weather client with practical morning-briefing advice."""

from typing import Any

import httpx

from neo_core.config import Settings

WMO_CODES: dict[int, str] = {
    0: "despejado",
    1: "mayormente despejado",
    2: "parcialmente nuboso",
    3: "cubierto",
    45: "niebla",
    48: "niebla con escarcha",
    51: "llovizna ligera",
    53: "llovizna moderada",
    55: "llovizna intensa",
    61: "lluvia ligera",
    63: "lluvia moderada",
    65: "lluvia intensa",
    71: "nevada ligera",
    73: "nevada moderada",
    75: "nevada intensa",
    80: "chubascos ligeros",
    81: "chubascos moderados",
    82: "chubascos intensos",
    95: "tormenta",
}


async def fetch_weather(
    settings: Settings, *, client: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    """Fetch current weather and 3-day forecast via Open-Meteo with practical tips."""
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": settings.weather_lat,
        "longitude": settings.weather_lon,
        "current": (
            "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m"
        ),
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,"
            "precipitation_probability_max,sunrise,sunset"
        ),
        "timezone": settings.timezone,
        "forecast_days": 3,
    }
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=10.0)
    try:
        resp = await http.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
    finally:
        if owns_client:
            await http.aclose()

    current = data.get("current") or {}
    daily = data.get("daily") or {}
    code = current.get("weather_code")
    temp = current.get("temperature_2m")
    feels = current.get("apparent_temperature")
    wind = current.get("wind_speed_10m")

    rain_probs = daily.get("precipitation_probability_max") or [0]
    today_rain = int(rain_probs[0] or 0)
    t_max = (daily.get("temperature_2m_max") or [None])[0]
    t_min = (daily.get("temperature_2m_min") or [None])[0]

    advice: list[str] = []
    if today_rain >= 40 or code in {51, 53, 55, 61, 63, 65, 80, 81, 82, 95}:
        advice.append(
            f"Le recomiendo llevar paraguas. Hay un {today_rain} % de probabilidad de lluvia."
            if today_rain
            else "Le recomiendo llevar paraguas."
        )
    if isinstance(t_min, int | float) and t_min <= 8:
        advice.append("Le vendrá bien un abrigo.")
    elif isinstance(t_max, int | float) and t_max >= 28:
        advice.append("Le recomiendo ropa ligera y llevar agua.")
    if isinstance(wind, int | float) and wind >= 35:
        advice.append(f"Hay viento de {wind} kilómetros por hora.")

    return {
        "city": settings.weather_city,
        "current": {
            "temperature_c": temp,
            "apparent_c": feels,
            "humidity_pct": current.get("relative_humidity_2m"),
            "wind_kmh": wind,
            "condition": WMO_CODES.get(code, "sin información del cielo"),
        },
        "today": {
            "temp_min_c": t_min,
            "temp_max_c": t_max,
            "rain_probability_pct": today_rain,
            "sunrise": (daily.get("sunrise") or [None])[0],
            "sunset": (daily.get("sunset") or [None])[0],
        },
        "forecast_days": daily,
        "advice": advice,
    }
