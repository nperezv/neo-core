"""Isolated Proxmox VE Lab Orchestrator (Pool- and VMID-confined QEMU/LXC lifecycle)."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import secrets
from typing import Any
from urllib.parse import quote

import httpx
import yaml

from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.tools.workspace import WorkspaceWorkshop

_SAFE_NAME_RE = re.compile(r"[^a-z0-9-]+")
_SNAP_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{1,39}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")
_STORAGE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_OSTEMPLATE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*:vztmpl/[a-zA-Z0-9._-]+$")
_TPL_FILE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]+$")
_POWER_ACTIONS: frozenset[str] = frozenset({"start", "shutdown", "stop", "reboot"})


def _sanitize_guest_name(raw_name: str, pool: str) -> str:
    slug = _SAFE_NAME_RE.sub("-", raw_name.strip().lower()).strip("-")
    if not slug:
        raise ValueError("Guest name must contain alphanumeric characters.")
    prefix = f"{_SAFE_NAME_RE.sub('-', pool.lower()).strip('-')}-"
    if prefix != "-" and not slug.startswith(prefix):
        slug = f"{prefix}{slug}"
    return slug[:63].rstrip("-")


def _extract_ipv4_list(raw_interfaces: Any, guest_kind: str) -> list[str]:
    ips: list[str] = []
    if guest_kind == "qemu":
        ifaces = (
            raw_interfaces.get("result")
            if isinstance(raw_interfaces, dict)
            else raw_interfaces
        )
        if not isinstance(ifaces, list):
            return ips
        for iface in ifaces:
            for addr in iface.get("ip-addresses") or []:
                ip_val = str(addr.get("ip-address", "")).strip()
                if addr.get("ip-address-type") != "ipv4" or not ip_val:
                    continue
                try:
                    ip_obj = ipaddress.ip_address(ip_val)
                    if not ip_obj.is_loopback and not ip_obj.is_link_local:
                        ips.append(ip_val)
                except ValueError:
                    continue
        return ips

    if isinstance(raw_interfaces, list):
        for iface in raw_interfaces:
            inet = str(iface.get("inet") or "").split("/", 1)[0].strip()
            if not inet:
                continue
            try:
                ip_obj = ipaddress.ip_address(inet)
                if not ip_obj.is_loopback and not ip_obj.is_link_local:
                    ips.append(inet)
            except ValueError:
                continue
    return ips


class ProxmoxLabOrchestrator:
    """Manages ephemeral Proxmox LXC/VM labs strictly confined to one pool and VMID range."""

    def __init__(
        self,
        settings: Settings,
        protocols: ProtocolManager,
        *,
        workshop: WorkspaceWorkshop | None = None,
        client: httpx.AsyncClient | None = None,
        task_poll_interval: float = 1.0,
    ) -> None:
        self._settings = settings
        self._protocols = protocols
        self._workshop = workshop or WorkspaceWorkshop(settings)
        self._external_client = client
        self._poll_interval = max(0.01, float(task_poll_interval))

    def with_workshop(self, workshop: WorkspaceWorkshop) -> ProxmoxLabOrchestrator:
        return ProxmoxLabOrchestrator(
            self._settings, self._protocols, workshop=workshop,
            client=self._external_client, task_poll_interval=self._poll_interval,
        )

    def _base_api_url(self) -> str:
        base = self._settings.effective_pve_lab_url.rstrip("/")
        if not base:
            raise RuntimeError(
                "Proxmox Lab URL is not configured (set NEO_PVE_URL or NEO_PVE_LAB_URL)."
            )
        if base.endswith("/api2/json"):
            return base
        return f"{base}/api2/json"

    def _auth_headers(self) -> dict[str, str]:
        if not self._settings.pve_lab_configured:
            raise RuntimeError(
                "Proxmox Lab API token is not configured "
                "(set NEO_PVE_LAB_TOKEN_ID and NEO_PVE_LAB_TOKEN_SECRET)."
            )
        tid = self._settings.pve_lab_token_id.strip()
        sec = self._settings.pve_lab_token_secret.strip()
        return {"Authorization": f"PVEAPIToken={tid}={sec}"}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self._base_api_url()}/{path.lstrip('/')}"
        headers = self._auth_headers()
        if self._external_client is not None:
            resp = await self._external_client.request(
                method, url, params=params, data=data, headers=headers
            )
            resp.raise_for_status()
            return (resp.json() or {}).get("data")

        async with httpx.AsyncClient(
            verify=self._settings.effective_pve_lab_verify_ssl,
            timeout=self._settings.pve_lab_timeout_seconds,
        ) as client:
            resp = await client.request(method, url, params=params, data=data, headers=headers)
            resp.raise_for_status()
            return (resp.json() or {}).get("data")

    def _assert_vmid_in_range(self, vmid: int) -> int:
        val = int(vmid)
        lo = self._settings.pve_lab_vmid_min
        hi = self._settings.pve_lab_vmid_max
        if val < lo or val > hi:
            raise PermissionError(
                f"VMID {val} is outside isolated lab range {lo}..{hi}; refusing production access."
            )
        return val

    async def _get_pool_members(self) -> dict[int, dict[str, Any]]:
        pool_name = quote(self._settings.pve_lab_pool.strip(), safe="")
        data = await self._request("GET", f"/pools/{pool_name}")
        members = (data or {}).get("members") or []
        by_vmid: dict[int, dict[str, Any]] = {}
        for item in members:
            if item.get("vmid") is None:
                continue
            by_vmid[int(item["vmid"])] = item
        return by_vmid

    async def _require_confined_guest(self, vmid: int) -> tuple[str, str, str, str]:
        """Verify VMID is within configured lab range AND inside the isolated lab pool."""
        target_id = self._assert_vmid_in_range(vmid)
        members = await self._get_pool_members()
        member = members.get(target_id)
        if member is None:
            raise PermissionError(
                f"VMID {target_id} is not a member of lab pool {self._settings.pve_lab_pool!r}."
            )
        kind = str(member.get("type") or "")
        if kind not in {"qemu", "lxc"}:
            raise ValueError(f"Unsupported guest type {kind!r} for VMID {target_id}.")
        node = str(member.get("node") or "")
        if not node:
            raise RuntimeError(f"Proxmox did not report node for VMID {target_id}.")
        name = str(member.get("name") or f"vm-{target_id}")
        status = str(member.get("status") or "unknown")
        return kind, node, name, status

    @staticmethod
    def _build_lxc_net0(
        *,
        bridge: str,
        ip: str = "dhcp",
        gateway: str = "",
        vlan_tag: int | None = None,
    ) -> str:
        clean_bridge = bridge.strip()
        if not _STORAGE_RE.fullmatch(clean_bridge):
            raise ValueError(f"Invalid network bridge name: {bridge!r}")
        clean_ip = ip.strip() or "dhcp"
        if clean_ip.lower() != "dhcp":
            ipaddress.ip_interface(clean_ip)
        if gateway.strip():
            ipaddress.ip_address(gateway.strip())
        net_parts = ["name=eth0", f"bridge={clean_bridge}", f"ip={clean_ip}"]
        if gateway.strip():
            net_parts.append(f"gw={gateway.strip()}")
        if vlan_tag is not None:
            tag_val = int(vlan_tag)
            if tag_val < 1 or tag_val > 4094:
                raise ValueError("vlan_tag must be between 1 and 4094.")
            net_parts.append(f"tag={tag_val}")
        return ",".join(net_parts)

    async def wait_task(self, node: str, upid: str, *, timeout_seconds: float = 90.0) -> str:
        """Poll a Proxmox UPID task until stopped and assert exitstatus == OK."""
        if not upid:
            return "OK"
        encoded_upid = quote(upid, safe="")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(5.0, float(timeout_seconds))
        while True:
            status_data = await self._request(
                "GET", f"/nodes/{quote(node, safe='')}/tasks/{encoded_upid}/status"
            )
            state = (status_data or {}).get("status")
            if state == "stopped":
                exit_status = str((status_data or {}).get("exitstatus") or "unknown")
                if exit_status != "OK":
                    raise RuntimeError(f"Proxmox task {upid} failed: {exit_status}")
                return exit_status
            if loop.time() >= deadline:
                raise TimeoutError(f"Proxmox task {upid} did not finish within {timeout_seconds}s.")
            await asyncio.sleep(self._poll_interval)

    async def inspect_overview(self) -> dict[str, Any]:
        """List cluster nodes, storages, cloneable templates, and isolated lab guests."""
        resources = await self._request("GET", "/cluster/resources") or []
        pool_members = await self._get_pool_members()

        nodes: list[dict[str, Any]] = []
        storages: list[dict[str, Any]] = []
        templates: list[dict[str, Any]] = []
        lab_guests: list[dict[str, Any]] = []

        for res in resources:
            rtype = res.get("type")
            if rtype == "node":
                maxmem = float(res.get("maxmem") or 0.0)
                used_mem = float(res.get("mem") or 0.0)
                mem_pct = round((used_mem / maxmem) * 100.0, 1) if maxmem else 0.0
                nodes.append(
                    {
                        "node": res.get("node"),
                        "status": res.get("status"),
                        "cpu_pct": round(float(res.get("cpu") or 0.0) * 100.0, 1),
                        "mem_used_pct": mem_pct,
                    }
                )
            elif rtype == "storage":
                maxdisk = float(res.get("maxdisk") or 0.0)
                disk_pct = (
                    round((float(res.get("disk") or 0.0) / maxdisk) * 100.0, 1) if maxdisk else 0.0
                )
                storages.append(
                    {
                        "storage": res.get("storage"),
                        "node": res.get("node"),
                        "content": res.get("content", ""),
                        "status": res.get("status"),
                        "disk_used_pct": disk_pct,
                    }
                )
            elif rtype in {"qemu", "lxc"} and res.get("template"):
                templates.append(
                    {
                        "vmid": int(res["vmid"]),
                        "type": rtype,
                        "name": res.get("name", ""),
                        "node": res.get("node", ""),
                    }
                )

        lo = self._settings.pve_lab_vmid_min
        hi = self._settings.pve_lab_vmid_max
        for vmid, m in sorted(pool_members.items()):
            lab_guests.append(
                {
                    "vmid": vmid,
                    "type": m.get("type"),
                    "name": m.get("name", ""),
                    "node": m.get("node", ""),
                    "status": m.get("status", "unknown"),
                    "in_allowed_range": lo <= vmid <= hi,
                }
            )

        vztmpl_list: list[dict[str, Any]] = []
        for st in storages:
            if st.get("status") != "available":
                continue
            if "vztmpl" not in str(st.get("content", "")).split(","):
                continue
            st_node = str(st.get("node") or "")
            st_name = str(st.get("storage") or "")
            if not st_node or not st_name:
                continue
            try:
                node_q = quote(st_node, safe="")
                st_q = quote(st_name, safe="")
                content_items = (
                    await self._request(
                        "GET",
                        f"/nodes/{node_q}/storage/{st_q}/content",
                        params={"content": "vztmpl"},
                    )
                    or []
                )
                for item in content_items:
                    vztmpl_list.append(
                        {
                            "volid": item.get("volid", ""),
                            "node": st_node,
                            "storage": st_name,
                            "size_mb": round(float(item.get("size") or 0) / (1024 * 1024), 1),
                        }
                    )
            except Exception:
                continue

        return {
            "ok": True,
            "pool": self._settings.pve_lab_pool,
            "vmid_range": f"{lo}..{hi}",
            "nodes": nodes,
            "storages": storages,
            "templates": sorted(templates, key=lambda t: t["vmid"]),
            "vztmpl": sorted(vztmpl_list, key=lambda item: str(item["volid"])),
            "lab_guests": lab_guests,
        }

    def _choose_lab_vmid(
        self, resources: list[dict[str, Any]], newid: int | None = None
    ) -> int:
        used_vmids = {int(r["vmid"]) for r in resources if r.get("vmid") is not None}
        lo = self._settings.pve_lab_vmid_min
        hi = self._settings.pve_lab_vmid_max
        if newid is not None:
            chosen = self._assert_vmid_in_range(newid)
            if chosen in used_vmids:
                raise ValueError(f"Requested lab VMID {chosen} is already in use.")
            return chosen
        chosen = next((cand for cand in range(lo, hi + 1) if cand not in used_vmids), -1)
        if chosen < 0:
            raise RuntimeError(f"No free VMID left inside lab range {lo}..{hi}.")
        return chosen

    def _pick_online_node(self, resources: list[dict[str, Any]], explicit: str = "") -> str:
        if explicit.strip():
            return explicit.strip()
        for res in resources:
            if res.get("type") == "node" and res.get("status") == "online" and res.get("node"):
                return str(res["node"])
        for res in resources:
            if res.get("type") == "node" and res.get("node"):
                return str(res["node"])
        raise RuntimeError("No Proxmox node found in /cluster/resources.")

    async def list_appliances(
        self,
        *,
        node: str = "",
        search: str = "",
        limit: int = 25,
    ) -> dict[str, Any]:
        """List downloaded vztmpl images and official Proxmox LXC catalog templates."""
        overview = await self.inspect_overview()
        target_node = self._pick_online_node(
            [{"type": "node", **n} for n in overview["nodes"]], explicit=node
        )
        raw_catalog = (
            await self._request("GET", f"/nodes/{quote(target_node, safe='')}/aplinfo") or []
        )
        q = search.strip().lower()
        catalog: list[dict[str, Any]] = []
        for entry in raw_catalog:
            tpl = str(entry.get("template") or "")
            headline = str(entry.get("headline") or entry.get("description") or "")
            os_name = str(entry.get("os") or "")
            if q and q not in f"{tpl} {os_name} {headline}".lower():
                continue
            catalog.append(
                {
                    "template": tpl,
                    "os": os_name,
                    "version": str(entry.get("version") or ""),
                    "section": str(entry.get("section") or ""),
                    "headline": headline,
                }
            )
            if len(catalog) >= max(1, min(int(limit), 60)):
                break

        return {
            "ok": True,
            "node": target_node,
            "downloaded": overview.get("vztmpl", []),
            "catalog": catalog,
        }

    async def download_vztmpl(
        self,
        template: str,
        *,
        node: str = "",
        storage: str = "local",
    ) -> dict[str, Any]:
        """Download an official LXC appliance template onto a Proxmox storage volume."""
        clean_tpl = template.strip()
        if not _TPL_FILE_RE.fullmatch(clean_tpl):
            raise ValueError(f"Invalid appliance template filename: {template!r}")
        clean_storage = storage.strip()
        if not _STORAGE_RE.fullmatch(clean_storage):
            raise ValueError(f"Invalid storage name: {storage!r}")

        resources = await self._request("GET", "/cluster/resources") or []
        target_node = self._pick_online_node(resources, explicit=node)
        upid = await self._request(
            "POST",
            f"/nodes/{quote(target_node, safe='')}/aplinfo",
            data={"storage": clean_storage, "template": clean_tpl},
        )
        await self.wait_task(target_node, str(upid or ""), timeout_seconds=180.0)
        return {
            "ok": True,
            "node": target_node,
            "storage": clean_storage,
            "volid": f"{clean_storage}:vztmpl/{clean_tpl}",
        }

    def get_lab_ssh_key_info(self) -> dict[str, Any]:
        """Inspect or initialize the dedicated NEO Lab Ed25519 public key (never private key)."""
        info = self._workshop.get_lab_ssh_public_key_info()
        return {"ok": True, **info}

    async def _wait_guest_ready(
        self,
        vmid: int,
        *,
        wait_seconds: float = 20.0,
    ) -> dict[str, Any]:
        """Poll until a started lab guest reaches running state and reports an IPv4 address."""
        if wait_seconds <= 0:
            try:
                info = await self.get_guest_interfaces(vmid)
                return {
                    "status": info.get("status", "unknown"),
                    "ipv4": info.get("ipv4") or [],
                    "ip_ready": bool(info.get("ipv4")),
                }
            except Exception:
                return {"status": "unknown", "ipv4": [], "ip_ready": False}

        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(wait_seconds)
        last_status = "unknown"
        while True:
            try:
                info = await self.get_guest_interfaces(vmid)
                last_status = str(info.get("status") or "unknown")
                ips = info.get("ipv4") or []
                if last_status == "running" and ips:
                    return {"status": last_status, "ipv4": ips, "ip_ready": True}
            except Exception:
                pass
            remaining = deadline - loop.time()
            if remaining <= 0:
                return {"status": last_status, "ipv4": [], "ip_ready": False}
            await asyncio.sleep(min(self._poll_interval, remaining))

    async def get_guest_interfaces(self, vmid: int) -> dict[str, Any]:
        """Inspect active non-loopback IPv4 addresses of a running confined lab guest."""
        kind, node, name, status = await self._require_confined_guest(vmid)
        node_q = quote(node, safe="")
        if status == "unknown" or name == f"vm-{vmid}":
            current = await self._request("GET", f"/nodes/{node_q}/{kind}/{vmid}/status/current")
            name = (current or {}).get("name") or name
            status = (current or {}).get("status") or status
        if status != "running":
            return {
                "ok": True,
                "vmid": int(vmid),
                "name": name,
                "status": status,
                "ipv4": [],
            }
        path = (
            f"/nodes/{node_q}/qemu/{int(vmid)}/agent/network-get-interfaces"
            if kind == "qemu"
            else f"/nodes/{node_q}/lxc/{int(vmid)}/interfaces"
        )
        try:
            raw = await self._request("GET", path)
            ips = _extract_ipv4_list(raw, kind)
        except Exception as exc:
            return {
                "ok": True,
                "vmid": int(vmid),
                "name": name,
                "status": status,
                "ipv4": [],
                "note": f"Interfaces unavailable yet ({exc})",
            }
        return {"ok": True, "vmid": int(vmid), "name": name, "status": status, "ipv4": ips}

    async def list_snapshots(self, vmid: int) -> dict[str, Any]:
        """List snapshots on a confined lab guest."""
        kind, node, name, _ = await self._require_confined_guest(vmid)
        raw = await self._request(
            "GET", f"/nodes/{quote(node, safe='')}/{kind}/{int(vmid)}/snapshot"
        )
        snaps = [
            {
                "name": s.get("name"),
                "description": s.get("description", ""),
                "snaptime": s.get("snaptime"),
                "vmstate": bool(s.get("vmstate", 0)),
            }
            for s in (raw or [])
            if s.get("name") != "current"
        ]
        return {"ok": True, "vmid": int(vmid), "name": name, "snapshots": snaps}

    async def clone_template(
        self,
        source_vmid: int,
        name: str,
        *,
        newid: int | None = None,
        target_node: str = "",
        storage: str = "",
        full_clone: bool = False,
        cores: int | None = None,
        memory_mb: int | None = None,
        ipconfig0: str = "",
        ciuser: str = "",
        bridge: str = "",
        ip: str = "",
        gateway: str = "",
        vlan_tag: int | None = None,
        start: bool = True,
        wait_seconds: float = 20.0,
    ) -> dict[str, Any]:
        """Clone a Proxmox template into the isolated neo-lab pool and VMID range."""
        resources = await self._request("GET", "/cluster/resources") or []
        src_entry = next(
            (
                r
                for r in resources
                if r.get("vmid") is not None and int(r["vmid"]) == int(source_vmid)
            ),
            None,
        )
        if src_entry is None:
            raise ValueError(f"Source template VMID {source_vmid} was not found in cluster.")
        kind = str(src_entry.get("type") or "")
        if kind not in {"qemu", "lxc"} or not src_entry.get("template"):
            raise PermissionError(
                f"Source VMID {source_vmid} is not marked as a template; refusing live VM clone."
            )

        chosen_id = self._choose_lab_vmid(resources, newid=newid)

        source_node = str(src_entry.get("node") or "")
        dest_node = target_node.strip() or source_node
        guest_name = _sanitize_guest_name(name, self._settings.pve_lab_pool)

        clone_payload: dict[str, Any] = {
            "newid": str(chosen_id),
            "pool": self._settings.pve_lab_pool.strip(),
            "full": "1" if full_clone else "0",
        }
        clone_payload["name" if kind == "qemu" else "hostname"] = guest_name
        if target_node.strip() and target_node.strip() != source_node:
            clone_payload["target"] = target_node.strip()
        if storage.strip():
            clone_payload["storage"] = storage.strip()

        clone_upid = await self._request(
            "POST",
            f"/nodes/{quote(source_node, safe='')}/{kind}/{int(source_vmid)}/clone",
            data=clone_payload,
        )
        await self.wait_task(source_node, str(clone_upid or ""))

        cfg_updates: dict[str, Any] = {}
        if cores is not None:
            cfg_updates["cores"] = str(max(1, min(int(cores), 16)))
        if memory_mb is not None:
            cfg_updates["memory"] = str(max(128, min(int(memory_mb), 65536)))
        if kind == "qemu" and ipconfig0.strip():
            cfg_updates["ipconfig0"] = ipconfig0.strip()
        if kind == "qemu" and ciuser.strip():
            cfg_updates["ciuser"] = ciuser.strip()
        if kind == "lxc" and (
            bridge.strip() or ip.strip() or gateway.strip() or vlan_tag is not None
        ):
            cfg_updates["net0"] = self._build_lxc_net0(
                bridge=bridge.strip() or "vmbr0",
                ip=ip.strip() or "dhcp",
                gateway=gateway,
                vlan_tag=vlan_tag,
            )

        if cfg_updates:
            await self._request(
                "PUT",
                f"/nodes/{quote(dest_node, safe='')}/{kind}/{chosen_id}/config",
                data=cfg_updates,
            )

        runtime = {"status": "stopped", "ipv4": [], "ip_ready": False}
        if start:
            start_upid = await self._request(
                "POST",
                f"/nodes/{quote(dest_node, safe='')}/{kind}/{chosen_id}/status/start",
            )
            await self.wait_task(dest_node, str(start_upid or ""))
            runtime = await self._wait_guest_ready(chosen_id, wait_seconds=wait_seconds)

        return {
            "ok": True,
            "vmid": chosen_id,
            "type": kind,
            "name": guest_name,
            "node": dest_node,
            "pool": self._settings.pve_lab_pool,
            "source_template_vmid": int(source_vmid),
            "source_template_name": str(src_entry.get("name") or ""),
            "access_verified": False,
            "started": start,
            "status": runtime["status"],
            "ipv4": runtime["ipv4"],
            "ip_ready": runtime["ip_ready"],
        }

    async def power_action(self, vmid: int, action: str) -> dict[str, Any]:
        """Run start, shutdown, stop, or reboot on a confined lab guest."""
        act = action.strip().lower()
        if act not in _POWER_ACTIONS:
            raise ValueError(f"Unsupported power action {action!r}.")
        kind, node, name, _ = await self._require_confined_guest(vmid)
        upid = await self._request(
            "POST", f"/nodes/{quote(node, safe='')}/{kind}/{int(vmid)}/status/{act}"
        )
        await self.wait_task(node, str(upid or ""))
        return {"ok": True, "vmid": int(vmid), "name": name, "action": act}

    async def create_snapshot(
        self,
        vmid: int,
        snap_name: str,
        *,
        description: str = "",
        vmstate: bool = False,
    ) -> dict[str, Any]:
        """Create a point-in-time snapshot on a confined lab guest."""
        clean_snap = snap_name.strip()
        if not _SNAP_NAME_RE.fullmatch(clean_snap):
            raise ValueError(
                "Snapshot name must start with a letter and use 2-40 [a-zA-Z0-9_-] characters."
            )
        kind, node, name, _ = await self._require_confined_guest(vmid)
        payload: dict[str, Any] = {"snapname": clean_snap}
        if description.strip():
            payload["description"] = description.strip()[:256]
        if kind == "qemu" and vmstate:
            payload["vmstate"] = "1"
        upid = await self._request(
            "POST",
            f"/nodes/{quote(node, safe='')}/{kind}/{int(vmid)}/snapshot",
            data=payload,
        )
        await self.wait_task(node, str(upid or ""))
        return {"ok": True, "vmid": int(vmid), "name": name, "snapshot": clean_snap}

    async def rollback_snapshot(self, vmid: int, snap_name: str) -> dict[str, Any]:
        """Roll back a confined lab guest to a named snapshot."""
        clean_snap = snap_name.strip()
        if not _SNAP_NAME_RE.fullmatch(clean_snap):
            raise ValueError("Invalid snapshot name.")
        kind, node, name, _ = await self._require_confined_guest(vmid)
        upid = await self._request(
            "POST",
            f"/nodes/{quote(node, safe='')}/{kind}/{int(vmid)}/snapshot/"
            f"{quote(clean_snap, safe='')}/rollback",
        )
        await self.wait_task(node, str(upid or ""))
        return {"ok": True, "vmid": int(vmid), "name": name, "rolled_back_to": clean_snap}

    def _destruction_authorized(self, confirmed: bool) -> dict[str, Any] | None:
        if confirmed or self._protocols.active_protocol == "clean_slate":
            return None
        return {
            "ok": False,
            "requires_confirmation": True,
            "message": (
                "Destroying Proxmox lab guests requires explicit confirmed=true or active "
                "'clean_slate' protocol."
            ),
        }

    async def destroy_guest(self, vmid: int, *, confirmed: bool = False) -> dict[str, Any]:
        """Stop (if running) and purge a confined guest inside neo-lab pool and VMID range."""
        gate = self._destruction_authorized(confirmed)
        if gate is not None:
            return gate
        kind, node, name, status = await self._require_confined_guest(vmid)
        members = await self._get_pool_members()
        if (members.get(int(vmid)) or {}).get("template"):
            raise PermissionError(
                f"VMID {vmid} is marked as a Proxmox template; refusing teardown."
            )
        node_q = quote(node, safe="")
        if status == "unknown":
            current = await self._request(
                "GET", f"/nodes/{node_q}/{kind}/{int(vmid)}/status/current"
            )
            status = str((current or {}).get("status") or status)
        if status == "running":
            stop_upid = await self._request(
                "POST", f"/nodes/{node_q}/{kind}/{int(vmid)}/status/stop"
            )
            await self.wait_task(node, str(stop_upid or ""))
        del_upid = await self._request(
            "DELETE",
            f"/nodes/{node_q}/{kind}/{int(vmid)}",
            params={"purge": 1, "destroy-unreferenced-disks": 1},
        )
        await self.wait_task(node, str(del_upid or ""))
        return {"ok": True, "destroyed_vmid": int(vmid), "name": name, "type": kind}

    async def destroy_pool(self, *, confirmed: bool = False) -> dict[str, Any]:
        """Teardown all guests inside the isolated lab pool and allowed VMID range."""
        gate = self._destruction_authorized(confirmed)
        if gate is not None:
            return gate
        members = await self._get_pool_members()
        lo = self._settings.pve_lab_vmid_min
        hi = self._settings.pve_lab_vmid_max
        destroyed: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for vmid, member in sorted(members.items()):
            if member.get("template"):
                skipped.append(
                    {"vmid": vmid, "reason": "Protected Proxmox template"}
                )
                continue
            if vmid < lo or vmid > hi:
                skipped.append(
                    {"vmid": vmid, "reason": f"Outside allowed VMID range {lo}..{hi}"}
                )
                continue
            res = await self.destroy_guest(vmid, confirmed=True)
            destroyed.append(res)

        return {
            "ok": len(skipped) == 0,
            "pool": self._settings.pve_lab_pool,
            "destroyed": destroyed,
            "skipped": skipped,
        }

    async def export_ansible_inventory(
        self, lab_name: str = "current", *, vmids: list[int] | None = None,
        wait_seconds: float = 60, require_ready: bool = True,
    ) -> dict[str, Any]:
        """Export selected guests once ready, or take an explicit pool-wide snapshot."""
        clean_lab = lab_name.strip().lower()
        if not _SLUG_RE.fullmatch(clean_lab):
            raise ValueError("Invalid lab_name; use 2-41 lowercase [a-z0-9_-] characters.")

        lo = self._settings.pve_lab_vmid_min
        hi = self._settings.pve_lab_vmid_max
        if vmids == []:
            raise ValueError("Provide at least one VMID.")
        if vmids is None:
            members = await self._get_pool_members()
            selected = sorted(vmid for vmid in members if lo <= vmid <= hi)
        else:
            selected = sorted({self._assert_vmid_in_range(vmid) for vmid in vmids})
        require_ready = require_ready and vmids is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        hosts: dict[str, dict[str, Any]] = {}
        while True:
            members = await self._get_pool_members()
            hosts.clear()
            pending = {}
            for vmid in selected:
                entry = members.get(vmid)
                if entry is None:
                    pending[vmid] = "Guest not visible in the configured pool"
                    continue
                info = await self.get_guest_interfaces(vmid)
                host_key = info["name"]
                ips = info["ipv4"]
                unresolved_name = not entry.get("name") and host_key == f"vm-{vmid}"
                if unresolved_name or info["status"] != "running" or not ips:
                    pending[vmid] = info.get("note") or (
                        f"status={info['status']}, name={entry.get('name')}, ipv4={ips}"
                    )
                if host_key in hosts:
                    raise ValueError(f"Duplicate inventory hostname: {host_key}")
                hosts[host_key] = {
                    "pve_vmid": vmid,
                    "pve_type": entry.get("type"),
                    "pve_node": entry.get("node"),
                    "pve_status": info["status"],
                }
                if ips:
                    hosts[host_key]["ansible_host"] = ips[0]
            if not require_ready or not pending:
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                return {"ok": False, "status": "pending", "pending": pending,
                        "lab_name": clean_lab, "vmids": selected, "inventory_written": False}
            await asyncio.sleep(min(self._poll_interval, remaining))

        inv_doc = {"all": {"children": {"neo_lab": {"hosts": hosts}}}}
        yaml_text = "---\n" + yaml.safe_dump(inv_doc, sort_keys=False, allow_unicode=True)
        written = self._workshop.write_file(
            f"ansible/labs/{clean_lab}/hosts.yml", yaml_text, overwrite=True
        )
        _, saved = self._workshop.read_raw_text(written["path"])
        if yaml.safe_load(saved) != inv_doc:
            raise RuntimeError("Inventory verification failed after writing to the workspace.")
        return {
            "ok": True,
            "inventory_path": written["path"],
            "inventory_written": True,
            "ssh_authentication": "not_checked",
            "ready": bool(hosts) and not pending,
            "host_count": len(hosts),
            "hosts": hosts,
        }

    def delete_ansible_inventory(
        self, lab_name: str, *, confirmed: bool = False
    ) -> dict[str, Any]:
        """Remove a generated workspace ansible/labs/<lab_name>/ folder after confirmation."""
        clean_lab = lab_name.strip().lower()
        if not _SLUG_RE.fullmatch(clean_lab):
            raise ValueError("Invalid lab_name; use 2-41 lowercase [a-z0-9_-] characters.")
        rel_dir = f"ansible/labs/{clean_lab}"
        if not confirmed:
            return {
                "ok": False,
                "requires_confirmation": True,
                "action": "delete_inventory",
                "target": rel_dir,
                "message": (
                    f"Deleting workspace inventory {rel_dir} requires confirmation "
                    "(confirmed=true)."
                ),
            }
        removed = self._workshop.delete_lab_inventory_dir(clean_lab)
        return {"ok": True, "lab_name": clean_lab, "path": rel_dir, "removed": removed}

    async def create_lxc(
        self,
        name: str,
        ostemplate: str,
        *,
        newid: int | None = None,
        node: str = "",
        rootfs_storage: str = "local-lvm",
        disk_gb: int = 8,
        cores: int = 2,
        memory_mb: int = 1024,
        swap_mb: int = 512,
        bridge: str = "vmbr0",
        ip: str = "dhcp",
        gateway: str = "",
        vlan_tag: int | None = None,
        unprivileged: bool = True,
        nesting: bool = True,
        ssh_public_keys: str = "",
        password: str = "",
        auto_ssh_key: bool = True,
        start: bool = True,
        wait_seconds: float = 20.0,
    ) -> dict[str, Any]:
        """Create an isolated LXC container directly from a Proxmox vztmpl without VM templates."""
        clean_ostpl = ostemplate.strip()
        if not _OSTEMPLATE_RE.fullmatch(clean_ostpl):
            raise ValueError(
                "Invalid ostemplate; expected '<storage>:vztmpl/<filename>' (e.g. "
                "'local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst')."
            )
        clean_rootfs_storage = rootfs_storage.strip()
        if not _STORAGE_RE.fullmatch(clean_rootfs_storage):
            raise ValueError(f"Invalid rootfs_storage: {rootfs_storage!r}")

        net0 = self._build_lxc_net0(
            bridge=bridge,
            ip=ip,
            gateway=gateway,
            vlan_tag=vlan_tag,
        )

        resources = await self._request("GET", "/cluster/resources") or []
        chosen_id = self._choose_lab_vmid(resources, newid=newid)
        target_node = self._pick_online_node(resources, explicit=node)
        hostname = _sanitize_guest_name(name, self._settings.pve_lab_pool)

        bounded_disk = max(1, min(int(disk_gb), 200))
        payload: dict[str, Any] = {
            "vmid": str(chosen_id),
            "ostemplate": clean_ostpl,
            "pool": self._settings.pve_lab_pool.strip(),
            "hostname": hostname,
            "cores": str(max(1, min(int(cores), 16))),
            "memory": str(max(128, min(int(memory_mb), 65536))),
            "swap": str(max(0, min(int(swap_mb), 16384))),
            "rootfs": f"{clean_rootfs_storage}:{bounded_disk}",
            "net0": net0,
            "unprivileged": "1" if unprivileged else "0",
            "start": "1" if start else "0",
        }
        if nesting:
            payload["features"] = "nesting=1"
        ssh_key_source = ""
        if ssh_public_keys.strip():
            access_method = "ssh_public_keys"
            payload["ssh-public-keys"] = ssh_public_keys.strip()
        elif password.strip():
            access_method = "provided_password"
            payload["password"] = password.strip()
        elif self._settings.pve_lab_ssh_public_key.strip():
            access_method = "configured_ssh_public_key"
            payload["ssh-public-keys"] = self._settings.pve_lab_ssh_public_key.strip()
        elif auto_ssh_key:
            try:
                _, pub_key = self._workshop.ensure_lab_ssh_key()
                access_method = "neo_lab_ed25519"
                ssh_key_source = "neo_lab_ed25519"
                payload["ssh-public-keys"] = pub_key
            except RuntimeError:
                access_method = "generated_password"
                payload["password"] = secrets.token_urlsafe(18)
        else:
            access_method = "generated_password"
            payload["password"] = secrets.token_urlsafe(18)

        upid = await self._request(
            "POST", f"/nodes/{quote(target_node, safe='')}/lxc", data=payload
        )
        await self.wait_task(target_node, str(upid or ""), timeout_seconds=120.0)

        runtime = (
            await self._wait_guest_ready(chosen_id, wait_seconds=wait_seconds)
            if start
            else {"status": "stopped", "ipv4": [], "ip_ready": False}
        )
        result: dict[str, Any] = {
            "ok": True,
            "vmid": chosen_id,
            "type": "lxc",
            "name": hostname,
            "node": target_node,
            "pool": self._settings.pve_lab_pool,
            "ostemplate": clean_ostpl,
            "access_method_requested": access_method,
            "access_verified": False,
            "started": start,
            "status": runtime["status"],
            "ipv4": runtime["ipv4"],
            "ip_ready": runtime["ip_ready"],
        }
        if ssh_key_source:
            result["ssh_key_source"] = ssh_key_source
            result["note"] = (
                "Public key neo_lab_ed25519 injected; verify sshd is installed/running on guest "
                "(debian-12-standard LXC templates may not preinstall openssh-server)."
            )
        return result

    async def provision_stack(
        self,
        *,
        lab_name: str,
        nodes: list[dict[str, Any]],
        start: bool = True,
    ) -> dict[str, Any]:
        """Provision multiple lab guests (clone or template-free LXC) and export inventory."""
        if not nodes:
            raise ValueError("Stack provisioning requires at least one node specification.")
        created: list[dict[str, Any]] = []
        for idx, spec in enumerate(nodes, start=1):
            node_name = str(spec.get("name") or f"{lab_name}-{idx}")
            guest_slug = (
                node_name if node_name.startswith(lab_name) else f"{lab_name}-{node_name}"
            )
            if spec.get("ostemplate"):
                st_target = str(spec.get("storage", spec.get("rootfs_storage", "local-lvm")))
                res = await self.create_lxc(
                    name=guest_slug,
                    ostemplate=str(spec["ostemplate"]),
                    newid=spec.get("newid"),
                    node=str(spec.get("target_node", spec.get("node", ""))),
                    rootfs_storage=st_target,
                    disk_gb=int(spec.get("disk_gb", 8)),
                    cores=int(spec.get("cores", 2)),
                    memory_mb=int(spec.get("memory_mb", 1024)),
                    bridge=str(spec.get("bridge", "vmbr0")),
                    ip=str(spec.get("ip", "dhcp")),
                    gateway=str(spec.get("gateway", "")),
                    vlan_tag=spec.get("vlan_tag"),
                    ssh_public_keys=str(spec.get("ssh_public_keys", "")),
                    password=str(spec.get("password", "")),
                    auto_ssh_key=bool(spec.get("auto_ssh_key", True)),
                    start=start,
                )
            elif spec.get("source_vmid") is not None:
                res = await self.clone_template(
                    source_vmid=int(spec["source_vmid"]),
                    name=guest_slug,
                    newid=spec.get("newid"),
                    target_node=str(spec.get("target_node", "")),
                    storage=str(spec.get("storage", "")),
                    full_clone=bool(spec.get("full_clone", False)),
                    cores=spec.get("cores"),
                    memory_mb=spec.get("memory_mb"),
                    ipconfig0=str(spec.get("ipconfig0", "")),
                    ciuser=str(spec.get("ciuser", "")),
                    start=start,
                )
            else:
                raise ValueError(
                    f"Node {idx} must specify 'source_vmid' (clone) or 'ostemplate' (create_lxc)."
                )
            created.append(res)

        inv = await self.export_ansible_inventory(
            lab_name, vmids=[guest["vmid"] for guest in created], require_ready=start,
        )
        return {"ok": inv["ok"], "lab_name": lab_name, "created": created, "inventory": inv}
