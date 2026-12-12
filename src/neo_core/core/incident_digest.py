"""Compact night events by source and title, preserving counts and highest severity."""

from typing import Any

_PRIORITY = {"critical": 0, "high": 1, "warning": 2, "info": 3}


def summarize_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[tuple[str, str], dict] = {}
    for event in events:
        source = " ".join(event["source"].split())
        title = " ".join(event["title"].split())
        key = source.casefold(), title.casefold()
        level = event["severity"]
        group = groups.setdefault(key, dict(source=source, title=title, count=0, severity=level))
        group["count"] += 1
        if _PRIORITY.get(level, 4) < _PRIORITY.get(group["severity"], 4):
            group["severity"] = level
    ordered = sorted(groups.values(), key=lambda g: (_PRIORITY.get(g["severity"], 4), -g["count"]))
    return {"total": len(events), "distinct": len(ordered), "groups": ordered}


def spoken_incidents(digest: dict) -> str:
    if not digest["total"]:
        return "Madrugada tranquila, sin incidencias registradas."
    top = digest["groups"][:3]
    parts = []
    if digest["total"] > 1:
        count = digest["distinct"]
        types = "un tipo" if count == 1 else f"{count} tipos"
        parts.append(f"Durante la noche hubo {digest['total']} avisos de {types}.")
    for item in top:
        repeats = f" ({item['count']} veces)" if item["count"] > 1 else ""
        priority = {"critical": "Crítico. ", "high": "Prioritario. "}.get(item["severity"], "")
        title = item["title"] if len(item["title"]) <= 110 else item["title"][:107] + "…"
        parts.append(f"{priority}{item['source'][:36]}, {title}{repeats}.")
    if len(top) < digest["distinct"]:
        parts.append("He resumido los tres grupos prioritarios.")
    return " ".join(parts)
