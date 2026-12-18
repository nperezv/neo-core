"""Real-time infrastructure Watchdog (CT host, Docker socket, Proxmox VE API, Home Assistant)."""

from __future__ import annotations

import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from neo_core.config import Settings
from neo_core.core.protocols import (
    DeliveryAction,
    EventSeverity,
    ProtocolManager,
    decide_event_delivery,
)
from neo_core.db.store import NeoStore
from neo_core.tools.home_assistant import HomeAssistantClient

_UNHEALTHY_CONTAINER_STATES = {"restarting", "dead", "paused"}


@dataclass(frozen=True, slots=True)
class ProbeIssue:
    """Deterministic infrastructure or device anomaly detected by the Watchdog."""

    key: str
    source: str
    severity: EventSeverity
    title: str
    details: dict[str, Any]


def _read_linux_mem_pct() -> float | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None
    values: dict[str, int] = {}
    for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":") and parts[1].isdigit():
            values[parts[0][:-1]] = int(parts[1])
    total = values.get("MemTotal", 0)
    avail = values.get("MemAvailable", 0)
    if total <= 0:
        return None
    return round(((total - avail) / total) * 100.0, 1)


def collect_host_metrics(
    settings: Settings, *, disk_path: str = "/"
) -> tuple[dict[str, Any], list[ProbeIssue]]:
    """Collect CPU load, RAM %, and root disk % from the CT/host without external deps."""
    usage = shutil.disk_usage(disk_path)
    disk_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
    disk_free_gb = round(usage.free / (1024**3), 2)
    mem_pct = _read_linux_mem_pct()

    load_1m: float | None = None
    getloadavg = getattr(os, "getloadavg", None)
    if callable(getloadavg):
        try:
            load_1m = round(getloadavg()[0], 2)
        except OSError:
            load_1m = None

    issues: list[ProbeIssue] = []
    if disk_pct >= 95.0:
        issues.append(
            ProbeIssue(
                key="host:disk_root",
                source="ct_host",
                severity=EventSeverity.CRITICAL,
                title=f"Disco raíz casi lleno ({disk_pct}% usado, {disk_free_gb} GB libres)",
                details={"disk_pct": disk_pct, "free_gb": disk_free_gb},
            )
        )
    elif disk_pct >= settings.watchdog_disk_warn_pct:
        issues.append(
            ProbeIssue(
                key="host:disk_root",
                source="ct_host",
                severity=EventSeverity.WARNING,
                title=f"Uso elevado de disco raíz ({disk_pct}%, {disk_free_gb} GB libres)",
                details={"disk_pct": disk_pct, "free_gb": disk_free_gb},
            )
        )

    if mem_pct is not None and mem_pct >= settings.watchdog_mem_warn_pct:
        sev = EventSeverity.HIGH if mem_pct >= 95.0 else EventSeverity.WARNING
        issues.append(
            ProbeIssue(
                key="host:memory",
                source="ct_host",
                severity=sev,
                title=f"Memoria del contenedor elevada ({mem_pct}% utilizada)",
                details={"memory_used_pct": mem_pct},
            )
        )

    metrics = {
        "disk_used_pct": disk_pct,
        "disk_free_gb": disk_free_gb,
        "memory_used_pct": mem_pct,
        "load_1m": load_1m,
    }
    return metrics, issues


async def check_docker_containers(
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
) -> tuple[dict[str, Any], list[ProbeIssue]]:
    """Query Docker Engine API over Unix socket (read-only) to inspect containers."""
    sock = Path(settings.docker_socket_path)
    if client is None and not sock.exists():
        return {"available": False, "reason": f"Socket not found at {sock}"}, []

    owns_client = client is None
    http = client or httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=str(sock)),
        base_url="http://docker",
        timeout=5.0,
    )
    try:
        resp = await http.get("/containers/json", params={"all": "1"})
        resp.raise_for_status()
        raw_list = resp.json()
    except Exception as exc:
        return {"available": False, "reason": str(exc)}, []
    finally:
        if owns_client:
            await http.aclose()

    containers: list[dict[str, Any]] = []
    issues: list[ProbeIssue] = []
    for item in raw_list:
        names = [n.lstrip("/") for n in (item.get("Names") or [])]
        name = names[0] if names else str(item.get("Id", ""))[:12]
        state = str(item.get("State") or "unknown").lower()
        status = str(item.get("Status") or "")
        containers.append({"name": name, "state": state, "status": status})

        is_unhealthy = "unhealthy" in status.lower()
        crashed_exit = state == "exited" and "exited (0)" not in status.lower()
        if state in _UNHEALTHY_CONTAINER_STATES or is_unhealthy or crashed_exit:
            sev = EventSeverity.HIGH if state in {"dead", "exited"} else EventSeverity.WARNING
            issues.append(
                ProbeIssue(
                    key=f"docker:{name}",
                    source="docker",
                    severity=sev,
                    title=f"Contenedor Docker '{name}' anómalo ({state}: {status})",
                    details={"container": name, "state": state, "status": status},
                )
            )

    return {"available": True, "count": len(containers), "containers": containers}, issues


async def check_proxmox_cluster(
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
) -> tuple[dict[str, Any], list[ProbeIssue]]:
    """Poll Proxmox VE cluster/resources via PVEAPIToken (read-only PVEAuditor)."""
    if not settings.pve_configured:
        return {"configured": False}, []

    owns_client = client is None
    headers = {"Authorization": f"PVEAPIToken={settings.pve_token_id}={settings.pve_token_secret}"}
    http = client or httpx.AsyncClient(
        base_url=settings.pve_url.rstrip("/"),
        headers=headers,
        verify=settings.pve_verify_ssl,
        timeout=8.0,
    )
    try:
        resp = await http.get("/api2/json/cluster/resources", headers=headers)
        resp.raise_for_status()
        items = (resp.json() or {}).get("data") or []
    except Exception as exc:
        issues = [
            ProbeIssue(
                key="pve:api",
                source="proxmox",
                severity=EventSeverity.HIGH,
                title=f"API de Proxmox VE inaccesible ({exc})",
                details={"url": settings.pve_url, "error": str(exc)},
            )
        ]
        return {"configured": True, "ok": False, "error": str(exc)}, issues
    finally:
        if owns_client:
            await http.aclose()

    nodes: list[dict[str, Any]] = []
    guests_summary = {"running": 0, "stopped": 0, "total": 0}
    storages: list[dict[str, Any]] = []
    issues: list[ProbeIssue] = []

    for res in items:
        rtype = res.get("type")
        if rtype == "node":
            node_name = str(res.get("node") or res.get("id") or "node")
            status = str(res.get("status") or "unknown")
            cpu_pct = round(float(res.get("cpu") or 0.0) * 100.0, 1)
            maxmem = float(res.get("maxmem") or 0.0)
            mem_pct = round((float(res.get("mem") or 0.0) / maxmem) * 100.0, 1) if maxmem else 0.0
            nodes.append(
                {
                    "node": node_name,
                    "status": status,
                    "cpu_pct": cpu_pct,
                    "mem_used_pct": mem_pct,
                }
            )
            if status != "online":
                issues.append(
                    ProbeIssue(
                        key=f"pve:node:{node_name}",
                        source="proxmox",
                        severity=EventSeverity.CRITICAL,
                        title=f"Nodo Proxmox '{node_name}' fuera de línea ({status})",
                        details={"node": node_name, "status": status},
                    )
                )
            elif mem_pct >= settings.watchdog_mem_warn_pct:
                issues.append(
                    ProbeIssue(
                        key=f"pve:node_mem:{node_name}",
                        source="proxmox",
                        severity=EventSeverity.HIGH,
                        title=f"RAM alta en nodo Proxmox '{node_name}' ({mem_pct}%)",
                        details={"node": node_name, "mem_used_pct": mem_pct},
                    )
                )
        elif rtype in {"qemu", "lxc"}:
            guests_summary["total"] += 1
            if res.get("status") == "running":
                guests_summary["running"] += 1
            else:
                guests_summary["stopped"] += 1
        elif rtype == "storage":
            sname = str(res.get("storage") or res.get("id") or "storage")
            node = str(res.get("node") or "")
            maxdisk = float(res.get("maxdisk") or 0.0)
            used_disk = float(res.get("disk") or 0.0)
            disk_pct = round((used_disk / maxdisk) * 100.0, 1) if maxdisk else 0.0
            storages.append({"storage": sname, "node": node, "disk_used_pct": disk_pct})
            if res.get("status") == "available" and disk_pct >= settings.watchdog_disk_warn_pct:
                sev = EventSeverity.CRITICAL if disk_pct >= 95.0 else EventSeverity.WARNING
                issues.append(
                    ProbeIssue(
                        key=f"pve:storage:{node}:{sname}",
                        source="proxmox",
                        severity=sev,
                        title=f"Storage Proxmox '{sname}' ({node}) al {disk_pct}%",
                        details={"storage": sname, "node": node, "disk_used_pct": disk_pct},
                    )
                )

    return {
        "configured": True,
        "ok": True,
        "nodes": nodes,
        "guests": guests_summary,
        "storages": storages,
    }, issues


async def check_home_assistant_health(
    settings: Settings,
    ha: HomeAssistantClient | None,
) -> tuple[dict[str, Any], list[ProbeIssue]]:
    """Verify configured Home Assistant lights, speaker, and optional watched entities."""
    if ha is None:
        return {"configured": False}, []

    issues: list[ProbeIssue] = []
    unavailable: list[str] = []
    try:
        lights = await ha.get_lights_snapshot()
    except Exception as exc:
        issues.append(
            ProbeIssue(
                key="ha:api",
                source="home_assistant",
                severity=EventSeverity.HIGH,
                title=f"Home Assistant inaccesible ({exc})",
                details={"url": settings.ha_url, "error": str(exc)},
            )
        )
        return {"configured": True, "ok": False, "error": str(exc)}, issues

    for light in lights:
        if light.state in {"unavailable", "unknown"}:
            unavailable.append(light.entity_id)
            issues.append(
                ProbeIssue(
                    key=f"ha:entity:{light.entity_id}",
                    source="home_assistant",
                    severity=EventSeverity.INFO,
                    title=f"Luz HA '{light.entity_id}' sin alimentación ({light.state})",
                    details={"entity_id": light.entity_id, "state": light.state},
                )
            )

    extra_targets = list(settings.watched_ha_entities)
    if settings.ha_media_player.strip():
        extra_targets.append(settings.ha_media_player.strip())

    seen = {light.entity_id for light in lights}
    watched_states: list[dict[str, str]] = []
    for entity_id in extra_targets:
        if entity_id in seen:
            continue
        seen.add(entity_id)
        try:
            st = await ha.get_entity_state(entity_id)
            watched_states.append({"entity_id": st.entity_id, "state": st.state})
            if st.state in {"unavailable", "unknown"}:
                unavailable.append(st.entity_id)
                issues.append(
                    ProbeIssue(
                        key=f"ha:entity:{st.entity_id}",
                        source="home_assistant",
                        severity=EventSeverity.WARNING,
                        title=f"Dispositivo HA '{st.entity_id}' en estado {st.state}",
                        details={"entity_id": st.entity_id, "state": st.state},
                    )
                )
        except Exception as exc:
            watched_states.append({"entity_id": entity_id, "state": "error"})
            issues.append(
                ProbeIssue(
                    key=f"ha:entity:{entity_id}",
                    source="home_assistant",
                    severity=EventSeverity.WARNING,
                    title=f"No se pudo leer entidad HA '{entity_id}' ({exc})",
                    details={"entity_id": entity_id, "error": str(exc)},
                )
            )

    return {
        "configured": True,
        "ok": True,
        "lights_total": len(lights),
        "lights_on": sum(1 for item in lights if item.state == "on"),
        "unavailable": unavailable,
        "watched": watched_states,
    }, issues


class InfraWatchdog:
    """Periodic infrastructure monitor with stateful deduplication and Quiet Hours awareness."""

    def __init__(
        self,
        settings: Settings,
        store: NeoStore,
        protocols: ProtocolManager,
        ha: HomeAssistantClient | None = None,
        *,
        on_immediate_alert: Callable[[ProbeIssue, datetime], Awaitable[None]] | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._protocols = protocols
        self._ha = ha
        self._on_immediate_alert = on_immediate_alert
        self._tz = ZoneInfo(settings.timezone)
        self._active_incidents: dict[str, ProbeIssue] = {}
        self.last_report: dict[str, Any] | None = None

    async def collect_report(
        self,
        *,
        now: datetime | None = None,
        docker_client: httpx.AsyncClient | None = None,
        pve_client: httpx.AsyncClient | None = None,
    ) -> tuple[dict[str, Any], list[ProbeIssue]]:
        """Collect all health metrics and current probe issues without mutating state."""
        current = (now or datetime.now(self._tz)).astimezone(self._tz)
        host_info, host_issues = collect_host_metrics(self._settings)
        docker_info, docker_issues = await check_docker_containers(
            self._settings, client=docker_client
        )
        pve_info, pve_issues = await check_proxmox_cluster(self._settings, client=pve_client)
        ha_info, ha_issues = await check_home_assistant_health(self._settings, self._ha)

        issues = [*host_issues, *docker_issues, *pve_issues, *ha_issues]
        report: dict[str, Any] = {
            "checked_at": current.isoformat(),
            "healthy": len(issues) == 0,
            "issue_count": len(issues),
            "issues": [
                {
                    "key": i.key,
                    "source": i.source,
                    "severity": i.severity.value,
                    "title": i.title,
                    "details": i.details,
                }
                for i in issues
            ],
            "host": host_info,
            "docker": docker_info,
            "proxmox": pve_info,
            "home_assistant": ha_info,
        }
        return report, issues

    async def run_once(
        self,
        *,
        now: datetime | None = None,
        docker_client: httpx.AsyncClient | None = None,
        pve_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Run one sweep, record new/recovered incidents cleanly, and trigger alerts if allowed."""
        current = (now or datetime.now(self._tz)).astimezone(self._tz)
        report, current_issues = await self.collect_report(
            now=current, docker_client=docker_client, pve_client=pve_client
        )
        quiet = self._protocols.effective_quiet_hours(
            current.time(),
            self._settings.quiet_hours_start,
            self._settings.quiet_hours_end,
        )
        user_away = self._protocols.active_protocol == "away_guard"
        emergency_override = self._protocols.active_protocol == "incident_room"

        current_map = {issue.key: issue for issue in current_issues}
        new_alerts: list[str] = []
        recovered: list[str] = []

        # Emit only on new incidents or severity escalations (never spam unchanged failures).
        for key, issue in current_map.items():
            prev = self._active_incidents.get(key)
            if prev is not None and prev.severity == issue.severity:
                continue
            delivery = decide_event_delivery(
                issue.severity,
                is_quiet=quiet,
                user_away=user_away,
                emergency_override=emergency_override,
            )
            await self._store.enqueue_event(
                source=issue.source,
                severity=issue.severity.value,
                title=issue.title,
                delivery_status=delivery.value,
                payload=issue.details,
            )
            new_alerts.append(issue.title)
            if delivery == DeliveryAction.IMMEDIATE and self._on_immediate_alert is not None:
                await self._on_immediate_alert(issue, current)

        for prev_key, prev_issue in list(self._active_incidents.items()):
            if prev_key not in current_map:
                recovered.append(prev_key)
                await self._store.enqueue_event(
                    source=prev_issue.source,
                    severity=EventSeverity.INFO.value,
                    title=f"Recuperado: {prev_issue.title}",
                    delivery_status=DeliveryAction.SILENT_LOG.value,
                    payload={"recovered_key": prev_key, **prev_issue.details},
                )

        self._active_incidents = current_map
        report["new_alerts"] = new_alerts
        report["recovered"] = recovered
        report["quiet_hours_active"] = quiet
        self.last_report = report
        return report


def format_issue_alert(issue: ProbeIssue) -> dict[str, Any]:
    """Serialize a ProbeIssue cleanly for notifications or JSON responses."""
    return asdict(issue)
