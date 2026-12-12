"""Compact night events by source and title, preserving counts and highest severity."""

import re
from typing import Any

from neo_core.config import DEFAULT_LIGHT_TARGETS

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


_ENTITY = re.compile(r"(?:entidad|dispositivo) HA '([^']+)'", re.I)


def _incident_title(title: str) -> str:
    if title.startswith("Home Assistant inaccesible"):
        return "Perdí el contacto con Home Assistant"
    if title.startswith("API de Proxmox VE inaccesible"):
        return "Perdí el contacto con Proxmox"
    if title.startswith("Contenedor Docker"):
        return "Uno de los servicios de Docker presentó problemas"
    if title.startswith("Nodo Proxmox"):
        return "Un nodo de Proxmox quedó fuera de línea"
    if re.search(
        r"https?://|\b(?:\d{1,3}\.){3}\d{1,3}\b|Traceback|home_assistant|unavailable|(?:light|sensor|media_player)\.",
        title,
        re.I,
    ):
        return "Hubo un problema de comunicación que conviene revisar"
    return title[:110].rstrip(". ")


def spoken_incidents(digest: dict, targets: dict[str, list[str]] | None = None) -> str:
    """Summarize by impact for the household. Leave raw counts and IDs in the tool."""
    if not digest["total"]:
        return "No tengo nuevas incidencias pendientes."
    rooms = {"kitchen": "la cocina", "living_room": "el salón", "entrance": "la entrada"}
    targets = DEFAULT_LIGHT_TARGETS if targets is None else targets
    affected: list[str] = []
    items: dict[str, str] = {}
    for group in digest["groups"]:
        entity = _ENTITY.search(group["title"])
        if entity and entity[1].startswith("light."):
            if entity[1] not in affected:
                affected.append(entity[1])
            key = "lighting"
        elif entity:
            key = (
                "Perdí el contacto con un reproductor de audio"
                if entity[1].startswith("media_player.")
                else "Algún dispositivo de la casa dejó de responder"
            )
        else:
            key = _incident_title(group["title"])
        items.setdefault(key, group["severity"])

    parts = []
    for key, severity in list(items.items())[:3]:
        if key == "lighting":
            areas = [
                label
                for name, label in rooms.items()
                if set(affected).intersection(targets.get(name, []))
            ]
            known = {eid for name in rooms for eid in targets.get(name, [])}
            if areas and known.issuperset(affected):
                where = ", ".join(areas[:-1]) + " y " + areas[-1] if len(areas) > 1 else areas[0]
                key = f"Durante la noche perdí el contacto con luces de {where}"
            else:
                key = "Durante la noche algunas luces dejaron de responder"
        prefix = {"critical": "Alerta crítica. ", "high": "Atención. "}.get(severity, "")
        parts.append(f"{prefix}{key}.")
    if len(items) > 3:
        parts.append("Tengo más detalles si desea revisarlos.")
    return " ".join(parts)
