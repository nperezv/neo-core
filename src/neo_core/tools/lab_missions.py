"""Ephemeral Docker mission orchestrator running inside an isolated neo-lab VM."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import secrets
import shlex
from typing import Any

from neo_core.config import Settings
from neo_core.tools.proxmox_lab import ProxmoxLabOrchestrator, _sanitize_guest_name

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,36}$")
_MISSION_ID_RE = re.compile(r"^neo-mission-[a-z0-9][a-z0-9-]{1,36}$")
_URL_RE = re.compile(r"^https?://[^\s]+$")
_TPL_FILE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]+$")
_PROFILES = frozenset({"research", "download", "browser"})

_DEBIAN_DOCKERFILE = """\
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \\
    ca-certificates curl wget p7zip-full xz-utils unzip qemu-utils \\
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir httpx beautifulsoup4 pypdf
WORKDIR /work
"""

_ROCKY9_DOCKERFILE = """\
FROM rockylinux:9
RUN dnf install -y -q epel-release && \\
    dnf install -y -q --allowerasing \\
        python3.12 python3.12-pip p7zip p7zip-plugins qemu-img curl xz unzip tar && \\
    ln -sf /usr/bin/python3.12 /usr/local/bin/python3 && \\
    (command -v 7z >/dev/null 2>&1 || ln -sf /usr/bin/7za /usr/local/bin/7z) && \\
    python3 -m pip install --no-cache-dir httpx beautifulsoup4 pypdf && \\
    dnf clean all
WORKDIR /work
"""


def _base_image_spec(distro: str) -> tuple[str, str]:
    clean = distro.strip().lower()
    if clean.startswith(("rocky", "alma", "rhel", "centos")):
        return "neo-mission-base:rocky9", _ROCKY9_DOCKERFILE
    return "neo-mission-base:debian12", _DEBIAN_DOCKERFILE


_PLAYWRIGHT_DOWNLOAD_SCRIPT = """\
import base64, json, os, pathlib, sys
from playwright.sync_api import sync_playwright

cfg = json.loads(base64.b64decode(os.environ["NEO_FETCH_CFG"]).decode("utf-8"))
work = pathlib.Path("/work")
_DOM_MARKERS = ("g-recaptcha", "h-captcha", "cf-turnstile", "challenges.cloudflare.com")
_TEXT_MARKERS = ("verify you are human", "are you a robot", "complete the captcha")

def _exit_if_blocked(page):
    html_low = (page.content() or "").lower()
    text_low = (page.inner_text("body") or "").lower() if page.locator("body").count() else ""
    if any(m in html_low for m in _DOM_MARKERS) or any(m in text_low for m in _TEXT_MARKERS):
        print(json.dumps({"ok": False, "blocked_reason": "captcha_or_antibot", "url": page.url}))
        sys.exit(0)

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    ctx = browser.new_context(accept_downloads=True)
    page = ctx.new_page()
    page.goto(cfg["url"], wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(1500)
    _exit_if_blocked(page)
    for sel, val in (cfg.get("fields") or {}).items():
        page.fill(str(sel), str(val), timeout=10000)
    if cfg.get("submit_selector"):
        page.click(str(cfg["submit_selector"]), timeout=10000)
        page.wait_for_timeout(1500)
        _exit_if_blocked(page)
    dl_sel = cfg.get("download_selector") or "a[href$='.iso'], a[href$='.7z'], a[href$='.qcow2']"
    with page.expect_download(timeout=180000) as dl_info:
        page.click(str(dl_sel), timeout=15000)
    dl = dl_info.value
    suggested = pathlib.Path(dl.suggested_filename or "downloaded.bin").name
    dest = work / suggested
    dl.save_as(str(dest))
    print(json.dumps({"ok": True, "downloaded": dest.name, "size": dest.stat().st_size}))
    browser.close()
"""

_UNPACK_SCRIPT = """\
import json, os, pathlib, shutil, subprocess

work = pathlib.Path("/work")
raw_name = os.environ["NEO_DOWNLOADED_FILE"]
target_name = os.environ.get("NEO_TARGET_FILENAME", "").strip()
raw_path = work / raw_name

def _run(cmd):
    p = subprocess.run(cmd, cwd=work, capture_output=True, text=True, check=False)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout or f"cmd failed: {cmd}")[:600])
    return p.stdout

low = raw_name.lower()
if low.endswith(".7z") or low.endswith(".zip"):
    _run(["7z", "x", "-y", raw_name])
elif low.endswith((".tar.xz", ".tar.gz", ".tgz", ".tar.bz2")):
    _run(["tar", "-xf", raw_name])
elif low.endswith(".xz"):
    _run(["xz", "-d", "-k", "-f", raw_name])
elif low.endswith(".gz"):
    _run(["7z", "x", "-y", raw_name])

candidates = []
for p in work.rglob("*"):
    if not p.is_file() or p == raw_path:
        if p.is_file() and p.suffix.lower() in {".qcow2", ".raw", ".vmdk", ".iso", ".img"}:
            candidates.append(p)
    elif p.suffix.lower() in {".qcow2", ".raw", ".vmdk", ".iso", ".img"}:
        candidates.append(p)

if not candidates:
    raise RuntimeError("No .iso, .qcow2, .img, .raw, or .vmdk image found after extraction.")

picked = max(candidates, key=lambda p: p.stat().st_size)
ext = picked.suffix.lower()
if ext == ".img":
    info = json.loads(_run(["qemu-img", "info", "--output=json", str(picked)]))
    fmt = str(info.get("format") or "").lower()
    out_name = target_name or (picked.stem + ".qcow2")
    out_path = work / out_name
    if fmt == "qcow2":
        if picked != out_path:
            shutil.move(str(picked), str(out_path))
    else:
        _run(["qemu-img", "convert", "-f", fmt or "raw", "-O", "qcow2", str(picked), str(out_path)])
    picked = out_path
elif target_name and picked.name != target_name:
    out_path = work / target_name
    shutil.move(str(picked), str(out_path))
    picked = out_path

picked.chmod(0o644)
content_kind = "iso" if picked.suffix.lower() == ".iso" else "import"
result = {
    "ok": True,
    "filename": picked.name,
    "content_type": content_kind,
    "size": picked.stat().st_size,
}
print(json.dumps(result))
"""


class LabMissionManager:
    """Manages an isolated neo-lab Docker VM and ephemeral mission containers inside it."""

    def __init__(self, settings: Settings, pve_lab: ProxmoxLabOrchestrator) -> None:
        self._settings = settings
        self._pve_lab = pve_lab

    def worker_guest_name(self) -> str:
        """Return sanitized Proxmox guest name for the dedicated Docker worker VM."""
        return _sanitize_guest_name(
            self._settings.pve_lab_worker_name or "docker-worker",
            self._settings.pve_lab_pool,
        )

    @staticmethod
    def _sanitize_slug(raw_name: str) -> str:
        slug = re.sub(r"[^a-z0-9-]+", "-", raw_name.strip().lower()).strip("-")
        if not slug:
            slug = "task-" + secrets.token_hex(3)
        return slug[:28].rstrip("-")

    @staticmethod
    def validate_mission_id(mission_id: str) -> str:
        """Validate mission container name to isolate neo-mission-* targets."""
        clean = mission_id.strip()
        if not _MISSION_ID_RE.fullmatch(clean):
            raise ValueError(f"Invalid mission_id {mission_id!r}; expected 'neo-mission-<slug>'.")
        return clean

    async def _find_worker_guest(self) -> dict[str, Any] | None:
        target_name = self.worker_guest_name()
        listing = await self._pve_lab.list_cluster_guests(scope="lab")
        for guest in listing.get("guests") or []:
            if str(guest.get("name") or "") == target_name:
                return guest
        return None

    async def _ensure_worker_vm_running(self) -> dict[str, Any]:
        worker = await self._find_worker_guest()
        if worker is None:
            distro = self._settings.pve_lab_worker_distro.strip() or "rocky9"
            created = await self._pve_lab.create_cloud_vm(
                name=self._settings.pve_lab_worker_name or "docker-worker",
                distro=distro,
                disk_gb=self._settings.pve_lab_worker_disk_gb,
                cores=2,
                memory_mb=self._settings.pve_lab_worker_memory_mb,
                bridge=self._settings.pve_lab_bridge,
                vlan_tag=self._settings.pve_lab_vlan_tag,
                auto_ssh_key=True,
                start=True,
                wait_seconds=60.0,
            )
            vmid = int(created["vmid"])
            just_booted = True
        else:
            vmid = int(worker["vmid"])
            just_booted = str(worker.get("status") or "") != "running"
            if just_booted:
                await self._pve_lab.power_action(vmid, "start")
                await self._pve_lab._wait_guest_ready(vmid, wait_seconds=45.0)
        ifaces = await self._pve_lab.get_guest_interfaces(vmid)
        ips = ifaces.get("ipv4") or []
        if not ips:
            raise RuntimeError(
                f"Worker VMID {vmid} is running but has not acquired an IPv4 address yet."
            )
        if just_booted:
            await self._wait_ssh_ready(vmid)
        return {
            "vmid": vmid,
            "name": self.worker_guest_name(),
            "host": str(ips[0]),
            "newly_created": worker is None,
        }

    async def _wait_ssh_ready(self, vmid: int, *, attempts: int = 8) -> None:
        """Retry brief SSH probes while first-boot Cloud-Init finishes sshd startup."""
        for idx in range(attempts):
            try:
                probe = await self._pve_lab.ssh_exec(vmid, "true", timeout_seconds=12)
                if probe["ok"]:
                    return
                err_low = f"{probe.get('stderr', '')} {probe.get('stdout', '')}".lower()
                transient = any(
                    tok in err_low
                    for tok in ("refused", "timed out", "route", "banner", "reset", "255")
                )
                if not transient and probe["returncode"] != 255:
                    return
            except TimeoutError:
                pass
            if idx + 1 < attempts:
                await asyncio.sleep(4.0)

    async def bootstrap_worker(self, *, install_browser: bool = False) -> dict[str, Any]:
        """Ensure the neo-lab Docker worker VM exists, is running, and has mission images ready."""
        vm = await self._ensure_worker_vm_running()
        vmid = int(vm["vmid"])
        worker_distro = self._settings.pve_lab_worker_distro.strip() or "rocky9"
        base_image, base_dockerfile = _base_image_spec(worker_distro)
        df_b64 = base64.b64encode(base_dockerfile.encode("utf-8")).decode("ascii")
        browser_img = shlex.quote(self._settings.pve_lab_worker_browser_image.strip())
        pull_browser_cmd = (
            f"sudo docker image inspect {browser_img} >/dev/null 2>&1 "
            f"|| sudo docker pull {browser_img}"
            if install_browser
            else "true"
        )
        http_port = int(self._settings.pve_lab_worker_http_port)
        setup_script = "\n".join(
            [
                "set -e",
                "mkdir -p /var/tmp/neo-missions /var/tmp/neo-worker-build",
                "if ! command -v docker >/dev/null 2>&1 "
                "|| (! command -v 7z >/dev/null 2>&1 && ! command -v 7za >/dev/null 2>&1) "
                "|| ! command -v qemu-img >/dev/null 2>&1; then",
                "  if command -v cloud-init >/dev/null 2>&1; then",
                "    timeout 180 cloud-init status --wait >/dev/null 2>&1 || true",
                "  fi",
                "  for _w in $(seq 1 36); do",
                "    if ! pgrep -x dnf >/dev/null 2>&1 && ! pgrep -x yum >/dev/null 2>&1 "
                "&& ! pgrep -x rpm >/dev/null 2>&1 "
                "&& ! pgrep -x apt-get >/dev/null 2>&1 && ! pgrep -x dpkg >/dev/null 2>&1; then",
                "      break",
                "    fi",
                "    sleep 5",
                "  done",
                "  if command -v dnf >/dev/null 2>&1; then",
                "    sudo dnf install -y -q dnf-plugins-core epel-release",
                "    if [ ! -f /etc/yum.repos.d/docker-ce.repo ]; then",
                "      sudo dnf config-manager --add-repo "
                "https://download.docker.com/linux/rhel/docker-ce.repo >/dev/null",
                "    fi",
                "    sudo dnf install -y -q "
                "docker-ce docker-ce-cli containerd.io p7zip p7zip-plugins "
                "qemu-img curl python3 ca-certificates",
                "  else",
                "    export DEBIAN_FRONTEND=noninteractive",
                "    sudo apt-get update -qq",
                "    sudo apt-get install -y -qq "
                "docker.io p7zip-full qemu-utils curl python3 ca-certificates",
                "  fi",
                "fi",
                "sudo systemctl enable --now docker >/dev/null 2>&1 || sudo service docker start",
                "if command -v firewall-cmd >/dev/null 2>&1 "
                "&& sudo systemctl is-active --quiet firewalld; then",
                f"  sudo firewall-cmd --quiet --add-port={http_port}/tcp || true",
                f"  sudo firewall-cmd --quiet --permanent --add-port={http_port}/tcp || true",
                "fi",
                f"if ! sudo docker image inspect {base_image} >/dev/null 2>&1; then",
                f"  echo {shlex.quote(df_b64)} | base64 -d > /var/tmp/neo-worker-build/Dockerfile",
                f"  sudo docker build -q -t {base_image} /var/tmp/neo-worker-build",
                "fi",
                pull_browser_cmd,
                f"echo WORKER_READY=1 IMAGES={base_image}",
            ]
        )
        ssh_res = await self._pve_lab.ssh_exec(vmid, setup_script, timeout_seconds=420)
        if not ssh_res["ok"]:
            raise RuntimeError(
                f"Failed to bootstrap worker VM {vmid}: "
                f"{(ssh_res['stderr'] or ssh_res['stdout']).strip()}"
            )
        return {
            "ok": True,
            "vmid": vmid,
            "name": vm["name"],
            "worker_distro": worker_distro,
            "host": vm["host"],
            "base_image": base_image,
            "browser_ready": install_browser,
            "stdout": ssh_res["stdout"].strip(),
        }

    async def status(self) -> dict[str, Any]:
        """Inspect worker VM status, free temp storage, and active ephemeral containers."""
        worker = await self._find_worker_guest()
        if worker is None:
            return {
                "ok": True,
                "worker_exists": False,
                "worker_name": self.worker_guest_name(),
                "active_missions": [],
            }
        vmid = int(worker["vmid"])
        state = str(worker.get("status") or "unknown")
        if state != "running":
            return {
                "ok": True,
                "worker_exists": True,
                "vmid": vmid,
                "worker_name": worker["name"],
                "status": state,
                "active_missions": [],
            }
        probe = await self._pve_lab.ssh_exec(
            vmid,
            "sudo docker ps --filter 'name=^/neo-mission-' "
            "--format '{{.Names}}|{{.Status}}|{{.Image}}' 2>/dev/null || true\n"
            "echo '---DF---'\n"
            "df -BG --output=avail /var/tmp | tail -n 1",
            timeout_seconds=30,
        )
        lines = probe.get("stdout", "").splitlines()
        missions: list[dict[str, str]] = []
        free_gb = ""
        in_df = False
        for line in lines:
            if line.strip() == "---DF---":
                in_df = True
                continue
            if in_df:
                free_gb = line.strip()
            elif "|" in line:
                cname, cstatus, cimg = (line.split("|", 2) + ["", ""])[:3]
                missions.append({"mission_id": cname, "status": cstatus, "image": cimg})
        return {
            "ok": True,
            "worker_exists": True,
            "vmid": vmid,
            "worker_name": worker["name"],
            "host": probe.get("host", ""),
            "status": state,
            "free_var_tmp": free_gb,
            "active_missions": missions,
        }

    async def start_mission(
        self,
        name: str,
        *,
        profile: str = "research",
        command: str = "",
        timeout_seconds: int = 180,
    ) -> dict[str, Any]:
        """Start an isolated ephemeral Docker container, optionally running an initial command."""
        clean_profile = profile.strip().lower() or "research"
        if clean_profile not in _PROFILES:
            raise ValueError(f"Unsupported mission profile {profile!r}; use {sorted(_PROFILES)}.")
        need_browser = clean_profile == "browser"
        boot = await self.bootstrap_worker(install_browser=need_browser)
        vmid = int(boot["vmid"])

        slug = self._sanitize_slug(name)
        mission_id = f"neo-mission-{slug}-{secrets.token_hex(2)}"
        base_image = str(boot["base_image"])
        image = self._settings.pve_lab_worker_browser_image.strip() if need_browser else base_image
        shm_flag = "--shm-size=512m " if need_browser else ""
        work_dir = f"/var/tmp/neo-missions/{mission_id}"
        cmd = "\n".join(
            [
                "set -e",
                f"mkdir -p {shlex.quote(work_dir)} && chmod 700 {shlex.quote(work_dir)}",
                f"sudo docker run -d --rm --name {shlex.quote(mission_id)} "
                f"--memory 1024m --cpus 1.5 --pids-limit 256 "
                f"--security-opt no-new-privileges {shm_flag}"
                f"-v {shlex.quote(work_dir)}:/work:z -w /work {shlex.quote(image)} sleep 7200",
            ]
        )
        res = await self._pve_lab.ssh_exec(vmid, cmd, timeout_seconds=90)
        if not res["ok"]:
            raise RuntimeError(
                f"Could not launch ephemeral container {mission_id}: "
                f"{(res['stderr'] or res['stdout']).strip()}"
            )
        out: dict[str, Any] = {
            "ok": True,
            "vmid": vmid,
            "worker_name": boot["name"],
            "worker_distro": boot["worker_distro"],
            "host": boot["host"],
            "mission_id": mission_id,
            "profile": clean_profile,
            "image": image,
            "work_dir": work_dir,
        }
        if command.strip():
            exec_res = await self.exec_mission(mission_id, command, timeout_seconds=timeout_seconds)
            out["ok"] = exec_res["ok"]
            out["returncode"] = exec_res["returncode"]
            out["stdout"] = exec_res["stdout"]
            out["stderr"] = exec_res["stderr"]
            out["truncated"] = exec_res["truncated"]
        return out

    async def exec_mission(
        self, mission_id: str, command: str, *, timeout_seconds: int = 180
    ) -> dict[str, Any]:
        """Execute a command inside an active ephemeral Docker mission container."""
        clean_id = self.validate_mission_id(mission_id)
        clean_cmd = command.strip()
        if not clean_cmd:
            raise ValueError("Mission command must not be empty.")
        worker = await self._find_worker_guest()
        if worker is None or str(worker.get("status")) != "running":
            raise RuntimeError("Worker VM is not running; start a mission first.")
        vmid = int(worker["vmid"])
        cmd_b64 = base64.b64encode(clean_cmd.encode("utf-8")).decode("ascii")
        outer = (
            f"echo {shlex.quote(cmd_b64)} | base64 -d | "
            f"sudo docker exec -i {shlex.quote(clean_id)} sh -s"
        )
        res = await self._pve_lab.ssh_exec(
            vmid,
            outer,
            timeout_seconds=max(5, min(int(timeout_seconds), 600)),
        )
        return {
            "ok": res["ok"],
            "vmid": vmid,
            "host": res["host"],
            "mission_id": clean_id,
            "returncode": res["returncode"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
            "truncated": res["truncated"],
        }

    async def fetch_and_import_image(
        self,
        url: str,
        *,
        filename: str = "",
        storage: str = "local",
        browser_form: dict[str, Any] | None = None,
        keep_mission: bool = False,
    ) -> dict[str, Any]:
        """Download, optionally form-submit/unpack (.7z/.xz/.zip), and import into Proxmox."""
        clean_url = url.strip()
        if not _URL_RE.fullmatch(clean_url):
            raise ValueError("Image URL must use http:// or https:// without whitespace.")
        clean_target = filename.strip().rsplit("/", 1)[-1]
        if clean_target and not _TPL_FILE_RE.fullmatch(clean_target):
            raise ValueError(f"Invalid target image filename: {filename!r}")

        profile = "browser" if browser_form else "download"
        mission = await self.start_mission("img-fetch", profile=profile)
        mission_id = str(mission["mission_id"])
        vmid = int(mission["vmid"])
        worker_ip = str(mission["host"])
        http_pid = ""
        try:
            if browser_form:
                fetch_cfg = {
                    "url": clean_url,
                    "fields": browser_form.get("fields") or {},
                    "submit_selector": browser_form.get("submit_selector") or "",
                    "download_selector": browser_form.get("download_selector") or "",
                }
                cfg_b64 = base64.b64encode(json.dumps(fetch_cfg).encode("utf-8")).decode("ascii")
                script_b64 = base64.b64encode(_PLAYWRIGHT_DOWNLOAD_SCRIPT.encode("utf-8")).decode(
                    "ascii"
                )
                dl_res = await self.exec_mission(
                    mission_id,
                    "\n".join(
                        [
                            "set -e",
                            f"export NEO_FETCH_CFG={shlex.quote(cfg_b64)}",
                            f"echo {shlex.quote(script_b64)} | base64 -d | python3 -",
                        ]
                    ),
                    timeout_seconds=300,
                )
                if not dl_res["ok"]:
                    raise RuntimeError(
                        f"Browser download failed: {(dl_res['stderr'] or dl_res['stdout']).strip()}"
                    )
                parsed_dl = json.loads(dl_res["stdout"].strip().splitlines()[-1])
                if not parsed_dl.get("ok"):
                    return {
                        "ok": False,
                        "blocked_reason": parsed_dl.get("blocked_reason", "captcha_or_antibot"),
                        "url": parsed_dl.get("url", clean_url),
                        "message": (
                            "Web form presented a CAPTCHA or anti-bot gate; "
                            "user completion is required."
                        ),
                    }
                downloaded_name = str(parsed_dl["downloaded"])
            else:
                inferred = clean_url.split("?", 1)[0].rsplit("/", 1)[-1] or "downloaded.bin"
                safe_dl_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", inferred)
                dl_res = await self.exec_mission(
                    mission_id,
                    f"set -e; curl -fSL --max-time 600 -o {shlex.quote('/work/' + safe_dl_name)} "
                    f"{shlex.quote(clean_url)}; ls -l {shlex.quote('/work/' + safe_dl_name)}",
                    timeout_seconds=600,
                )
                if not dl_res["ok"]:
                    raise RuntimeError(
                        f"Image download failed: {(dl_res['stderr'] or dl_res['stdout']).strip()}"
                    )
                downloaded_name = safe_dl_name

            unpack_b64 = base64.b64encode(_UNPACK_SCRIPT.encode("utf-8")).decode("ascii")
            unpack_res = await self.exec_mission(
                mission_id,
                "\n".join(
                    [
                        "set -e",
                        f"export NEO_DOWNLOADED_FILE={shlex.quote(downloaded_name)}",
                        f"export NEO_TARGET_FILENAME={shlex.quote(clean_target)}",
                        f"echo {shlex.quote(unpack_b64)} | base64 -d | python3 -",
                    ]
                ),
                timeout_seconds=420,
            )
            if not unpack_res["ok"]:
                raise RuntimeError(
                    "Unpack/conversion failed: "
                    f"{(unpack_res['stderr'] or unpack_res['stdout']).strip()}"
                )
            unpacked = json.loads(unpack_res["stdout"].strip().splitlines()[-1])
            final_file = str(unpacked["filename"])
            content_kind = str(unpacked["content_type"])

            token = secrets.token_urlsafe(12)
            port = int(self._settings.pve_lab_worker_http_port)
            src_path = f"/var/tmp/neo-missions/{mission_id}/{final_file}"
            pid_file = f"/var/tmp/neo-missions/{mission_id}/http.pid"
            expected_path = f"/{token}/{final_file}"
            http_script = (
                "import http.server, os, shutil, socketserver\n"
                f"TARGET_PATH = {expected_path!r}\n"
                f"SRC_FILE = {src_path!r}\n"
                "class OneFileHandler(http.server.BaseHTTPRequestHandler):\n"
                "    def log_message(self, *args):\n"
                "        pass\n"
                "    def do_GET(self):\n"
                "        if self.path != TARGET_PATH:\n"
                "            self.send_error(404)\n"
                "            return\n"
                "        size = os.path.getsize(SRC_FILE)\n"
                "        self.send_response(200)\n"
                "        self.send_header('Content-Type', 'application/octet-stream')\n"
                "        self.send_header('Content-Length', str(size))\n"
                "        self.end_headers()\n"
                "        with open(SRC_FILE, 'rb') as fh:\n"
                "            shutil.copyfileobj(fh, self.wfile, 1024 * 1024)\n"
                "class ReusableTCP(socketserver.TCPServer):\n"
                "    allow_reuse_address = True\n"
                f"with ReusableTCP(({worker_ip!r}, {port}), OneFileHandler) as httpd:\n"
                "    httpd.serve_forever()\n"
            )
            http_b64 = base64.b64encode(http_script.encode("utf-8")).decode("ascii")
            serve_py = shlex.quote(f"/var/tmp/neo-missions/{mission_id}/serve.py")
            srv_cmd = "\n".join(
                [
                    "set -e",
                    f"echo {shlex.quote(http_b64)} | base64 -d > {serve_py}",
                    f"nohup python3 {serve_py} >/dev/null 2>&1 & echo $! | tee "
                    + shlex.quote(pid_file),
                ]
            )
            srv_res = await self._pve_lab.ssh_exec(vmid, srv_cmd, timeout_seconds=30)
            if not srv_res["ok"]:
                raise RuntimeError(f"Failed starting temp HTTP server: {srv_res['stderr']}")
            http_pid = srv_res["stdout"].strip().splitlines()[-1].strip()
            serve_url = f"http://{worker_ip}:{port}/{token}/{final_file}"

            imported = await self._pve_lab.import_from_lab_worker(
                source_vmid=vmid,
                url=serve_url,
                filename=final_file,
                content_type=content_kind,
                storage=storage,
            )
            return {
                "ok": True,
                "mission_id": mission_id,
                "worker_vmid": vmid,
                "downloaded": downloaded_name,
                **imported,
            }
        finally:
            if http_pid.isdigit():
                try:
                    await self._pve_lab.ssh_exec(
                        vmid, f"kill {int(http_pid)} >/dev/null 2>&1 || true", timeout_seconds=15
                    )
                except Exception:
                    pass
            if not keep_mission:
                try:
                    await self.close_mission(mission_id)
                except Exception:
                    pass

    async def close_mission(
        self,
        mission_id: str = "",
        *,
        all_missions: bool = False,
        shutdown_worker: bool = False,
    ) -> dict[str, Any]:
        """Destroy ephemeral mission container(s) and purge mission temporary workspace."""
        worker = await self._find_worker_guest()
        removed: list[str] = []
        vmid = int(worker["vmid"]) if worker else None
        if worker and str(worker.get("status")) == "running":
            if all_missions:
                cmd = (
                    "for c in $(sudo docker ps -a --filter 'name=^/neo-mission-' "
                    "--format '{{.Names}}'); do "
                    'sudo docker rm -f "$c" >/dev/null 2>&1 || true; '
                    'echo "$c"; done; '
                    "rm -rf /var/tmp/neo-missions/*"
                )
            else:
                clean_id = self.validate_mission_id(mission_id)
                work_dir = f"/var/tmp/neo-missions/{clean_id}"
                cmd = (
                    f"sudo docker rm -f {shlex.quote(clean_id)} >/dev/null 2>&1 || true; "
                    f"rm -rf {shlex.quote(work_dir)}; "
                    f"echo {shlex.quote(clean_id)}"
                )
            res = await self._pve_lab.ssh_exec(vmid, cmd, timeout_seconds=45)
            removed = [line.strip() for line in res["stdout"].splitlines() if line.strip()]
        worker_shutdown = False
        if shutdown_worker and worker and str(worker.get("status")) == "running":
            await self._pve_lab.power_action(int(worker["vmid"]), "shutdown")
            worker_shutdown = True
        return {
            "ok": True,
            "vmid": vmid,
            "removed_missions": removed,
            "worker_shutdown": worker_shutdown,
        }
