"""Isolated Proxmox VE Lab Orchestrator (Pool- and VMID-confined QEMU/LXC lifecycle)."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import secrets
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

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
_IMPORT_VOL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*:import/[a-zA-Z0-9._-]+$")
_TPL_FILE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]+$")
_MAC_RE = re.compile(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")
_DISK_NAME_RE = re.compile(r"^(?:rootfs|scsi\d+|virtio\d+|sata\d+|ide\d+|efidisk\d+|mp\d+)$")
_SSH_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_PRIMARY_QEMU_DISKS: tuple[str, ...] = ("scsi0", "virtio0", "sata0", "ide0")
_MAX_SSH_OUTPUT_CHARS = 24000
_POWER_ACTIONS: frozenset[str] = frozenset({"start", "shutdown", "stop", "reboot"})
logger = logging.getLogger(__name__)

_CLOUD_IMAGE_CATALOG: dict[str, dict[str, str]] = {
    "debian12": {
        "label": "Debian 12 (Bookworm GenericCloud)",
        "url": (
            "https://cloud.debian.org/images/cloud/bookworm/latest/"
            "debian-12-genericcloud-amd64.qcow2"
        ),
        "filename": "debian-12-genericcloud-amd64.qcow2",
        "ciuser": "debian",
    },
    "debian13": {
        "label": "Debian 13 (Trixie GenericCloud)",
        "url": (
            "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2"
        ),
        "filename": "debian-13-genericcloud-amd64.qcow2",
        "ciuser": "debian",
    },
    "ubuntu24": {
        "label": "Ubuntu 24.04 LTS (Noble Cloud)",
        "url": "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img",
        "filename": "ubuntu-24.04-server-cloudimg-amd64.qcow2",
        "ciuser": "ubuntu",
    },
    "ubuntu22": {
        "label": "Ubuntu 22.04 LTS (Jammy Cloud)",
        "url": "https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img",
        "filename": "ubuntu-22.04-server-cloudimg-amd64.qcow2",
        "ciuser": "ubuntu",
    },
    "rocky9": {
        "label": "Rocky Linux 9 (GenericCloud)",
        "url": (
            "https://dl.rockylinux.org/pub/rocky/9/images/x86_64/"
            "Rocky-9-GenericCloud-Base.latest.x86_64.qcow2"
        ),
        "filename": "rocky-9-genericcloud-amd64.qcow2",
        "ciuser": "rocky",
    },
    "almalinux9": {
        "label": "AlmaLinux 9 (GenericCloud)",
        "url": (
            "https://repo.almalinux.org/almalinux/9/cloud/x86_64/images/"
            "AlmaLinux-9-GenericCloud-latest.x86_64.qcow2"
        ),
        "filename": "almalinux-9-genericcloud-amd64.qcow2",
        "ciuser": "almalinux",
    },
}

_DISTRO_ALIASES: dict[str, str] = {
    "debian": "debian12",
    "debian-12": "debian12",
    "bookworm": "debian12",
    "debian-13": "debian13",
    "trixie": "debian13",
    "ubuntu": "ubuntu24",
    "ubuntu-24": "ubuntu24",
    "ubuntu24.04": "ubuntu24",
    "noble": "ubuntu24",
    "ubuntu-22": "ubuntu22",
    "ubuntu22.04": "ubuntu22",
    "jammy": "ubuntu22",
    "rocky": "rocky9",
    "rocky-9": "rocky9",
    "rockylinux9": "rocky9",
    "alma": "almalinux9",
    "alma9": "almalinux9",
    "almalinux": "almalinux9",
}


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
            raw_interfaces.get("result") if isinstance(raw_interfaces, dict) else raw_interfaces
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
        opnsense_client: httpx.AsyncClient | None = None,
        ssh_runner: Callable[[list[str], bytes, float], Awaitable[tuple[int, str, str]]]
        | None = None,
        task_poll_interval: float = 1.0,
    ) -> None:
        self._settings = settings
        self._protocols = protocols
        self._workshop = workshop or WorkspaceWorkshop(settings)
        self._external_client = client
        self._opnsense_client = opnsense_client
        self._ssh_runner = ssh_runner
        self._poll_interval = max(0.01, float(task_poll_interval))

    def with_workshop(self, workshop: WorkspaceWorkshop) -> ProxmoxLabOrchestrator:
        return ProxmoxLabOrchestrator(
            self._settings,
            self._protocols,
            workshop=workshop,
            client=self._external_client,
            opnsense_client=self._opnsense_client,
            ssh_runner=self._ssh_runner,
            task_poll_interval=self._poll_interval,
        )

    def _base_api_url(self, *, audit: bool = False) -> str:
        raw = self._settings.pve_url.strip() if (audit and self._settings.pve_configured) else ""
        base = (raw or self._settings.effective_pve_lab_url).rstrip("/")
        if not base:
            raise RuntimeError(
                "Proxmox Lab URL is not configured (set NEO_PVE_URL or NEO_PVE_LAB_URL)."
            )
        if base.endswith("/api2/json"):
            return base
        return f"{base}/api2/json"

    def _auth_headers(self, *, audit: bool = False) -> dict[str, str]:
        if audit and self._settings.pve_configured:
            tid = self._settings.pve_token_id.strip()
            sec = self._settings.pve_token_secret.strip()
            return {"Authorization": f"PVEAPIToken={tid}={sec}"}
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
        audit: bool = False,
    ) -> Any:
        use_audit = bool(audit and self._settings.pve_configured)
        url = f"{self._base_api_url(audit=use_audit)}/{path.lstrip('/')}"
        headers = self._auth_headers(audit=use_audit)
        if self._external_client is not None:
            resp = await self._external_client.request(
                method, url, params=params, data=data, headers=headers
            )
            resp.raise_for_status()
            return (resp.json() or {}).get("data")

        verify = (
            self._settings.pve_verify_ssl
            if use_audit
            else self._settings.effective_pve_lab_verify_ssl
        )
        async with httpx.AsyncClient(
            verify=verify,
            timeout=self._settings.pve_lab_timeout_seconds,
        ) as client:
            resp = await client.request(method, url, params=params, data=data, headers=headers)
            resp.raise_for_status()
            return (resp.json() or {}).get("data")

    async def _find_cluster_guest(
        self, vmid: int
    ) -> tuple[str, str, str, str, str, dict[str, Any]]:
        """Locate any QEMU/LXC guest across the Proxmox cluster using read-only audit scope."""
        target_id = int(vmid)
        resources = await self._request("GET", "/cluster/resources", audit=True) or []
        for res in resources:
            if res.get("type") not in {"qemu", "lxc"}:
                continue
            try:
                rid = int(res.get("vmid") or 0)
            except (TypeError, ValueError):
                continue
            if rid != target_id:
                continue
            kind = str(res["type"])
            node = str(res.get("node") or "")
            if not node:
                raise RuntimeError(f"Proxmox did not report node for VMID {target_id}.")
            name = str(res.get("name") or f"vm-{target_id}")
            status = str(res.get("status") or "unknown")
            pool = str(res.get("pool") or "")
            return kind, node, name, status, pool, res
        raise LookupError(f"VMID {target_id} was not found in Proxmox cluster.")

    async def _require_manageable_guest(
        self, vmid: int, *, allow_managed: bool = False
    ) -> tuple[str, str, str, str]:
        """Verify guest is inside neo-lab, or opted into NEO_PVE_MANAGED_VMIDS."""
        target_id = int(vmid)
        if allow_managed and target_id in self._settings.managed_pve_vmid_set:
            lo = self._settings.pve_lab_vmid_min
            hi = self._settings.pve_lab_vmid_max
            if not (lo <= target_id <= hi):
                kind, node, name, status, _, entry = await self._find_cluster_guest(target_id)
                if entry.get("template"):
                    raise PermissionError(
                        f"VMID {target_id} is marked as a Proxmox template; refusing modification."
                    )
                return kind, node, name, status
        return await self._require_confined_guest(target_id)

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

    def _format_cluster_guest(
        self,
        res: dict[str, Any],
        pool_members: dict[int, dict[str, Any]],
    ) -> dict[str, Any]:
        vmid = int(res["vmid"])
        lo = self._settings.pve_lab_vmid_min
        hi = self._settings.pve_lab_vmid_max
        pool_name = str(res.get("pool") or "")
        if vmid in pool_members and lo <= vmid <= hi:
            scope = "lab"
            if not pool_name:
                pool_name = self._settings.pve_lab_pool
        elif vmid in self._settings.managed_pve_vmid_set:
            scope = "managed"
        else:
            scope = "production"
        maxmem = float(res.get("maxmem") or 0.0)
        used_mem = float(res.get("mem") or 0.0)
        maxdisk = float(res.get("maxdisk") or 0.0)
        used_disk = float(res.get("disk") or 0.0)
        return {
            "vmid": vmid,
            "type": str(res.get("type") or ""),
            "name": str(res.get("name") or f"vm-{vmid}"),
            "node": str(res.get("node") or ""),
            "pool": pool_name,
            "status": str(res.get("status") or "unknown"),
            "scope": scope,
            "cpu_pct": round(float(res.get("cpu") or 0.0) * 100.0, 1),
            "mem_used_gb": round(used_mem / (1024**3), 2) if maxmem else 0.0,
            "mem_max_gb": round(maxmem / (1024**3), 2) if maxmem else 0.0,
            "mem_used_pct": round((used_mem / maxmem) * 100.0, 1) if maxmem else 0.0,
            "disk_used_gb": round(used_disk / (1024**3), 2) if maxdisk else 0.0,
            "disk_max_gb": round(maxdisk / (1024**3), 2) if maxdisk else 0.0,
            "disk_used_pct": round((used_disk / maxdisk) * 100.0, 1) if maxdisk else 0.0,
            "uptime_seconds": int(res.get("uptime") or 0),
        }

    async def inspect_overview(self) -> dict[str, Any]:
        """List cluster nodes, storages, templates, ISOs, cluster guests, and lab guests."""
        resources = await self._request("GET", "/cluster/resources", audit=True) or []
        pool_members = await self._get_pool_members()

        nodes: list[dict[str, Any]] = []
        storages: list[dict[str, Any]] = []
        templates: list[dict[str, Any]] = []
        lab_guests: list[dict[str, Any]] = []
        cluster_guests: list[dict[str, Any]] = []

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
            elif rtype in {"qemu", "lxc"} and res.get("vmid") is not None:
                cluster_guests.append(self._format_cluster_guest(res, pool_members))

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
        cloud_img_list: list[dict[str, Any]] = []
        iso_list: list[dict[str, Any]] = []
        for st in storages:
            if st.get("status") != "available":
                continue
            st_node = str(st.get("node") or "")
            st_name = str(st.get("storage") or "")
            if not st_node or not st_name:
                continue
            supported = set(str(st.get("content", "")).split(","))
            for kind_name, bucket in (
                ("vztmpl", vztmpl_list),
                ("import", cloud_img_list),
                ("iso", iso_list),
            ):
                if kind_name not in supported:
                    continue
                try:
                    node_q = quote(st_node, safe="")
                    st_q = quote(st_name, safe="")
                    content_items = (
                        await self._request(
                            "GET",
                            f"/nodes/{node_q}/storage/{st_q}/content",
                            params={"content": kind_name},
                            audit=True,
                        )
                        or []
                    )
                    for item in content_items:
                        bucket.append(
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
            "cloud_images": sorted(cloud_img_list, key=lambda item: str(item["volid"])),
            "isos": sorted(iso_list, key=lambda item: str(item["volid"])),
            "lab_guests": lab_guests,
            "cluster_guests": sorted(cluster_guests, key=lambda g: g["vmid"]),
        }

    async def list_cluster_guests(
        self,
        *,
        search: str = "",
        status: str = "",
        scope: str = "",
    ) -> dict[str, Any]:
        """List all QEMU/LXC guests across the cluster (100..9999) in read-only audit scope."""
        resources = await self._request("GET", "/cluster/resources", audit=True) or []
        pool_members = await self._get_pool_members()
        term = search.strip().lower()
        want_status = status.strip().lower()
        want_scope = scope.strip().lower()
        if want_scope in {"all", ""}:
            want_scope = ""
        guests: list[dict[str, Any]] = []
        for res in resources:
            if res.get("type") not in {"qemu", "lxc"} or res.get("template"):
                continue
            if res.get("vmid") is None:
                continue
            item = self._format_cluster_guest(res, pool_members)
            if want_status and item["status"].lower() != want_status:
                continue
            if want_scope and item["scope"] != want_scope:
                continue
            if term and term not in item["name"].lower() and term != str(item["vmid"]):
                continue
            guests.append(item)
        guests.sort(key=lambda g: g["vmid"])
        return {
            "ok": True,
            "pool": self._settings.pve_lab_pool,
            "vmid_range": f"{self._settings.pve_lab_vmid_min}..{self._settings.pve_lab_vmid_max}",
            "count": len(guests),
            "guests": guests,
        }

    async def get_guest_detail(self, vmid: int) -> dict[str, Any]:
        """Inspect disks, hardware/compute resources, snapshots, and IPs of any cluster VM/LXC."""
        kind, node, name, status, pool, entry = await self._find_cluster_guest(int(vmid))
        pool_members = await self._get_pool_members()
        formatted = self._format_cluster_guest(entry, pool_members)
        node_q = quote(node, safe="")
        try:
            cur = (
                await self._request(
                    "GET",
                    f"/nodes/{node_q}/{kind}/{int(vmid)}/status/current",
                    audit=True,
                )
                or {}
            )
        except Exception:
            cur = {}
        try:
            cfg = (
                await self._request(
                    "GET",
                    f"/nodes/{node_q}/{kind}/{int(vmid)}/config",
                    audit=True,
                )
                or {}
            )
        except Exception:
            cfg = {}
        try:
            raw_snaps = (
                await self._request(
                    "GET",
                    f"/nodes/{node_q}/{kind}/{int(vmid)}/snapshot",
                    audit=True,
                )
                or []
            )
        except Exception:
            raw_snaps = []

        disks = {str(k): str(v) for k, v in sorted(cfg.items()) if _DISK_NAME_RE.fullmatch(str(k))}
        networks = {
            str(k): str(v) for k, v in sorted(cfg.items()) if re.fullmatch(r"net\d+", str(k))
        }
        snapshots = [
            {
                "name": s.get("name"),
                "description": s.get("description", ""),
                "snaptime": s.get("snaptime"),
            }
            for s in raw_snaps
            if s.get("name") != "current"
        ]
        ipv4: list[str] = []
        if (cur.get("status") or status) == "running":
            iface_path = (
                f"/nodes/{node_q}/qemu/{int(vmid)}/agent/network-get-interfaces"
                if kind == "qemu"
                else f"/nodes/{node_q}/lxc/{int(vmid)}/interfaces"
            )
            try:
                ipv4 = _extract_ipv4_list(await self._request("GET", iface_path, audit=True), kind)
            except Exception:
                ipv4 = []

        return {
            "ok": True,
            "vmid": int(vmid),
            "name": str(cur.get("name") or name),
            "type": kind,
            "node": node,
            "pool": formatted["pool"] or pool,
            "scope": formatted["scope"],
            "template": bool(entry.get("template") or cfg.get("template")),
            "status": str(cur.get("status") or status),
            "cores": cfg.get("cores"),
            "sockets": cfg.get("sockets"),
            "memory_mb": cfg.get("memory"),
            "onboot": bool(cfg.get("onboot", 0)),
            "ostype": cfg.get("ostype"),
            "tags": cfg.get("tags", ""),
            "description": str(cfg.get("description") or "")[:300],
            "cpu_pct": formatted["cpu_pct"],
            "mem_used_gb": formatted["mem_used_gb"],
            "mem_max_gb": formatted["mem_max_gb"],
            "disk_used_gb": formatted["disk_used_gb"],
            "disk_max_gb": formatted["disk_max_gb"],
            "disk_used_pct": formatted["disk_used_pct"],
            "uptime_seconds": int(cur.get("uptime") or formatted["uptime_seconds"]),
            "disks": disks,
            "networks": networks,
            "ipv4": ipv4,
            "snapshots": snapshots,
        }

    def _choose_lab_vmid(self, resources: list[dict[str, Any]], newid: int | None = None) -> int:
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

    def _resolve_lab_ssh_key(
        self,
        ssh_public_keys: str = "",
        *,
        auto_ssh_key: bool = True,
    ) -> tuple[str, str]:
        """Return (public_key, source_label) from override, env config, or neo_lab_ed25519."""
        if ssh_public_keys.strip():
            return ssh_public_keys.strip(), "ssh_public_keys"
        if self._settings.pve_lab_ssh_public_key.strip():
            return self._settings.pve_lab_ssh_public_key.strip(), "configured_ssh_public_key"
        if auto_ssh_key:
            try:
                _, pub_key = self._workshop.ensure_lab_ssh_key()
                return pub_key, "neo_lab_ed25519"
            except RuntimeError:
                return "", ""
        return "", ""

    @staticmethod
    def _normalize_distro(distro: str) -> str:
        raw = distro.strip().lower()
        return _DISTRO_ALIASES.get(raw, raw)

    @staticmethod
    def _normalize_import_filename(raw_name: str) -> str:
        cleaned = raw_name.strip().rsplit("/", 1)[-1]
        if cleaned.endswith(".img"):
            cleaned = cleaned[:-4] + ".qcow2"
        if not _TPL_FILE_RE.fullmatch(cleaned) or not cleaned.endswith((".qcow2", ".raw", ".vmdk")):
            raise ValueError(
                f"Invalid Cloud-Init image filename {raw_name!r}; must end with .qcow2/.raw/.vmdk."
            )
        return cleaned

    async def list_cloud_images(self, *, search: str = "") -> dict[str, Any]:
        """List curated official Cloud-Init OS images plus downloaded local:import volumes."""
        term = search.strip().lower()
        catalog = []
        for key, meta in _CLOUD_IMAGE_CATALOG.items():
            hay = f"{key} {meta['label']} {meta['filename']}".lower()
            if term and term not in hay:
                continue
            catalog.append({"distro": key, **meta})
        overview = await self.inspect_overview()
        return {
            "ok": True,
            "catalog": catalog,
            "downloaded": overview.get("cloud_images", []),
            "opnsense_ip_fallback": self._settings.opnsense_configured,
        }

    async def download_cloud_image(
        self,
        *,
        distro: str = "",
        url: str = "",
        filename: str = "",
        storage: str = "local",
        node: str = "",
    ) -> dict[str, Any]:
        """Download an official HTTPS Cloud Image into Proxmox storage (content=import)."""
        clean_storage = storage.strip() or "local"
        if not _STORAGE_RE.fullmatch(clean_storage):
            raise ValueError(f"Invalid storage name: {storage!r}")

        canonical = self._normalize_distro(distro) if distro.strip() else ""
        ciuser_default = ""
        if canonical:
            spec = _CLOUD_IMAGE_CATALOG.get(canonical)
            if spec is None:
                supported = ", ".join(sorted(_CLOUD_IMAGE_CATALOG))
                raise ValueError(f"Unknown cloud distro {distro!r}; supported: {supported}.")
            target_url = spec["url"]
            target_file = self._normalize_import_filename(filename or spec["filename"])
            ciuser_default = spec["ciuser"]
        elif url.strip():
            target_url = url.strip()
            if not target_url.startswith("https://"):
                raise ValueError("Cloud image URL must use https://.")
            if any(ch.isspace() for ch in target_url):
                raise ValueError("Cloud image URL must not contain whitespace.")
            inferred = target_url.rsplit("/", 1)[-1]
            target_file = self._normalize_import_filename(filename or inferred)
        else:
            raise ValueError("Specify a cloud distro (e.g. 'ubuntu24', 'rocky9') or https:// url.")

        resources = await self._request("GET", "/cluster/resources") or []
        target_node = self._pick_online_node(resources, explicit=node)
        upid = await self._request(
            "POST",
            f"/nodes/{quote(target_node, safe='')}/storage/{quote(clean_storage, safe='')}"
            "/download-url",
            data={
                "content": "import",
                "url": target_url,
                "filename": target_file,
            },
        )
        await self.wait_task(target_node, str(upid or ""), timeout_seconds=300.0)
        return {
            "ok": True,
            "node": target_node,
            "storage": clean_storage,
            "distro": canonical or "custom",
            "filename": target_file,
            "volid": f"{clean_storage}:import/{target_file}",
            "ciuser_default": ciuser_default,
        }

    async def _lookup_opnsense_ipv4(
        self, macs: list[str], guest_name: str
    ) -> tuple[list[str], str, str]:
        """Fallback IP discovery via OPNsense ARP table and DHCPv4 leases."""
        if not self._settings.opnsense_configured:
            return [], "", ""
        mac_set = {m.lower() for m in macs if m}
        name_lower = guest_name.strip().lower()
        base = self._settings.opnsense_url.rstrip("/")
        auth = (self._settings.opnsense_api_key.strip(), self._settings.opnsense_api_secret.strip())

        async def _query(client: httpx.AsyncClient) -> tuple[list[str], str, str]:
            errors: list[str] = []
            arp_resp = await client.get(f"{base}/api/diagnostics/interface/get_arp", auth=auth)
            if arp_resp.is_success:
                rows = arp_resp.json()
                if isinstance(rows, list):
                    found: list[str] = []
                    for row in rows:
                        if row.get("expired"):
                            continue
                        mac = str(row.get("mac") or "").lower()
                        ip = str(row.get("ip") or "").strip()
                        if mac and mac in mac_set and ip:
                            found.append(ip)
                    if found:
                        return list(dict.fromkeys(found)), "opnsense_arp", ""
            else:
                errors.append(f"get_arp HTTP {arp_resp.status_code}")

            lease_resp = await client.post(
                f"{base}/api/dhcpv4/leases/searchLease",
                json={},
                auth=auth,
            )
            if lease_resp.is_success:
                rows = (lease_resp.json() or {}).get("rows") or []
                found = []
                for row in rows:
                    mac = str(row.get("mac") or "").lower()
                    host = str(row.get("client-hostname") or row.get("hostname") or "").lower()
                    ip = str(row.get("address") or "").strip()
                    if ip and ((mac and mac in mac_set) or (name_lower and host == name_lower)):
                        found.append(ip)
                if found:
                    return list(dict.fromkeys(found)), "opnsense_dhcp", ""
            else:
                errors.append(f"searchLease HTTP {lease_resp.status_code}")
            return [], "", "; ".join(errors)

        try:
            if self._opnsense_client is not None:
                return await _query(self._opnsense_client)
            async with httpx.AsyncClient(
                verify=self._settings.opnsense_verify_ssl,
                timeout=8.0,
            ) as client:
                return await _query(client)
        except Exception as exc:
            logger.warning("OPNsense IP lookup failed: %s", exc)
            return [], "", str(exc)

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
            raw_err = str(exc)
            ips = []
        else:
            raw_err = ""

        if ips:
            return {
                "ok": True,
                "vmid": int(vmid),
                "name": name,
                "status": status,
                "ipv4": ips,
                "ip_source": "proxmox",
            }

        opn_err = ""
        if self._settings.opnsense_configured:
            try:
                cfg = await self._request("GET", f"/nodes/{node_q}/{kind}/{int(vmid)}/config") or {}
            except Exception as exc:
                cfg = {}
                opn_err = f"pve_config: {exc}"
            macs: list[str] = []
            for key, val in cfg.items():
                if str(key).startswith("net"):
                    m = _MAC_RE.search(str(val))
                    if m:
                        macs.append(m.group(1).lower())
            opn_ips, source, lookup_err = await self._lookup_opnsense_ipv4(macs, name)
            if opn_ips:
                return {
                    "ok": True,
                    "vmid": int(vmid),
                    "name": name,
                    "status": status,
                    "ipv4": opn_ips,
                    "ip_source": source,
                }
            if lookup_err:
                opn_err = lookup_err

        res: dict[str, Any] = {
            "ok": True,
            "vmid": int(vmid),
            "name": name,
            "status": status,
            "ipv4": [],
            "opnsense_configured": self._settings.opnsense_configured,
        }
        if opn_err:
            res["opnsense_error"] = opn_err
        if raw_err:
            res["note"] = f"Interfaces unavailable yet ({raw_err})"
        elif not self._settings.opnsense_configured:
            res["note"] = (
                "No IP reported by Proxmox guest agent; OPNsense fallback is not configured."
            )
        return res

    async def list_snapshots(self, vmid: int) -> dict[str, Any]:
        """List snapshots on a cluster guest using read-only audit access."""
        kind, node, name, _, _, _ = await self._find_cluster_guest(int(vmid))
        raw = await self._request(
            "GET", f"/nodes/{quote(node, safe='')}/{kind}/{int(vmid)}/snapshot", audit=True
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
        ssh_public_keys: str = "",
        auto_ssh_key: bool = True,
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
        ssh_key_source = ""
        if kind == "qemu":
            pub_key, ssh_key_source = self._resolve_lab_ssh_key(
                ssh_public_keys, auto_ssh_key=auto_ssh_key
            )
            if pub_key:
                cfg_updates["sshkeys"] = quote(pub_key, safe="")
        if kind == "lxc" and (
            bridge.strip()
            or ip.strip()
            or gateway.strip()
            or vlan_tag is not None
            or self._settings.pve_lab_vlan_tag is not None
        ):
            cfg_updates["net0"] = self._build_lxc_net0(
                bridge=bridge.strip() or self._settings.pve_lab_bridge.strip() or "vmbr0",
                ip=ip.strip() or "dhcp",
                gateway=gateway,
                vlan_tag=self._settings.pve_lab_vlan_tag if vlan_tag is None else vlan_tag,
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
            "ssh_key_source": ssh_key_source,
            "access_verified": False,
            "started": start,
            "status": runtime["status"],
            "ipv4": runtime["ipv4"],
            "ip_ready": runtime["ip_ready"],
        }

    async def convert_to_template(self, vmid: int, *, confirmed: bool = False) -> dict[str, Any]:
        """Convert a confined neo-lab guest into a reusable Proxmox template."""
        if not confirmed:
            return {
                "ok": False,
                "requires_confirmation": True,
                "action": "convert_template",
                "vmid": int(vmid),
                "message": (
                    f"Converting VMID {int(vmid)} into an immutable template requires "
                    "explicit confirmed=true."
                ),
            }
        kind, node, name, status = await self._require_confined_guest(vmid)
        node_q = quote(node, safe="")
        if status == "unknown":
            cur = await self._request("GET", f"/nodes/{node_q}/{kind}/{int(vmid)}/status/current")
            status = str((cur or {}).get("status") or status)
        if status == "running":
            stop_upid = await self._request(
                "POST", f"/nodes/{node_q}/{kind}/{int(vmid)}/status/stop"
            )
            await self.wait_task(node, str(stop_upid or ""))
        tpl_upid = await self._request("POST", f"/nodes/{node_q}/{kind}/{int(vmid)}/template")
        await self.wait_task(node, str(tpl_upid or ""))
        return {"ok": True, "template_vmid": int(vmid), "name": name, "type": kind, "node": node}

    async def power_action(self, vmid: int, action: str) -> dict[str, Any]:
        """Run start, shutdown, stop, or reboot on a confined lab or opted-in guest."""
        act = action.strip().lower()
        if act not in _POWER_ACTIONS:
            raise ValueError(f"Unsupported power action {action!r}.")
        kind, node, name, _ = await self._require_manageable_guest(vmid, allow_managed=True)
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
        """Create a point-in-time snapshot on a confined lab or opted-in guest."""
        clean_snap = snap_name.strip()
        if not _SNAP_NAME_RE.fullmatch(clean_snap):
            raise ValueError(
                "Snapshot name must start with a letter and use 2-40 [a-zA-Z0-9_-] characters."
            )
        kind, node, name, _ = await self._require_manageable_guest(vmid, allow_managed=True)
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
        """Roll back a confined lab or opted-in guest to a named snapshot."""
        clean_snap = snap_name.strip()
        if not _SNAP_NAME_RE.fullmatch(clean_snap):
            raise ValueError("Invalid snapshot name.")
        kind, node, name, _ = await self._require_manageable_guest(vmid, allow_managed=True)
        upid = await self._request(
            "POST",
            f"/nodes/{quote(node, safe='')}/{kind}/{int(vmid)}/snapshot/"
            f"{quote(clean_snap, safe='')}/rollback",
        )
        await self.wait_task(node, str(upid or ""))
        return {"ok": True, "vmid": int(vmid), "name": name, "rolled_back_to": clean_snap}

    async def delete_snapshot(
        self, vmid: int, snap_name: str, *, confirmed: bool = False
    ) -> dict[str, Any]:
        """Delete a named snapshot on a confined lab or opted-in guest."""
        if not confirmed:
            return {
                "ok": False,
                "requires_confirmation": True,
                "action": "delete_snapshot",
                "vmid": int(vmid),
                "message": "Deleting a Proxmox snapshot requires explicit confirmed=true.",
            }
        clean_snap = snap_name.strip()
        if not _SNAP_NAME_RE.fullmatch(clean_snap):
            raise ValueError("Invalid snapshot name.")
        kind, node, name, _ = await self._require_manageable_guest(vmid, allow_managed=True)
        node_q = quote(node, safe="")
        snap_q = quote(clean_snap, safe="")
        upid = await self._request(
            "DELETE",
            f"/nodes/{node_q}/{kind}/{int(vmid)}/snapshot/{snap_q}",
        )
        if upid:
            await self.wait_task(node, str(upid))
        return {"ok": True, "vmid": int(vmid), "name": name, "deleted_snapshot": clean_snap}

    async def resize_disk(
        self,
        vmid: int,
        add_gb: int,
        *,
        disk: str = "",
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Grow a QEMU/LXC disk by +add_gb GiB (1..100, never shrinks) with config readback."""
        if not confirmed:
            return {
                "ok": False,
                "requires_confirmation": True,
                "action": "resize_disk",
                "vmid": int(vmid),
                "message": "Enlarging a Proxmox disk requires explicit confirmed=true.",
            }
        add_val = int(add_gb)
        if not 1 <= add_val <= 100:
            raise ValueError("add_gb must be an integer between 1 and 100.")
        kind, node, name, _ = await self._require_manageable_guest(vmid, allow_managed=True)
        node_q = quote(node, safe="")
        cfg = (
            await self._request("GET", f"/nodes/{node_q}/{kind}/{int(vmid)}/config", audit=True)
            or {}
        )
        if cfg.get("template"):
            raise PermissionError(f"VMID {int(vmid)} is a template; refusing disk resize.")
        clean_disk = disk.strip()
        if clean_disk:
            if not _DISK_NAME_RE.fullmatch(clean_disk):
                raise ValueError(f"Unsupported Proxmox disk identifier: {disk!r}")
            if clean_disk not in cfg:
                raise ValueError(f"Disk {clean_disk!r} is not attached to VMID {int(vmid)}.")
        elif kind == "lxc" and "rootfs" in cfg:
            clean_disk = "rootfs"
        else:
            clean_disk = next((cand for cand in _PRIMARY_QEMU_DISKS if cand in cfg), "")
            if not clean_disk:
                raise ValueError(f"No primary disk found in config for VMID {int(vmid)}.")
        previous_spec = str(cfg.get(clean_disk) or "")
        upid = await self._request(
            "PUT",
            f"/nodes/{node_q}/{kind}/{int(vmid)}/resize",
            data={"disk": clean_disk, "size": f"+{add_val}G"},
        )
        if isinstance(upid, str) and upid.startswith("UPID:"):
            await self.wait_task(node, upid)
        after = (
            await self._request("GET", f"/nodes/{node_q}/{kind}/{int(vmid)}/config", audit=True)
            or {}
        )
        return {
            "ok": True,
            "vmid": int(vmid),
            "name": name,
            "type": kind,
            "disk": clean_disk,
            "added_gb": add_val,
            "previous_spec": previous_spec,
            "new_spec": str(after.get(clean_disk) or previous_spec),
        }

    async def update_resources(
        self,
        vmid: int,
        *,
        cores: int | None = None,
        memory_mb: int | None = None,
        onboot: bool | None = None,
        description: str | None = None,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Update CPU cores, RAM, onboot flag, or description on a confined lab/opted-in guest."""
        if not confirmed:
            return {
                "ok": False,
                "requires_confirmation": True,
                "action": "update_resources",
                "vmid": int(vmid),
                "message": "Modifying guest compute resources requires explicit confirmed=true.",
            }
        payload: dict[str, Any] = {}
        if cores is not None:
            c = int(cores)
            if not 1 <= c <= 32:
                raise ValueError("cores must be between 1 and 32.")
            payload["cores"] = c
        if memory_mb is not None:
            m = int(memory_mb)
            if not 128 <= m <= 131072:
                raise ValueError("memory_mb must be between 128 and 131072.")
            payload["memory"] = m
        if onboot is not None:
            payload["onboot"] = 1 if onboot else 0
        if description is not None:
            payload["description"] = description.strip()[:512]
        if not payload:
            raise ValueError(
                "Provide at least one resource option "
                "(`cores`, `memory_mb`, `onboot`, `description`)."
            )
        kind, node, name, _ = await self._require_manageable_guest(vmid, allow_managed=True)
        node_q = quote(node, safe="")
        upid = await self._request(
            "PUT",
            f"/nodes/{node_q}/{kind}/{int(vmid)}/config",
            data=payload,
        )
        if isinstance(upid, str) and upid.startswith("UPID:"):
            await self.wait_task(node, upid)
        after = (
            await self._request("GET", f"/nodes/{node_q}/{kind}/{int(vmid)}/config", audit=True)
            or {}
        )
        return {
            "ok": True,
            "vmid": int(vmid),
            "name": name,
            "type": kind,
            "cores": after.get("cores"),
            "memory_mb": after.get("memory"),
            "onboot": bool(after.get("onboot", 0)),
        }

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
        known_ips: list[str] = []
        if status == "running":
            try:
                known_ips = (await self.get_guest_interfaces(int(vmid))).get("ipv4") or []
            except Exception:
                known_ips = []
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
        if known_ips:
            self._forget_known_host_ips(known_ips)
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
                skipped.append({"vmid": vmid, "reason": "Protected Proxmox template"})
                continue
            if vmid < lo or vmid > hi:
                skipped.append({"vmid": vmid, "reason": f"Outside allowed VMID range {lo}..{hi}"})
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
        self,
        lab_name: str = "current",
        *,
        vmids: list[int] | None = None,
        wait_seconds: float = 60,
        require_ready: bool = True,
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
                return {
                    "ok": False,
                    "status": "pending",
                    "pending": pending,
                    "lab_name": clean_lab,
                    "vmids": selected,
                    "inventory_written": False,
                }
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

    def delete_ansible_inventory(self, lab_name: str, *, confirmed: bool = False) -> dict[str, Any]:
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
        bridge: str = "",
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
            bridge=bridge.strip() or self._settings.pve_lab_bridge.strip() or "vmbr0",
            ip=ip,
            gateway=gateway,
            vlan_tag=self._settings.pve_lab_vlan_tag if vlan_tag is None else vlan_tag,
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

    async def create_cloud_vm(
        self,
        name: str,
        *,
        distro: str = "",
        import_from: str = "",
        import_storage: str = "local",
        newid: int | None = None,
        node: str = "",
        storage: str = "local-lvm",
        disk_gb: int = 12,
        cores: int = 2,
        memory_mb: int = 2048,
        bridge: str = "",
        vlan_tag: int | None = None,
        ipconfig0: str = "ip=dhcp",
        ciuser: str = "",
        ssh_public_keys: str = "",
        password: str = "",
        auto_ssh_key: bool = True,
        as_template: bool = False,
        start: bool = True,
        wait_seconds: float = 40.0,
    ) -> dict[str, Any]:
        """Create a QEMU Cloud-Init VM directly from an official cloud image in neo-lab."""
        clean_storage = storage.strip() or "local-lvm"
        if not _STORAGE_RE.fullmatch(clean_storage):
            raise ValueError(f"Invalid VM disk storage: {storage!r}")
        clean_bridge = bridge.strip() or self._settings.pve_lab_bridge.strip() or "vmbr0"
        if not _STORAGE_RE.fullmatch(clean_bridge):
            raise ValueError(f"Invalid network bridge name: {bridge!r}")

        canonical = self._normalize_distro(distro) if distro.strip() else ""
        spec = _CLOUD_IMAGE_CATALOG.get(canonical) if canonical else None
        if canonical and spec is None:
            supported = ", ".join(sorted(_CLOUD_IMAGE_CATALOG))
            raise ValueError(f"Unknown cloud distro {distro!r}; supported: {supported}.")

        resources = await self._request("GET", "/cluster/resources") or []
        target_node = self._pick_online_node(resources, explicit=node)
        node_q = quote(target_node, safe="")

        resolved_import = import_from.strip()
        if not resolved_import:
            if spec is None:
                raise ValueError(
                    "Specify either import_from ('local:import/<file>.qcow2') or distro."
                )
            st_import = import_storage.strip() or "local"
            existing = (
                await self._request(
                    "GET",
                    f"/nodes/{node_q}/storage/{quote(st_import, safe='')}/content",
                    params={"content": "import"},
                )
                or []
            )
            wanted_vol = f"{st_import}:import/{spec['filename']}"
            if any(item.get("volid") == wanted_vol for item in existing):
                resolved_import = wanted_vol
            else:
                dl = await self.download_cloud_image(
                    distro=canonical, storage=st_import, node=target_node
                )
                resolved_import = dl["volid"]

        if not _IMPORT_VOL_RE.fullmatch(resolved_import):
            raise ValueError(
                "import_from must use Proxmox storage volume format '<storage>:import/<file>'."
            )

        chosen_id = self._choose_lab_vmid(resources, newid=newid)
        vm_name = _sanitize_guest_name(name, self._settings.pve_lab_pool)
        effective_user = ciuser.strip() or (spec["ciuser"] if spec else "debian")
        effective_ipcfg = ipconfig0.strip() or "ip=dhcp"

        effective_vlan = self._settings.pve_lab_vlan_tag if vlan_tag is None else vlan_tag
        net0 = f"model=virtio,bridge={clean_bridge}"
        if effective_vlan is not None:
            tag_val = int(effective_vlan)
            if tag_val < 1 or tag_val > 4094:
                raise ValueError("vlan_tag must be between 1 and 4094.")
            net0 += f",tag={tag_val}"

        payload: dict[str, Any] = {
            "vmid": str(chosen_id),
            "name": vm_name,
            "pool": self._settings.pve_lab_pool.strip(),
            "ostype": "l26",
            "cpu": "x86-64-v2-AES",
            "cores": str(max(1, min(int(cores), 16))),
            "memory": str(max(256, min(int(memory_mb), 65536))),
            "agent": "enabled=1",
            "scsihw": "virtio-scsi-single",
            "scsi0": f"{clean_storage}:0,import-from={resolved_import},discard=on",
            "ide2": f"{clean_storage}:cloudinit",
            "boot": "order=scsi0",
            "net0": net0,
            "serial0": "socket",
            "vga": "std",
            "ciuser": effective_user,
            "ipconfig0": effective_ipcfg,
        }

        pub_key, ssh_source = self._resolve_lab_ssh_key(ssh_public_keys, auto_ssh_key=auto_ssh_key)
        access_method = "none"
        if pub_key:
            payload["sshkeys"] = quote(pub_key, safe="")
            access_method = ssh_source
        elif password.strip():
            payload["cipassword"] = password.strip()
            access_method = "provided_password"
        else:
            payload["cipassword"] = secrets.token_urlsafe(18)
            access_method = "generated_password"

        create_upid = await self._request("POST", f"/nodes/{node_q}/qemu", data=payload)
        await self.wait_task(target_node, str(create_upid or ""), timeout_seconds=180.0)

        bounded_disk = max(4, min(int(disk_gb), 200))
        resize_res = await self._request(
            "PUT",
            f"/nodes/{node_q}/qemu/{chosen_id}/resize",
            data={"disk": "scsi0", "size": f"{bounded_disk}G"},
        )
        if resize_res:
            await self.wait_task(target_node, str(resize_res), timeout_seconds=60.0)

        if as_template:
            tpl_upid = await self._request("POST", f"/nodes/{node_q}/qemu/{chosen_id}/template")
            await self.wait_task(target_node, str(tpl_upid or ""))
            return {
                "ok": True,
                "vmid": chosen_id,
                "type": "qemu",
                "template": True,
                "name": vm_name,
                "node": target_node,
                "pool": self._settings.pve_lab_pool,
                "import_from": resolved_import,
                "ciuser": effective_user,
                "access_method_requested": access_method,
            }

        runtime: dict[str, Any] = {"status": "stopped", "ipv4": [], "ip_ready": False}
        if start:
            start_upid = await self._request(
                "POST", f"/nodes/{node_q}/qemu/{chosen_id}/status/start"
            )
            await self.wait_task(target_node, str(start_upid or ""))
            runtime = await self._wait_guest_ready(chosen_id, wait_seconds=wait_seconds)

        res: dict[str, Any] = {
            "ok": True,
            "vmid": chosen_id,
            "type": "qemu",
            "name": vm_name,
            "node": target_node,
            "pool": self._settings.pve_lab_pool,
            "import_from": resolved_import,
            "ciuser": effective_user,
            "access_method_requested": access_method,
            "access_verified": False,
            "started": start,
            "status": runtime["status"],
            "ipv4": runtime["ipv4"],
            "ip_ready": runtime["ip_ready"],
        }
        if ssh_source:
            res["ssh_key_source"] = ssh_source
        return res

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
            guest_slug = node_name if node_name.startswith(lab_name) else f"{lab_name}-{node_name}"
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
                    bridge=str(spec.get("bridge", "")),
                    ip=str(spec.get("ip", "dhcp")),
                    gateway=str(spec.get("gateway", "")),
                    vlan_tag=spec.get("vlan_tag"),
                    ssh_public_keys=str(spec.get("ssh_public_keys", "")),
                    password=str(spec.get("password", "")),
                    auto_ssh_key=bool(spec.get("auto_ssh_key", True)),
                    start=start,
                )
            elif spec.get("import_from") or spec.get("distro"):
                res = await self.create_cloud_vm(
                    name=guest_slug,
                    distro=str(spec.get("distro", "")),
                    import_from=str(spec.get("import_from", "")),
                    import_storage=str(spec.get("import_storage", "local")),
                    newid=spec.get("newid"),
                    node=str(spec.get("target_node", spec.get("node", ""))),
                    storage=str(spec.get("storage", "local-lvm")),
                    disk_gb=int(spec.get("disk_gb", 12)),
                    cores=int(spec.get("cores", 2)),
                    memory_mb=int(spec.get("memory_mb", 2048)),
                    bridge=str(spec.get("bridge", "")),
                    vlan_tag=spec.get("vlan_tag"),
                    ipconfig0=str(spec.get("ipconfig0", "ip=dhcp")),
                    ciuser=str(spec.get("ciuser", "")),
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
                    ssh_public_keys=str(spec.get("ssh_public_keys", "")),
                    auto_ssh_key=bool(spec.get("auto_ssh_key", True)),
                    start=start,
                )
            else:
                raise ValueError(
                    f"Node {idx} must specify 'source_vmid', 'ostemplate', "
                    "or 'distro'/'import_from'."
                )
            created.append(res)

        inv = await self.export_ansible_inventory(
            lab_name,
            vmids=[guest["vmid"] for guest in created],
            require_ready=start,
        )
        return {"ok": inv["ok"], "lab_name": lab_name, "created": created, "inventory": inv}

    def _lab_known_hosts_path(self) -> Path:
        return self._workshop._lab_secrets_dir() / "neo_lab_known_hosts"

    def _forget_known_host_ips(self, ips: list[str]) -> None:
        kh = self._lab_known_hosts_path()
        if not kh.exists() or not ips:
            return
        targets = {ip.strip() for ip in ips if ip.strip()}
        try:
            lines = kh.read_text(encoding="utf-8", errors="replace").splitlines()
            kept = [
                line
                for line in lines
                if not any(line.startswith(f"{ip} ") or line.startswith(f"{ip},") for ip in targets)
            ]
            kh.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    async def _default_ssh_runner(
        argv: list[str], stdin_data: bytes, timeout: float
    ) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(stdin_data), timeout=timeout)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise TimeoutError(f"SSH command timed out after {timeout:.0f}s.") from exc
        return (
            int(proc.returncode or 0),
            raw_out.decode("utf-8", errors="replace"),
            raw_err.decode("utf-8", errors="replace"),
        )

    async def ssh_exec(
        self,
        vmid: int,
        command: str,
        *,
        username: str = "",
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Run a remote command over SSH against a running guest confined to neo-lab."""
        clean_cmd = command.strip()
        if not clean_cmd:
            raise ValueError("SSH command must not be empty.")
        kind, node, name, status = await self._require_confined_guest(int(vmid))
        if status != "running":
            raise RuntimeError(f"Lab guest VMID {int(vmid)} ({name}) is {status}; start it first.")
        ifaces = await self.get_guest_interfaces(int(vmid))
        ips = ifaces.get("ipv4") or []
        if not ips:
            raise RuntimeError(f"Lab guest VMID {int(vmid)} ({name}) has no active IPv4 yet.")
        target_ip = str(ips[0])

        clean_user = username.strip()
        if clean_user:
            if not _SSH_USER_RE.fullmatch(clean_user):
                raise ValueError(f"Invalid SSH username: {username!r}")
        else:
            cfg = (
                await self._request(
                    "GET",
                    f"/nodes/{quote(node, safe='')}/{kind}/{int(vmid)}/config",
                    audit=True,
                )
                or {}
            )
            cfg_user = str(cfg.get("ciuser") or "").strip()
            if cfg_user and _SSH_USER_RE.fullmatch(cfg_user):
                clean_user = cfg_user
            else:
                clean_user = "root" if kind == "lxc" else "debian"

        priv_path, _ = self._workshop.ensure_lab_ssh_key()
        kh_file = self._lab_known_hosts_path()

        runner = self._ssh_runner
        if runner is None:
            ssh_bin = shutil.which("ssh")
            if not ssh_bin:
                raise RuntimeError("OpenSSH client (`ssh`) is not available in neo-core.")
            runner = self._default_ssh_runner
        else:
            ssh_bin = shutil.which("ssh") or "ssh"

        argv = [
            ssh_bin,
            "-i",
            str(priv_path),
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={kh_file}",
            f"{clean_user}@{target_ip}",
            "sh -s",
        ]
        bounded_timeout = float(
            max(5, min(int(timeout_seconds or self._settings.pve_lab_ssh_timeout_seconds), 600))
        )
        rc, out_raw, err_raw = await runner(argv, clean_cmd.encode("utf-8"), bounded_timeout)

        key_marker = str(priv_path)
        out_clean = out_raw.replace(key_marker, "<lab-ssh-key>")
        err_clean = err_raw.replace(key_marker, "<lab-ssh-key>")
        truncated = len(out_clean) > _MAX_SSH_OUTPUT_CHARS or len(err_clean) > _MAX_SSH_OUTPUT_CHARS
        return {
            "ok": rc == 0,
            "vmid": int(vmid),
            "name": name,
            "type": kind,
            "host": target_ip,
            "username": clean_user,
            "returncode": rc,
            "stdout": out_clean[:_MAX_SSH_OUTPUT_CHARS],
            "stderr": err_clean[:_MAX_SSH_OUTPUT_CHARS],
            "truncated": truncated,
        }

    async def import_from_lab_worker(
        self,
        *,
        source_vmid: int,
        url: str,
        filename: str,
        content_type: str,
        storage: str = "local",
        node: str = "",
    ) -> dict[str, Any]:
        """Pull an unpacked image/ISO from a confined neo-lab worker into Proxmox storage."""
        _, worker_node, worker_name, worker_status = await self._require_confined_guest(
            int(source_vmid)
        )
        if worker_status != "running":
            raise RuntimeError(
                f"Worker VMID {int(source_vmid)} ({worker_name}) must be running to serve imports."
            )
        ifaces = await self.get_guest_interfaces(int(source_vmid))
        live_ips = set(ifaces.get("ipv4") or [])
        parsed = urlparse(url.strip())
        if parsed.scheme != "http" or not parsed.hostname or parsed.hostname not in live_ips:
            raise PermissionError(
                "Worker import URL must resolve directly to the running neo-lab worker IP."
            )
        clean_kind = content_type.strip().lower()
        if clean_kind not in {"import", "iso"}:
            raise ValueError(f"Unsupported Proxmox import content_type: {content_type!r}")
        clean_file = filename.strip().rsplit("/", 1)[-1]
        if not _TPL_FILE_RE.fullmatch(clean_file):
            raise ValueError(f"Invalid target image filename: {filename!r}")
        expected_exts = (".qcow2", ".raw", ".vmdk") if clean_kind == "import" else (".iso",)
        if not clean_file.lower().endswith(expected_exts):
            exts_str = " / ".join(expected_exts)
            raise ValueError(f"Filename {clean_file!r} must end with {exts_str} for {clean_kind}.")
        clean_storage = storage.strip() or "local"
        if not _STORAGE_RE.fullmatch(clean_storage):
            raise ValueError(f"Invalid Proxmox storage name: {storage!r}")
        resources = await self._request("GET", "/cluster/resources") or []
        target_node = self._pick_online_node(resources, explicit=node or worker_node)
        upid = await self._request(
            "POST",
            f"/nodes/{quote(target_node, safe='')}/storage/{quote(clean_storage, safe='')}"
            "/download-url",
            data={
                "content": clean_kind,
                "url": url.strip(),
                "filename": clean_file,
            },
        )
        await self.wait_task(target_node, str(upid or ""), timeout_seconds=600.0)
        return {
            "ok": True,
            "node": target_node,
            "storage": clean_storage,
            "content": clean_kind,
            "filename": clean_file,
            "volid": f"{clean_storage}:{clean_kind}/{clean_file}",
        }
