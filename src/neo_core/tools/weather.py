"""Async Open-Meteo weather client with practical morning-briefing advice."""

from typing import Any

import httpx

from neo_core.config import Settings

WMO_CODES_ES: dict[int, str] = {
    0: "despejado",
    1: "mayormente despejado",
    2: "parcialmente nublado",
    3: "cubierto",
    45: "niebla",
    48: "niebla con cencellada",
    51: "llovizna ligera",
    53: "llovizna moderada",
    55: "llovizna intensa",
    61: "lluvia débil",
    63: "lluvia moderada",
    65: "lluvia fuerte",
    71: "nieve ligera",
    73: "nieve moderada",
    75: "nieve intensa",
    80: "chubascos débiles",
    81: "chubascos moderados",
    82: "chubascos fuertes",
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
            "temperature_2m,apparent_temperature,relative_humidity_2m,"
            "weather_code,wind_speed_10m"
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
    code = int(current.get("weather_code") or 0)
    temp = current.get("temperature_2m")
    feels = current.get("apparent_temperature")
    wind = current.get("wind_speed_10m")

    rain_probs = daily.get("precipitation_probability_max") or [0]
    today_rain = int(rain_probs[0] or 0)
    t_max = (daily.get("temperature_2m_max") or [None])[0]
    t_min = (daily.get("temperature_2m_min") or [None])[0]

    advice: list[str] = []
    if today_rain >= 40 or code in {51, 53, 55, 61, 63, 65, 80, 81, 82, 95}:
        advice.append(f"Conviene llevar paraguas (probabilidad de lluvia {today_rain} %).")
    if isinstance(t_min, int | float) and t_min <= 8:
        advice.append(f"Mínima fría de {t_min} °C: lleva abrigo.")
    elif isinstance(t_max, int | float) and t_max >= 28:
        advice.append(f"Máxima calurosa de {t_max} °C: ropa ligera e hidratación.")
    if isinstance(wind, int | float) and wind >= 35:
        advice.append(f"Rachas de viento notables ({wind} km/h).")

    return {
        "city": settings.weather_city,
        "current": {
            "temperature_c": temp,
            "apparent_c": feels,
            "humidity_pct": current.get("relative_humidity_2m"),
            "wind_kmh": wind,
            "condition": WMO_CODES_ES.get(code, f"código {code}"),
        },
        "today": {
            "temp_min_c": t_min,
            "temp_max_c": t_max,
            "rain_probability_pct": today_rain,
            "sunrise": (daily.get("sunrise") or [None])[0],
            "sunset": (daily.get("sunset") or [None])[0],
        },
        "forecast_days": daily,
        "advice": advice or ["Tiempo estable; no se esperan incidencias meteorológicas."],
    }
