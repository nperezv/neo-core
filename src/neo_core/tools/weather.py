"""Async Open-Meteo weather client with practical morning-briefing advice."""

from typing import Any

import httpx

from neo_core.config import Settings

WMO_CODES: dict[int, str] = {
    0: "clear sky",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "depositing rime fog",
    51: "light drizzle",
    53: "moderate drizzle",
    55: "dense drizzle",
    61: "slight rain",
    63: "moderate rain",
    65: "heavy rain",
    71: "slight snow",
    73: "moderate snow",
    75: "heavy snow",
    80: "slight rain showers",
    81: "moderate rain showers",
    82: "violent rain showers",
    95: "thunderstorm",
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
        advice.append(f"Bring an umbrella (precipitation probability {today_rain}%).")
    if isinstance(t_min, int | float) and t_min <= 8:
        advice.append(f"Cold low of {t_min} °C: wear a warm coat.")
    elif isinstance(t_max, int | float) and t_max >= 28:
        advice.append(f"Warm high of {t_max} °C: wear light clothing and stay hydrated.")
    if isinstance(wind, int | float) and wind >= 35:
        advice.append(f"Notable wind gusts ({wind} km/h).")

    return {
        "city": settings.weather_city,
        "current": {
            "temperature_c": temp,
            "apparent_c": feels,
            "humidity_pct": current.get("relative_humidity_2m"),
            "wind_kmh": wind,
            "condition": WMO_CODES.get(code, f"weather code {code}"),
        },
        "today": {
            "temp_min_c": t_min,
            "temp_max_c": t_max,
            "rain_probability_pct": today_rain,
            "sunrise": (daily.get("sunrise") or [None])[0],
            "sunset": (daily.get("sunset") or [None])[0],
        },
        "forecast_days": daily,
        "advice": advice or ["Stable weather; no special precautions expected."],
    }
