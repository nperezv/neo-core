"""Tests for Mark II Proxmox VE Lab Orchestrator (guards, cloning, snapshots, inventory)."""

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.main import create_app
from neo_core.tools.proxmox_lab import ProxmoxLabOrchestrator
from neo_core.tools.registry import ToolRegistry
from neo_core.tools.workspace import WorkspaceWorkshop


class _FakePVEBackend:
    """Stateful fake Proxmox VE /api2/json API for end-to-end lab orchestration tests."""

    def __init__(self) -> None:
        self.resources: list[dict[str, Any]] = [
            {
                "type": "node",
                "node": "pve01",
                "status": "online",
                "cpu": 0.12,
                "mem": 4000,
                "maxmem": 16000,
            },
            {
                "type": "storage",
                "storage": "local",
                "node": "pve01",
                "content": "vztmpl,iso",
                "status": "available",
                "disk": 10,
                "maxdisk": 100,
            },
            {
                "type": "storage",
                "storage": "local-lvm",
                "node": "pve01",
                "content": "images,rootdir",
                "status": "available",
                "disk": 100,
                "maxdisk": 1000,
            },
            {
                "type": "lxc",
                "vmid": 106,
                "name": "pmadinf-neo01",
                "node": "pve01",
                "status": "running",
                "template": 0,
            },
            {
                "type": "qemu",
                "vmid": 900,
                "name": "debian-12-cloudinit",
                "node": "pve01",
                "status": "stopped",
                "template": 1,
            },
            {
                "type": "lxc",
                "vmid": 9050,
                "name": "stray-outside-pool",
                "node": "pve01",
                "status": "stopped",
                "template": 0,
            },
        ]
        self.pool_members: dict[int, dict[str, Any]] = {}
        self.snapshots: dict[int, list[dict[str, Any]]] = {}
        self.vztmpl_items: list[dict[str, Any]] = []
        self.iso_items: list[dict[str, Any]] = []
        self.import_items: list[dict[str, Any]] = []
        self.vm_configs: dict[int, dict[str, Any]] = {}
        self.accepted_auth_headers: set[str] = {"PVEAPIToken=neo-lab@pve!lab=secret"}
        self.auth_calls: list[tuple[str, str, str]] = []
        self.qemu_create_calls: list[dict[str, Any]] = []
        self.download_url_calls: list[dict[str, Any]] = []
        self.resize_calls: list[dict[str, Any]] = []
        self.config_calls: list[dict[str, Any]] = []
        self.lxc_create_calls: list[dict[str, Any]] = []
        self.deleted_vmids: list[int] = []
        self._task_seq = 0
        self._poll_counts: dict[str, int] = {}

    def _next_upid(self, tag: str) -> str:
        self._task_seq += 1
        upid = f"UPID:pve01:00001:{self._task_seq:04d}:{tag}"
        self._poll_counts[upid] = 0
        return upid

    def handle(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        assert auth in self.accepted_auth_headers
        path = request.url.path
        method = request.method
        self.auth_calls.append((method, path, auth))

        if method == "GET" and path == "/api2/json/cluster/resources":
            return httpx.Response(200, json={"data": self.resources})

        if method == "GET" and path == "/api2/json/pools/neo-lab":
            return httpx.Response(
                200,
                json={"data": {"poolid": "neo-lab", "members": list(self.pool_members.values())}},
            )

        if method == "GET" and "/tasks/" in path and path.endswith("/status"):
            upid = path.split("/tasks/", 1)[1].rsplit("/status", 1)[0]
            self._poll_counts[upid] = self._poll_counts.get(upid, 0) + 1
            if self._poll_counts[upid] == 1:
                return httpx.Response(200, json={"data": {"status": "running"}})
            return httpx.Response(200, json={"data": {"status": "stopped", "exitstatus": "OK"}})

        if method == "POST" and path.endswith("/clone"):
            parts = path.strip("/").split("/")
            kind = parts[4]
            body = dict(httpx.QueryParams(request.content.decode()))
            newid = int(body["newid"])
            guest_name = body.get("name") or body.get("hostname", f"vm-{newid}")
            guest = {
                "type": kind,
                "vmid": newid,
                "name": guest_name,
                "node": "pve01",
                "status": "stopped",
                "template": 0,
            }
            self.resources.append(guest)
            self.pool_members[newid] = dict(guest)
            self.snapshots[newid] = []
            return httpx.Response(200, json={"data": self._next_upid("clone")})

        if method == "PUT" and "/config" in path:
            body = dict(httpx.QueryParams(request.content.decode()))
            self.config_calls.append({"path": path, **body})
            parts = path.strip("/").split("/")
            if len(parts) >= 6 and parts[5].isdigit():
                vmid = int(parts[5])
                cfg = self.vm_configs.setdefault(vmid, {})
                for key, val in body.items():
                    if key in {"cores", "memory", "onboot"}:
                        cfg[key] = int(val)
                    else:
                        cfg[key] = val
            return httpx.Response(200, json={"data": None})

        if method == "POST" and path.endswith("/status/start"):
            vmid = int(path.split("/")[6])
            if vmid in self.pool_members:
                self.pool_members[vmid]["status"] = "running"
            for item in self.resources:
                if item.get("vmid") == vmid:
                    item["status"] = "running"
            return httpx.Response(200, json={"data": self._next_upid("start")})

        if method == "POST" and path.endswith(("/status/stop", "/status/shutdown")):
            vmid = int(path.split("/")[6])
            if vmid in self.pool_members:
                self.pool_members[vmid]["status"] = "stopped"
            for item in self.resources:
                if item.get("vmid") == vmid:
                    item["status"] = "stopped"
            tag = "shutdown" if path.endswith("/status/shutdown") else "stop"
            return httpx.Response(200, json={"data": self._next_upid(tag)})

        if method == "GET" and path.endswith("/status/current"):
            vmid = int(path.split("/")[6])
            match = self.pool_members.get(vmid) or next(
                (r for r in self.resources if r.get("vmid") == vmid), {}
            )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "vmid": vmid,
                        "name": match.get("name", f"vm-{vmid}"),
                        "status": match.get("status", "stopped"),
                        "uptime": 12345,
                    }
                },
            )

        if method == "GET" and path.endswith("/agent/network-get-interfaces"):
            vmid = int(path.split("/")[6])
            octet = 10 + (vmid - 9000)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "result": [
                            {
                                "name": "lo",
                                "ip-addresses": [
                                    {"ip-address": "127.0.0.1", "ip-address-type": "ipv4"}
                                ],
                            },
                            {
                                "name": "eth0",
                                "ip-addresses": [
                                    {"ip-address": f"10.100.50.{octet}", "ip-address-type": "ipv4"},
                                    {"ip-address": "169.254.1.2", "ip-address-type": "ipv4"},
                                ],
                            },
                        ]
                    }
                },
            )

        if method == "GET" and path.endswith("/snapshot"):
            vmid = int(path.split("/")[6])
            return httpx.Response(
                200,
                json={"data": [*self.snapshots.get(vmid, []), {"name": "current"}]},
            )

        if method == "POST" and path.endswith("/snapshot"):
            vmid = int(path.split("/")[6])
            body = dict(httpx.QueryParams(request.content.decode()))
            self.snapshots.setdefault(vmid, []).append(
                {"name": body["snapname"], "description": body.get("description", ""), "vmstate": 0}
            )
            return httpx.Response(200, json={"data": self._next_upid("snap")})

        if method == "POST" and "/snapshot/" in path and path.endswith("/rollback"):
            return httpx.Response(200, json={"data": self._next_upid("rollback")})

        if method == "GET" and path == "/api2/json/nodes/pve01/storage/local/content":
            kind_filter = request.url.params.get("content")
            if kind_filter == "import":
                return httpx.Response(200, json={"data": self.import_items})
            if kind_filter == "iso":
                return httpx.Response(200, json={"data": self.iso_items})
            return httpx.Response(200, json={"data": self.vztmpl_items})

        if method == "POST" and path == "/api2/json/nodes/pve01/storage/local/download-url":
            body = dict(httpx.QueryParams(request.content.decode()))
            self.download_url_calls.append(body)
            target_bucket = self.iso_items if body.get("content") == "iso" else self.import_items
            target_bucket.append(
                {
                    "volid": f"local:{body['content']}/{body['filename']}",
                    "size": 450 * 1024 * 1024,
                }
            )
            return httpx.Response(200, json={"data": self._next_upid("dlurl")})

        if method == "POST" and path == "/api2/json/nodes/pve01/qemu":
            body = dict(httpx.QueryParams(request.content.decode()))
            self.qemu_create_calls.append(body)
            newid = int(body["vmid"])
            guest = {
                "type": "qemu",
                "vmid": newid,
                "name": body["name"],
                "node": "pve01",
                "status": "stopped",
                "template": 0,
            }
            self.resources.append(guest)
            self.pool_members[newid] = dict(guest)
            self.snapshots[newid] = []
            net0_req = body.get("net0", "bridge=vmbr0")
            net0_mac = (
                net0_req.replace("model=virtio", f"virtio=BC:24:11:00:90:{newid % 100:02X}")
                if "model=virtio" in net0_req
                else net0_req
            )
            self.vm_configs[newid] = {
                "net0": net0_mac,
                "ciuser": body.get("ciuser", "debian"),
                "cores": int(body.get("cores", 2)),
                "memory": int(body.get("memory", 2048)),
            }
            return httpx.Response(200, json={"data": self._next_upid("createvm")})

        if method == "PUT" and path.endswith("/resize"):
            body = dict(httpx.QueryParams(request.content.decode()))
            self.resize_calls.append({"path": path, **body})
            vmid = int(path.split("/")[6])
            disk = body.get("disk", "")
            size_arg = body.get("size", "")
            if (
                size_arg.startswith("+")
                and size_arg.endswith("G")
                and disk in self.vm_configs.get(vmid, {})
            ):
                delta = int(size_arg[1:-1])
                cur_spec = str(self.vm_configs[vmid][disk])
                updated = re.sub(
                    r"size=(\d+)G",
                    lambda m: f"size={int(m.group(1)) + delta}G",
                    cur_spec,
                )
                self.vm_configs[vmid][disk] = updated
            return httpx.Response(200, json={"data": self._next_upid("resize")})

        if method == "GET" and path.endswith("/config"):
            vmid = int(path.split("/")[6])
            return httpx.Response(200, json={"data": self.vm_configs.get(vmid, {})})

        if method == "POST" and path.endswith("/template"):
            vmid = int(path.split("/")[6])
            for item in self.resources:
                if item.get("vmid") == vmid:
                    item["template"] = 1
            if vmid in self.pool_members:
                self.pool_members[vmid]["template"] = 1
            return httpx.Response(200, json={"data": self._next_upid("template")})

        if method == "GET" and path == "/api2/json/nodes/pve01/aplinfo":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "template": "debian-12-standard_12.7-1_amd64.tar.zst",
                            "os": "debian",
                            "version": "12.7-1",
                            "section": "system",
                            "headline": "Debian 12 (bookworm) standard",
                        }
                    ]
                },
            )

        if method == "POST" and path == "/api2/json/nodes/pve01/aplinfo":
            body = dict(httpx.QueryParams(request.content.decode()))
            self.vztmpl_items.append(
                {
                    "volid": f"{body['storage']}:vztmpl/{body['template']}",
                    "size": 120 * 1024 * 1024,
                }
            )
            return httpx.Response(200, json={"data": self._next_upid("download")})

        if method == "POST" and path == "/api2/json/nodes/pve01/lxc":
            body = dict(httpx.QueryParams(request.content.decode()))
            self.lxc_create_calls.append(body)
            newid = int(body["vmid"])
            guest = {
                "type": "lxc",
                "vmid": newid,
                "name": body["hostname"],
                "node": "pve01",
                "status": "running" if body.get("start") == "1" else "stopped",
                "template": 0,
            }
            self.resources.append(guest)
            self.pool_members[newid] = dict(guest)
            self.snapshots[newid] = []
            return httpx.Response(200, json={"data": self._next_upid("vzcreate")})

        if method == "GET" and path.endswith("/interfaces") and "/lxc/" in path:
            vmid = int(path.split("/")[6])
            octet = vmid if vmid < 250 else 50 + (vmid - 9000)
            return httpx.Response(
                200,
                json={"data": [{"name": "eth0", "inet": f"10.100.50.{octet}/24"}]},
            )

        if method == "DELETE" and "/snapshot/" in path:
            parts = path.strip("/").split("/")
            vmid = int(parts[5])
            snap_name = parts[7]
            self.snapshots[vmid] = [
                s for s in self.snapshots.get(vmid, []) if s.get("name") != snap_name
            ]
            return httpx.Response(200, json={"data": self._next_upid("delsnap")})

        if method == "DELETE" and ("/nodes/pve01/qemu/" in path or "/nodes/pve01/lxc/" in path):
            vmid = int(path.rsplit("/", 1)[-1])
            self.deleted_vmids.append(vmid)
            self.pool_members.pop(vmid, None)
            self.resources = [r for r in self.resources if r.get("vmid") != vmid]
            return httpx.Response(200, json={"data": self._next_upid("destroy")})

        return httpx.Response(404, json={"data": None})


def _lab_settings(tmp_path: Path) -> Settings:
    return Settings(
        llm_api_key="sk-ant-test",
        ha_token="",
        workspace_root=str(tmp_path),
        pve_url="https://10.100.30.101:8006",
        pve_lab_token_id="neo-lab@pve!lab",
        pve_lab_token_secret="secret",
        pve_lab_pool="neo-lab",
        pve_lab_vmid_min=9000,
        pve_lab_vmid_max=9999,
    )


@pytest.mark.asyncio
async def test_pve_lab_safety_guards_block_production_and_require_confirmation(
    tmp_path: Path,
) -> None:
    backend = _FakePVEBackend()
    backend.pool_members[9001] = {
        "type": "qemu",
        "vmid": 9001,
        "name": "neo-lab-box1",
        "node": "pve01",
        "status": "running",
    }
    cfg = _lab_settings(tmp_path)
    protocols = ProtocolManager()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg, protocols, workshop=WorkspaceWorkshop(cfg), client=client, task_poll_interval=0.01
        )

        # Cannot touch production CT outside VMID range 9000..9999
        with pytest.raises(PermissionError, match="outside isolated lab range"):
            await orch.power_action(106, "stop")

        # Cannot touch stray VMID even inside 9000..9999 if not a member of neo-lab pool
        with pytest.raises(PermissionError, match="not a member of lab pool"):
            await orch.destroy_guest(9050, confirmed=True)

        # Cannot clone a live non-template production CT
        with pytest.raises(PermissionError, match="not marked as a template"):
            await orch.clone_template(106, "copy-prod")

        # Destroying requires explicit confirmation or active clean_slate protocol
        denied = await orch.destroy_guest(9001, confirmed=False)
        assert denied["ok"] is False
        assert denied["requires_confirmation"] is True
        assert backend.deleted_vmids == []

        # clean_slate protocol authorizes controlled teardown
        protocols.activate("clean_slate", confirmed=True)
        ok_del = await orch.destroy_guest(9001)
        assert ok_del["ok"] is True
        assert backend.deleted_vmids == [9001]


@pytest.mark.asyncio
async def test_pve_lab_provision_stack_inventory_snapshots_and_teardown(tmp_path: Path) -> None:
    backend = _FakePVEBackend()
    cfg = _lab_settings(tmp_path)
    protocols = ProtocolManager()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg, protocols, workshop=WorkspaceWorkshop(cfg), client=client, task_poll_interval=0.01
        )

        overview = await orch.inspect_overview()
        assert overview["templates"][0]["vmid"] == 900
        assert overview["pool"] == "neo-lab"

        stack = await orch.provision_stack(
            lab_name="awx-smoke",
            nodes=[
                {
                    "name": "web1",
                    "source_vmid": 900,
                    "cores": 2,
                    "memory_mb": 2048,
                    "ipconfig0": "ip=dhcp",
                    "ciuser": "neo",
                },
                {"name": "db1", "source_vmid": 900, "cores": 2, "memory_mb": 2048},
            ],
        )
        assert stack["ok"] is True
        assert [c["vmid"] for c in stack["created"]] == [9000, 9001]
        assert stack["created"][0]["name"] == "neo-lab-awx-smoke-web1"

        inv_file = tmp_path / "ansible" / "labs" / "awx-smoke" / "hosts.yml"
        assert inv_file.exists()
        inv_text = inv_file.read_text(encoding="utf-8")
        assert "10.100.50.10" in inv_text
        assert "169.254.1.2" not in inv_text
        assert "127.0.0.1" not in inv_text

        snap = await orch.create_snapshot(9000, "before_patch", description="Baseline")
        assert snap["snapshot"] == "before_patch"
        snaps = await orch.list_snapshots(9000)
        assert snaps["snapshots"][0]["name"] == "before_patch"
        rb = await orch.rollback_snapshot(9000, "before_patch")
        assert rb["rolled_back_to"] == "before_patch"

        pool_wipe = await orch.destroy_pool(confirmed=True)
        assert pool_wipe["ok"] is True
        assert sorted(backend.deleted_vmids) == [9000, 9001]


@pytest.mark.asyncio
async def test_pve_lab_tools_and_fastapi_status_endpoints(tmp_path: Path, monkeypatch) -> None:
    unconf_cfg = Settings(llm_api_key="sk-ant-test", ha_token="", workspace_root=str(tmp_path))
    tools = ToolRegistry(unconf_cfg, InMemoryStore(), ProtocolManager())
    names = {t.name for t in tools.definitions()}
    assert {"pve_lab_inspect", "pve_lab_provision", "pve_lab_lifecycle"}.issubset(names)

    app_unconf = create_app(unconf_cfg, enable_background=False)
    with TestClient(app_unconf) as client:
        assert client.get("/v1/status").json()["integrations"]["pve_lab_configured"] is False
        lab_res = client.get("/v1/lab/status").json()
        assert lab_res["configured"] is False
        assert lab_res["ok"] is False

    conf_cfg = _lab_settings(tmp_path)
    app_conf = create_app(conf_cfg, enable_background=False)

    async def fake_overview():
        return {"ok": True, "pool": "neo-lab", "templates": [{"vmid": 900}], "lab_guests": []}

    with TestClient(app_conf) as client:
        monkeypatch.setattr(app_conf.state.container.pve_lab, "inspect_overview", fake_overview)
        assert client.get("/v1/status").json()["integrations"]["pve_lab_configured"] is True
        lab_live = client.get("/v1/lab/status").json()
        assert lab_live["ok"] is True
        assert json.loads(json.dumps(lab_live))["pool"] == "neo-lab"
        key_res = client.get("/v1/lab/ssh-key")
        assert key_res.status_code == 200
        key_data = key_res.json()
        assert key_data["ok"] is True
        assert key_data["key_name"] == "neo_lab_ed25519"
        assert key_data["public_key"].startswith("ssh-ed25519 ")
        assert "PRIVATE KEY" not in key_res.text


@pytest.mark.asyncio
async def test_pve_lab_template_free_lxc_download_and_stack(tmp_path: Path) -> None:
    backend = _FakePVEBackend()
    cfg = _lab_settings(tmp_path)
    protocols = ProtocolManager()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg, protocols, workshop=WorkspaceWorkshop(cfg), client=client, task_poll_interval=0.01
        )

        apps = await orch.list_appliances(search="debian")
        assert apps["catalog"][0]["template"].startswith("debian-12-standard")

        dl = await orch.download_vztmpl("debian-12-standard_12.7-1_amd64.tar.zst")
        assert dl["volid"] == "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst"

        overview = await orch.inspect_overview()
        assert len(overview["vztmpl"]) == 1

        stack = await orch.provision_stack(
            lab_name="nginx-lab",
            nodes=[
                {
                    "name": "proxy",
                    "ostemplate": dl["volid"],
                    "cores": 2,
                    "memory_mb": 512,
                    "disk_gb": 4,
                    "vlan_tag": 30,
                }
            ],
        )
        assert stack["ok"] is True
        assert stack["created"][0]["type"] == "lxc"
        assert stack["created"][0]["name"] == "neo-lab-nginx-lab-proxy"
        assert stack["created"][0]["access_method_requested"] == "neo_lab_ed25519"
        assert stack["created"][0]["access_verified"] is False
        assert stack["created"][0]["ipv4"] == ["10.100.50.50"]
        assert "ssh-public-keys" in backend.lxc_create_calls[0]
        assert backend.lxc_create_calls[0]["ssh-public-keys"].startswith("ssh-ed25519 ")
        assert "tag=30" in backend.lxc_create_calls[0]["net0"]

        inv_text = (tmp_path / "ansible" / "labs" / "nginx-lab" / "hosts.yml").read_text()
        assert "10.100.50.50" in inv_text

        key_info = orch.get_lab_ssh_key_info()
        assert key_info["ok"] is True
        assert key_info["fingerprint_sha256"].startswith("SHA256:")

        wipe = await orch.destroy_pool(confirmed=True)
        assert wipe["ok"] is True
        assert backend.deleted_vmids == [9000]


@pytest.mark.parametrize(
    ("public_key", "password", "auto_ssh_key", "expected_method"),
    [
        ("", "", True, "neo_lab_ed25519"),
        ("", "example-test-value", False, "provided_password"),
        ("", "", False, "generated_password"),
        ("ssh-ed25519 test-key", "example-test-value", True, "ssh_public_keys"),
    ],
)
async def test_lxc_reports_requested_method_only(
    tmp_path: Path,
    public_key: str,
    password: str,
    auto_ssh_key: bool,
    expected_method: str,
) -> None:
    backend = _FakePVEBackend()
    cfg = _lab_settings(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg,
            ProtocolManager(),
            workshop=WorkspaceWorkshop(cfg),
            client=client,
            task_poll_interval=0.01,
        )
        result = await orch.create_lxc(
            name="test-debian",
            ostemplate="local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
            ssh_public_keys=public_key,
            password=password,
            auto_ssh_key=auto_ssh_key,
        )
    assert result["access_method_requested"] == expected_method
    assert result["access_verified"] is False
    assert "example-test-value" not in json.dumps(result)
    assert "BEGIN OPENSSH PRIVATE KEY" not in json.dumps(result)
    sent = backend.lxc_create_calls[0]
    if public_key:
        assert sent["ssh-public-keys"] == public_key
        assert "password" not in sent
        assert public_key not in json.dumps(result)
    elif expected_method == "neo_lab_ed25519":
        assert sent["ssh-public-keys"].startswith("ssh-ed25519 ")
        assert "password" not in sent
    elif password:
        assert sent["password"] == password
    else:
        assert sent["password"] and sent["password"] not in json.dumps(result)


async def test_resume_existing_lxc_inventory_after_dhcp(tmp_path: Path) -> None:
    backend = _FakePVEBackend()
    cfg = _lab_settings(tmp_path)
    queries = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal queries
        if request.url.path.endswith("/9000/status/current"):
            current = {"name": "neo-lab-debian", "status": "running"}
            return httpx.Response(200, json={"data": current})
        if request.url.path.endswith("/9000/interfaces"):
            queries += 1
            if queries <= 2:
                return httpx.Response(200, json={"data": []})
        return backend.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg,
            ProtocolManager(),
            workshop=WorkspaceWorkshop(cfg),
            client=client,
            task_poll_interval=0.01,
        )
        for name in ("debian", "another"):
            await orch.create_lxc(
                name=name,
                ostemplate="local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
                wait_seconds=0,
            )
        backend.pool_members[9000].pop("status")
        backend.pool_members[9000].pop("name")
        path = tmp_path / "ansible/labs/test-debian/hosts.yml"
        path.parent.mkdir(parents=True)
        path.write_text("previous inventory")
        pending = await orch.export_ansible_inventory("test-debian", vmids=[9000], wait_seconds=0)
        assert pending["status"] == "pending"
        assert path.read_text() == "previous inventory"
        registry = ToolRegistry(cfg, InMemoryStore(), ProtocolManager(), pve_lab=orch)
        out, error = await registry.execute(
            "pve_lab_provision",
            {"action": "export_inventory", "lab_name": "test-debian", "vmids": [9000]},
            session_id="test",
            model_used="test",
        )
        assert not error and json.loads(out)["ready"]
        assert json.loads(out)["ssh_authentication"] == "not_checked"
        hosts = yaml.safe_load(path.read_text())["all"]["children"]["neo_lab"]["hosts"]
        assert list(hosts) == ["neo-lab-debian"]
        assert hosts["neo-lab-debian"]["ansible_host"] == "10.100.50.50"
        assert len(backend.lxc_create_calls) == 2

        gate, err = await registry.execute(
            "pve_lab_provision",
            {"action": "delete_inventory", "lab_name": "test-debian", "confirmed": False},
            session_id="test",
            model_used="test",
        )
        assert not err and json.loads(gate)["requires_confirmation"] is True
        assert path.exists()

        cleaned, err = await registry.execute(
            "pve_lab_provision",
            {"action": "delete_inventory", "lab_name": "test-debian", "confirmed": True},
            session_id="test",
            model_used="test",
        )
        assert not err and json.loads(cleaned)["removed"] is True
        assert not path.parent.exists()


@pytest.mark.asyncio
async def test_lxc_template_clone_and_destroy_protection(tmp_path: Path) -> None:
    backend = _FakePVEBackend()
    backend.resources.append(
        {
            "type": "lxc",
            "vmid": 8900,
            "name": "debian12-ansible",
            "node": "pve01",
            "status": "stopped",
            "template": 1,
        }
    )
    cfg = Settings(
        pve_lab_url="https://10.100.30.101:8006",
        pve_lab_token_id="neo-lab@pve!lab",
        pve_lab_token_secret="secret",
        pve_lab_pool="neo-lab",
        workspace_root=str(tmp_path),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg,
            ProtocolManager(),
            workshop=WorkspaceWorkshop(cfg),
            client=client,
            task_poll_interval=0.01,
        )
        cloned = await orch.clone_template(
            8900,
            "atlas-web",
            bridge="vmbr0",
            ip="dhcp",
            wait_seconds=0,
        )
        assert cloned["ok"] is True
        assert cloned["type"] == "lxc"
        assert cloned["source_template_vmid"] == 8900

        backend.pool_members[9999] = {
            "vmid": 9999,
            "type": "lxc",
            "name": "protected-template",
            "node": "pve01",
            "status": "stopped",
            "template": 1,
        }
        with pytest.raises(PermissionError, match="template"):
            await orch.destroy_guest(9999, confirmed=True)

        teardown = await orch.destroy_pool(confirmed=True)
        assert teardown["destroyed"][0]["destroyed_vmid"] == cloned["vmid"]
        assert any(s["vmid"] == 9999 for s in teardown["skipped"])


@pytest.mark.asyncio
async def test_cloud_init_vm_and_opnsense_ip_fallback(tmp_path: Path) -> None:
    backend = _FakePVEBackend()
    backend.resources[1]["content"] = "vztmpl,iso,import"

    def opn_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/diagnostics/interface/get_arp":
            return httpx.Response(
                200,
                json=[
                    {
                        "mac": "bc:24:11:00:90:00",
                        "ip": "10.100.30.177",
                        "expired": False,
                    }
                ],
            )
        return httpx.Response(404)

    pve_handler = backend.handle

    def pve_without_qga(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/agent/network-get-interfaces"):
            return httpx.Response(200, json={"data": {"result": []}})
        return pve_handler(request)

    cfg = Settings(
        pve_lab_url="https://10.100.30.101:8006",
        pve_lab_token_id="neo-lab@pve!lab",
        pve_lab_token_secret="secret",
        pve_lab_pool="neo-lab",
        pve_lab_ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey neo@lab",
        opnsense_url="https://10.100.99.1",
        opnsense_api_key="opn-key",
        opnsense_api_secret="opn-secret",
        workspace_root=str(tmp_path),
    )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(pve_without_qga)) as pve_client,
        httpx.AsyncClient(transport=httpx.MockTransport(opn_handler)) as opn_client,
    ):
        orch = ProxmoxLabOrchestrator(
            cfg,
            ProtocolManager(),
            workshop=WorkspaceWorkshop(cfg),
            client=pve_client,
            opnsense_client=opn_client,
            task_poll_interval=0.01,
        )
        registry = ToolRegistry(cfg, InMemoryStore(), ProtocolManager(), pve_lab=orch)

        imgs_raw, err = await registry.execute(
            "pve_lab_inspect",
            {"action": "cloud_images", "search": "ubuntu"},
            session_id="s1",
            model_used="test",
        )
        assert not err
        imgs = json.loads(imgs_raw)
        assert imgs["opnsense_ip_fallback"] is True
        assert any(c["distro"] == "ubuntu24" for c in imgs["catalog"])

        vm_raw, err = await registry.execute(
            "pve_lab_provision",
            {"action": "create_vm", "name": "web", "distro": "ubuntu24", "disk_gb": 16},
            session_id="s1",
            model_used="test",
        )
        assert not err
        vm = json.loads(vm_raw)
        assert vm["ok"] is True
        assert vm["type"] == "qemu"
        assert vm["ciuser"] == "ubuntu"
        assert vm["ipv4"] == ["10.100.30.177"]
        assert "%20" in backend.qemu_create_calls[0]["sshkeys"]
        assert "+" not in backend.qemu_create_calls[0]["sshkeys"]
        assert backend.qemu_create_calls[0]["cpu"] == "x86-64-v2-AES"
        assert backend.qemu_create_calls[0]["scsi0"].startswith(
            "local-lvm:0,import-from=local:import/ubuntu-24.04-server-cloudimg-amd64.qcow2"
        )
        assert backend.resize_calls[0]["size"] == "16G"

        gate_tpl, err = await registry.execute(
            "pve_lab_lifecycle",
            {"action": "convert_template", "vmid": vm["vmid"]},
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(gate_tpl)["requires_confirmation"] is True

        ok_tpl, err = await registry.execute(
            "pve_lab_lifecycle",
            {"action": "convert_template", "vmid": vm["vmid"], "confirmed": True},
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(ok_tpl)["template_vmid"] == vm["vmid"]

        clone_res = await orch.clone_template(900, "cloud-clone", wait_seconds=0)
        assert clone_res["ssh_key_source"] == "configured_ssh_public_key"
        assert any("%20" in c.get("sshkeys", "") for c in backend.config_calls)


@pytest.mark.asyncio
async def test_pve_lab_overview_cluster_guests_and_auditor_token(tmp_path: Path) -> None:
    backend = _FakePVEBackend()
    backend.accepted_auth_headers.add("PVEAPIToken=neo-audit@pve!audit=audit-secret")
    backend.iso_items.append(
        {"volid": "local:iso/debian-12.7.0-amd64-netinst.iso", "size": 650 * 1024 * 1024}
    )
    backend.vm_configs[106] = {
        "rootfs": "local-lvm:vm-106-disk-0,size=32G",
        "cores": 4,
        "memory": 4096,
        "onboot": 1,
        "ostype": "debian",
        "net0": "name=eth0,bridge=vmbr0,ip=dhcp",
        "description": "NEO Core host",
    }
    backend.snapshots[106] = [
        {"name": "pre-upgrade", "description": "before upgrade", "snaptime": 1700000000}
    ]
    backend.pool_members[9001] = {
        "type": "qemu",
        "vmid": 9001,
        "name": "neo-lab-box1",
        "node": "pve01",
        "status": "running",
    }
    backend.resources.append(dict(backend.pool_members[9001]))

    cfg = Settings(
        _env_file=None,
        llm_api_key="sk-ant-test",
        ha_token="",
        workspace_root=str(tmp_path),
        pve_url="https://10.100.30.101:8006",
        pve_token_id="neo-audit@pve!audit",
        pve_token_secret="audit-secret",
        pve_lab_token_id="neo-lab@pve!lab",
        pve_lab_token_secret="secret",
        pve_lab_pool="neo-lab",
        pve_lab_vmid_min=9000,
        pve_lab_vmid_max=9999,
    )
    protocols = ProtocolManager()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg, protocols, workshop=WorkspaceWorkshop(cfg), client=client, task_poll_interval=0.01
        )
        registry = ToolRegistry(cfg, InMemoryStore(), protocols, pve_lab=orch)

        over_raw, err = await registry.execute(
            "pve_lab_inspect", {"action": "overview"}, session_id="s1", model_used="test"
        )
        assert not err
        over = json.loads(over_raw)
        iso_volids = [item["volid"] for item in over["isos"]]
        assert "local:iso/debian-12.7.0-amd64-netinst.iso" in iso_volids
        assert "local:iso/debian-12.7.0-amd64-netinst.iso" not in [
            item["volid"] for item in over["vztmpl"]
        ]
        by_id = {g["vmid"]: g for g in over["cluster_guests"]}
        assert by_id[106]["scope"] == "production"
        assert by_id[9001]["scope"] == "lab"
        assert by_id[9050]["scope"] == "production"

        filtered_raw, err = await registry.execute(
            "pve_lab_inspect",
            {
                "action": "cluster_guests",
                "scope": "production",
                "status": "running",
                "search": "neo01",
            },
            session_id="s1",
            model_used="test",
        )
        assert not err
        filtered = json.loads(filtered_raw)
        assert [g["vmid"] for g in filtered["guests"]] == [106]

        detail_raw, err = await registry.execute(
            "pve_lab_inspect",
            {"action": "guest_detail", "vmid": 106},
            session_id="s1",
            model_used="test",
        )
        assert not err
        detail = json.loads(detail_raw)
        assert detail["vmid"] == 106
        assert detail["type"] == "lxc"
        assert detail["scope"] == "production"
        assert detail["cores"] == 4
        assert detail["memory_mb"] == 4096
        assert detail["onboot"] is True
        assert detail["disks"] == {"rootfs": "local-lvm:vm-106-disk-0,size=32G"}
        assert detail["ipv4"] == ["10.100.50.106"]
        assert [s["name"] for s in detail["snapshots"]] == ["pre-upgrade"]

        snaps_raw, err = await registry.execute(
            "pve_lab_inspect",
            {"action": "snapshots", "vmid": 106},
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(snaps_raw)["snapshots"][0]["name"] == "pre-upgrade"

        assert (
            "GET",
            "/api2/json/cluster/resources",
            "PVEAPIToken=neo-audit@pve!audit=audit-secret",
        ) in backend.auth_calls
        assert (
            "GET",
            "/api2/json/nodes/pve01/lxc/106/config",
            "PVEAPIToken=neo-audit@pve!audit=audit-secret",
        ) in backend.auth_calls
        assert (
            "GET",
            "/api2/json/pools/neo-lab",
            "PVEAPIToken=neo-lab@pve!lab=secret",
        ) in backend.auth_calls


@pytest.mark.asyncio
async def test_pve_lab_lifecycle_resize_update_resources_delete_snapshot_and_managed_allowlist(
    tmp_path: Path,
) -> None:
    backend = _FakePVEBackend()
    backend.pool_members[9001] = {
        "type": "qemu",
        "vmid": 9001,
        "name": "neo-lab-box1",
        "node": "pve01",
        "status": "running",
        "template": 0,
    }
    backend.resources.append(dict(backend.pool_members[9001]))
    backend.vm_configs[9001] = {
        "scsi0": "local-lvm:vm-9001-disk-0,size=20G",
        "cores": 2,
        "memory": 2048,
        "onboot": 0,
    }
    backend.vm_configs[106] = {
        "rootfs": "local-lvm:vm-106-disk-0,size=32G",
        "cores": 4,
        "memory": 4096,
        "onboot": 1,
    }

    cfg_default = _lab_settings(tmp_path)
    assert cfg_default.managed_pve_vmid_set == set()
    protocols = ProtocolManager()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg_default,
            protocols,
            workshop=WorkspaceWorkshop(cfg_default),
            client=client,
            task_poll_interval=0.01,
        )
        registry = ToolRegistry(cfg_default, InMemoryStore(), protocols, pve_lab=orch)

        # Without NEO_PVE_MANAGED_VMIDS, non-lab CT 106 cannot be resized or modified.
        _, err = await registry.execute(
            "pve_lab_lifecycle",
            {"action": "resize_disk", "vmid": 106, "add_gb": 10, "confirmed": True},
            session_id="s1",
            model_used="test",
        )
        assert err

        # Unconfirmed resize_disk / update_resources / delete_snapshot return confirmation gate.
        for act_args in (
            {"action": "resize_disk", "vmid": 9001, "add_gb": 10},
            {"action": "update_resources", "vmid": 9001, "cores": 4},
            {"action": "delete_snapshot", "vmid": 9001, "snap_name": "pre-patch"},
        ):
            raw, err = await registry.execute(
                "pve_lab_lifecycle", act_args, session_id="s1", model_used="test"
            )
            assert not err and json.loads(raw)["requires_confirmation"] is True

        # Bounds check & unknown disk validation.
        with pytest.raises(ValueError, match="between 1 and 100"):
            await orch.resize_disk(9001, 150, confirmed=True)
        with pytest.raises(ValueError, match="not attached"):
            await orch.resize_disk(9001, 5, disk="virtio0", confirmed=True)

        # Resize lab VM auto-detects scsi0 and reads back updated size.
        resized_raw, err = await registry.execute(
            "pve_lab_lifecycle",
            {"action": "resize_disk", "vmid": 9001, "add_gb": 10, "confirmed": True},
            session_id="s1",
            model_used="test",
        )
        assert not err
        resized = json.loads(resized_raw)
        assert resized["disk"] == "scsi0"
        assert resized["previous_spec"].endswith("size=20G")
        assert resized["new_spec"].endswith("size=30G")

        # Update CPU / RAM / onboot / description on lab VM.
        upd_raw, err = await registry.execute(
            "pve_lab_lifecycle",
            {
                "action": "update_resources",
                "vmid": 9001,
                "cores": 4,
                "memory_mb": 4096,
                "onboot": True,
                "description": "lab runner",
                "confirmed": True,
            },
            session_id="s1",
            model_used="test",
        )
        assert not err
        upd = json.loads(upd_raw)
        assert upd["cores"] == 4
        assert upd["memory_mb"] == 4096
        assert upd["onboot"] is True

        # Snapshot create + delete on lab VM.
        await orch.create_snapshot(9001, "pre-patch", description="before patch")
        assert any(s["name"] == "pre-patch" for s in backend.snapshots[9001])
        del_raw, err = await registry.execute(
            "pve_lab_lifecycle",
            {
                "action": "delete_snapshot",
                "vmid": 9001,
                "snap_name": "pre-patch",
                "confirmed": True,
            },
            session_id="s1",
            model_used="test",
        )
        assert not err and json.loads(del_raw)["deleted_snapshot"] == "pre-patch"
        assert all(s["name"] != "pre-patch" for s in backend.snapshots[9001])

        # Opt-in NEO_PVE_MANAGED_VMIDS=106 unlocks non-destructive lifecycle ops on CT 106,
        # while destroy and convert_template remain permanently forbidden outside neo-lab.
        backend.accepted_auth_headers.add("PVEAPIToken=neo-audit@pve!audit=audit-secret")
        backend.auth_calls.clear()
        cfg_optin = Settings(
            _env_file=None,
            llm_api_key="sk-ant-test",
            ha_token="",
            workspace_root=str(tmp_path),
            pve_url="https://10.100.30.101:8006",
            pve_token_id="neo-audit@pve!audit",
            pve_token_secret="audit-secret",
            pve_lab_token_id="neo-lab@pve!lab",
            pve_lab_token_secret="secret",
            pve_lab_pool="neo-lab",
            pve_lab_vmid_min=9000,
            pve_lab_vmid_max=9999,
            pve_managed_vmids="106, invalid, 50",
        )
        assert cfg_optin.managed_pve_vmid_set == {106}
        orch_optin = ProxmoxLabOrchestrator(
            cfg_optin,
            protocols,
            workshop=WorkspaceWorkshop(cfg_optin),
            client=client,
            task_poll_interval=0.01,
        )
        managed_only = await orch_optin.list_cluster_guests(scope="managed")
        assert [g["vmid"] for g in managed_only["guests"]] == [106]
        assert managed_only["guests"][0]["scope"] == "managed"
        resized_ct = await orch_optin.resize_disk(106, 20, confirmed=True)
        assert resized_ct["type"] == "lxc"
        assert resized_ct["disk"] == "rootfs"
        assert resized_ct["previous_spec"].endswith("size=32G")
        assert resized_ct["new_spec"].endswith("size=52G")
        assert (
            "GET",
            "/api2/json/nodes/pve01/lxc/106/config",
            "PVEAPIToken=neo-audit@pve!audit=audit-secret",
        ) in backend.auth_calls
        assert (
            "PUT",
            "/api2/json/nodes/pve01/lxc/106/resize",
            "PVEAPIToken=neo-lab@pve!lab=secret",
        ) in backend.auth_calls

        await orch_optin.create_snapshot(106, "pre-resize")
        del_ct = await orch_optin.delete_snapshot(106, "pre-resize", confirmed=True)
        assert del_ct["deleted_snapshot"] == "pre-resize"

        with pytest.raises(PermissionError, match="outside isolated lab range"):
            await orch_optin.destroy_guest(106, confirmed=True)
        with pytest.raises(PermissionError, match="outside isolated lab range"):
            await orch_optin.convert_to_template(106, confirmed=True)


@pytest.mark.asyncio
async def test_confined_lab_ssh_exec_vlan_defaults_and_worker_import_guards(
    tmp_path: Path,
) -> None:
    backend = _FakePVEBackend()
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True)
    priv_key = secrets_dir / "neo_lab_ed25519"
    pub_key = secrets_dir / "neo_lab_ed25519.pub"
    priv_key.write_text("PRIVATE-TEST-KEY", encoding="utf-8")
    pub_key.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey neo@lab\n", encoding="utf-8")

    backend.pool_members[9001] = {
        "type": "qemu",
        "vmid": 9001,
        "name": "neo-lab-box1",
        "node": "pve01",
        "status": "running",
        "template": 0,
    }
    backend.resources.append(dict(backend.pool_members[9001]))
    backend.vm_configs[9001] = {"ciuser": "debian"}

    ssh_calls: list[tuple[list[str], str, float]] = []

    async def fake_ssh(argv: list[str], stdin_data: bytes, timeout: float) -> tuple[int, str, str]:
        ssh_calls.append((argv, stdin_data.decode("utf-8"), timeout))
        return 0, f"using key {priv_key} -> OK_HOST", ""

    cfg = Settings(
        _env_file=None,
        llm_api_key="sk-ant-test",
        ha_token="",
        workspace_root=str(tmp_path / "ws"),
        lab_secrets_dir=str(secrets_dir),
        pve_url="https://10.100.30.101:8006",
        pve_lab_token_id="neo-lab@pve!lab",
        pve_lab_token_secret="secret",
        pve_lab_pool="neo-lab",
        pve_lab_vmid_min=9000,
        pve_lab_vmid_max=9999,
        pve_managed_vmids="106",
        pve_lab_bridge="vmbr1",
        pve_lab_vlan_tag="40",
    )
    protocols = ProtocolManager()
    async with httpx.AsyncClient(transport=httpx.MockTransport(backend.handle)) as client:
        orch = ProxmoxLabOrchestrator(
            cfg,
            protocols,
            workshop=WorkspaceWorkshop(cfg),
            client=client,
            ssh_runner=fake_ssh,
            task_poll_interval=0.01,
        )
        registry = ToolRegistry(cfg, InMemoryStore(), protocols, pve_lab=orch)

        # Even if VMID 106 is in NEO_PVE_MANAGED_VMIDS, lab_ssh_exec MUST forbid non-lab VMIDs.
        _, err = await registry.execute(
            "lab_ssh_exec",
            {"vmid": 106, "command": "id"},
            session_id="s1",
            model_used="test",
        )
        assert err

        # Valid confined lab SSH uses managed key, resolves ciuser + live IP, and redacts key path.
        raw, err = await registry.execute(
            "lab_ssh_exec",
            {"vmid": 9001, "command": "uname -a", "timeout_seconds": 30},
            session_id="s1",
            model_used="test",
        )
        assert not err
        res = json.loads(raw)
        assert res["ok"] is True
        assert res["username"] == "debian"
        assert res["host"] == "10.100.50.11"
        assert "<lab-ssh-key>" in res["stdout"]
        assert str(priv_key) not in res["stdout"]
        argv, sent_cmd, timeout = ssh_calls[-1]
        assert str(priv_key) in argv
        assert "debian@10.100.50.11" in argv
        assert sent_cmd == "uname -a"
        assert timeout == 30.0

        # Network defaults (bridge=vmbr1, vlan_tag=40) flow into new lab LXC and Cloud VMs.
        backend.vztmpl_items.append(
            {"volid": "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst"}
        )
        lxc_res = await orch.create_lxc(
            "vlan-ct", "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst", wait_seconds=0
        )
        assert lxc_res["vmid"] >= 9000
        assert "bridge=vmbr1" in backend.lxc_create_calls[0]["net0"]
        assert "tag=40" in backend.lxc_create_calls[0]["net0"]

        # Known hosts file entry for 10.100.50.11 is evicted when 9001 is destroyed.
        kh_file = secrets_dir / "neo_lab_known_hosts"
        kh_file.write_text(
            "10.100.50.11 ssh-ed25519 AAAA\n10.100.50.99 ssh-ed25519 BBBB\n", encoding="utf-8"
        )
        await orch.destroy_guest(9001, confirmed=True)
        remaining_kh = kh_file.read_text(encoding="utf-8")
        assert "10.100.50.11" not in remaining_kh
        assert "10.100.50.99" in remaining_kh

        # Worker import guard rejects arbitrary external or wrong-host HTTP URLs.
        with pytest.raises(PermissionError, match="running neo-lab worker IP"):
            await orch.import_from_lab_worker(
                source_vmid=lxc_res["vmid"],
                url="http://169.254.169.254/latest/meta-data.qcow2",
                filename="bad.qcow2",
                content_type="import",
            )
