"""Isolated Proxmox VE Lab Orchestrator (Pool- and VMID-confined QEMU/LXC lifecycle)."""

from __future__ import annotations

import asyncio
import ipaddress
import re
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

        return {
            "ok": True,
            "pool": self._settings.pve_lab_pool,
            "vmid_range": f"{lo}..{hi}",
            "nodes": nodes,
            "storages": storages,
            "templates": sorted(templates, key=lambda t: t["vmid"]),
            "lab_guests": lab_guests,
        }

    async def get_guest_interfaces(self, vmid: int) -> dict[str, Any]:
        """Inspect active non-loopback IPv4 addresses of a running confined lab guest."""
        kind, node, name, status = await self._require_confined_guest(vmid)
        if status != "running":
            return {
                "ok": True,
                "vmid": int(vmid),
                "name": name,
                "status": status,
                "ipv4": [],
            }
        node_q = quote(node, safe="")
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
        start: bool = True,
    ) -> dict[str, Any]:
        """Clone a Proxmox template into the isolated neo-lab pool and VMID range."""
        resources = await self._request("GET", "/cluster/resources") or []
        used_vmids = {int(r["vmid"]) for r in resources if r.get("vmid") is not None}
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

        lo = self._settings.pve_lab_vmid_min
        hi = self._settings.pve_lab_vmid_max
        if newid is not None:
            chosen_id = self._assert_vmid_in_range(newid)
            if chosen_id in used_vmids:
                raise ValueError(f"Requested lab VMID {chosen_id} is already in use.")
        else:
            chosen_id = next((cand for cand in range(lo, hi + 1) if cand not in used_vmids), -1)
            if chosen_id < 0:
                raise RuntimeError(f"No free VMID left inside lab range {lo}..{hi}.")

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

        if cfg_updates:
            await self._request(
                "PUT",
                f"/nodes/{quote(dest_node, safe='')}/{kind}/{chosen_id}/config",
                data=cfg_updates,
            )

        if start:
            start_upid = await self._request(
                "POST",
                f"/nodes/{quote(dest_node, safe='')}/{kind}/{chosen_id}/status/start",
            )
            await self.wait_task(dest_node, str(start_upid or ""))

        return {
            "ok": True,
            "vmid": chosen_id,
            "type": kind,
            "name": guest_name,
            "node": dest_node,
            "pool": self._settings.pve_lab_pool,
            "started": start,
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
        node_q = quote(node, safe="")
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

        for vmid in sorted(members):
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

    async def export_ansible_inventory(self, lab_name: str = "current") -> dict[str, Any]:
        """Write an Ansible YAML inventory file from live neo-lab guests into /workspace."""
        clean_lab = lab_name.strip().lower()
        if not _SLUG_RE.fullmatch(clean_lab):
            raise ValueError("Invalid lab_name; use 2-41 lowercase [a-z0-9_-] characters.")

        members = await self._get_pool_members()
        lo = self._settings.pve_lab_vmid_min
        hi = self._settings.pve_lab_vmid_max
        hosts: dict[str, dict[str, Any]] = {}
        for vmid in sorted(members):
            if vmid < lo or vmid > hi:
                continue
            info = await self.get_guest_interfaces(vmid)
            entry = members[vmid]
            host_key = str(info.get("name") or f"vm-{vmid}")
            ips = info.get("ipv4") or []
            host_vars: dict[str, Any] = {
                "pve_vmid": vmid,
                "pve_type": entry.get("type"),
                "pve_node": entry.get("node"),
                "pve_status": info.get("status"),
            }
            if ips:
                host_vars["ansible_host"] = ips[0]
            hosts[host_key] = host_vars

        inv_doc = {"all": {"children": {"neo_lab": {"hosts": hosts}}}}
        yaml_text = "---\n" + yaml.safe_dump(inv_doc, sort_keys=False, allow_unicode=True)
        written = self._workshop.write_file(
            f"ansible/labs/{clean_lab}/hosts.yml", yaml_text, overwrite=True
        )
        return {
            "ok": True,
            "inventory_path": written["path"],
            "host_count": len(hosts),
            "hosts": hosts,
        }

    async def provision_stack(
        self,
        *,
        lab_name: str,
        nodes: list[dict[str, Any]],
        start: bool = True,
    ) -> dict[str, Any]:
        """Provision multiple lab guests from templates and export their Ansible inventory."""
        if not nodes:
            raise ValueError("Stack provisioning requires at least one node specification.")
        created: list[dict[str, Any]] = []
        for idx, spec in enumerate(nodes, start=1):
            node_name = str(spec.get("name") or f"{lab_name}-{idx}")
            guest_slug = (
                node_name if node_name.startswith(lab_name) else f"{lab_name}-{node_name}"
            )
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
            created.append(res)

        inv = await self.export_ansible_inventory(lab_name)
        return {"ok": True, "lab_name": lab_name, "created": created, "inventory": inv}
