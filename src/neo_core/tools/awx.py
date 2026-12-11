"""Read-only AWX REST API client, idempotent Ansible auditor, and Survey scaffolder."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import yaml

from neo_core.config import Settings
from neo_core.tools.workspace import WorkspaceWorkshop

_MAX_LOG_CHARS = 16_000
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")
_SECRET_KEY_RE = re.compile(
    r"(password|passwd|secret|token|api_key|private_key|become_pass|ssh_pass|vault_pass)",
    re.IGNORECASE,
)
_SECRET_LINE_RE = re.compile(
    r"(?i)(password|passwd|secret|token|api_key|become_pass|ssh_pass)\s*[:=]\s*(['\"]?)([^'\"\s#]+)"
)

_SHORT_BUILTIN_MODULES: frozenset[str] = frozenset(
    {
        "apt",
        "blockinfile",
        "command",
        "copy",
        "dnf",
        "file",
        "get_url",
        "git",
        "group",
        "lineinfile",
        "package",
        "pip",
        "raw",
        "service",
        "shell",
        "stat",
        "systemd",
        "template",
        "uri",
        "user",
        "yum",
    }
)
_SHELL_MODULES: frozenset[str] = frozenset(
    {
        "shell",
        "command",
        "raw",
        "ansible.builtin.shell",
        "ansible.builtin.command",
        "ansible.builtin.raw",
    }
)
_PACKAGE_MODULES: frozenset[str] = frozenset(
    {
        "apt",
        "dnf",
        "yum",
        "package",
        "pip",
        "ansible.builtin.apt",
        "ansible.builtin.dnf",
        "ansible.builtin.yum",
        "ansible.builtin.package",
        "ansible.builtin.pip",
    }
)
_TASK_IGNORE_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "when",
        "register",
        "changed_when",
        "failed_when",
        "notify",
        "tags",
        "become",
        "become_user",
        "loop",
        "with_items",
        "vars",
        "environment",
        "ignore_errors",
        "check_mode",
        "delegate_to",
        "run_once",
        "block",
        "rescue",
        "always",
        "no_log",
        "retries",
        "delay",
        "until",
        "args",
        "listen",
    }
)
_SUPPORTED_SURVEY_TYPES: frozenset[str] = frozenset(
    {"text", "textarea", "password", "integer", "float", "multiplechoice", "multiselect"}
)


class _AnsibleSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader supporting Ansible !vault encrypted scalar tags."""


def _vault_tag_constructor(loader: yaml.Loader, node: yaml.ScalarNode) -> str:
    value = loader.construct_scalar(node)
    return value if str(value).strip().startswith("$ANSIBLE_VAULT") else "$ANSIBLE_VAULT;ENCRYPTED"


_AnsibleSafeLoader.add_constructor("!vault", _vault_tag_constructor)


def _is_safe_secret_placeholder(value: Any) -> bool:
    if value is None:
        return True
    raw = str(value).strip()
    if not raw:
        return True
    if raw.startswith("$ANSIBLE_VAULT"):
        return True
    if "{{" in raw and "}}" in raw:
        return True
    if raw.lower() in {"changeme", "replace_me", "<vault>", "redacted"}:
        return True
    return False


def _redact_mapping(data: Any) -> Any:
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for k, v in data.items():
            if _SECRET_KEY_RE.search(str(k)) and not _is_safe_secret_placeholder(v):
                out[k] = "***REDACTED***"
            else:
                out[k] = _redact_mapping(v)
        return out
    if isinstance(data, list):
        return [_redact_mapping(item) for item in data]
    return data


def _sanitize_vars_blob(raw_vars: str) -> Any:
    text = (raw_vars or "").strip()
    if not text:
        return {}
    if text.startswith("$ANSIBLE_VAULT"):
        return {"encrypted": True, "format": "ansible_vault"}
    try:
        parsed = yaml.load(text, Loader=_AnsibleSafeLoader)
        return _redact_mapping(parsed)
    except Exception:
        return _SECRET_LINE_RE.sub(lambda m: f"{m.group(1)}={m.group(2)}***REDACTED***", text)


class AWXClient:
    """Strictly read-only (HTTP GET) client for an AWX / Ansible Automation Controller API."""

    def __init__(self, settings: Settings, *, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._external_client = client

    def _base_api_url(self) -> str:
        base = self._settings.awx_url.strip().rstrip("/")
        if not base:
            raise RuntimeError("AWX URL is not configured (missing NEO_AWX_URL in .env).")
        if base.endswith("/api/v2"):
            return base
        if base.endswith("/api"):
            return f"{base}/v2"
        return f"{base}/api/v2"

    def _auth_kwargs(self) -> tuple[dict[str, str], httpx.Auth | None]:
        headers = {"Accept": "application/json"}
        token = self._settings.awx_token.strip()
        if token and "replace" not in token.lower() and "reemplazar" not in token.lower():
            headers["Authorization"] = f"Bearer {token}"
            return headers, None
        if self._settings.awx_username.strip() and self._settings.awx_password.strip():
            return headers, httpx.BasicAuth(
                self._settings.awx_username.strip(),
                self._settings.awx_password.strip(),
            )
        raise RuntimeError(
            "AWX credentials not configured (set NEO_AWX_TOKEN or username/password in .env)."
        )

    async def _get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        expect_json: bool = True,
    ) -> Any:
        url = f"{self._base_api_url()}/{path.lstrip('/')}"
        headers, auth = self._auth_kwargs()
        if not expect_json:
            headers["Accept"] = "text/plain"

        if self._external_client is not None:
            resp = await self._external_client.get(
                url, params=params, headers=headers, auth=auth
            )
            resp.raise_for_status()
            return resp.json() if expect_json else resp.text

        async with httpx.AsyncClient(
            verify=self._settings.awx_verify_ssl,
            timeout=self._settings.awx_timeout_seconds,
        ) as client:
            resp = await client.get(url, params=params, headers=headers, auth=auth)
            resp.raise_for_status()
            return resp.json() if expect_json else resp.text

    async def ping(self) -> dict[str, Any]:
        """Query /api/v2/ping/ to verify AWX version, active node, and instance capacity."""
        data = await self._get("/ping/")
        return {
            "ok": True,
            "ha": bool(data.get("ha")),
            "version": data.get("version", ""),
            "active_node": data.get("active_node", ""),
            "instances": [
                {
                    "node": inst.get("node", ""),
                    "node_type": inst.get("node_type", ""),
                    "capacity": inst.get("capacity", 0),
                    "heartbeat": inst.get("heartbeat", ""),
                }
                for inst in data.get("instances", [])
            ],
        }

    async def list_job_templates(self, *, search: str = "", limit: int = 25) -> dict[str, Any]:
        """List AWX job templates with playbook, inventory, and survey metadata."""
        params: dict[str, Any] = {"page_size": max(1, min(int(limit), 50)), "order_by": "name"}
        if search.strip():
            params["search"] = search.strip()
        data = await self._get("/job_templates/", params=params)
        items = []
        for row in data.get("results", []):
            sf = row.get("summary_fields") or {}
            items.append(
                {
                    "id": row.get("id"),
                    "name": row.get("name", ""),
                    "description": row.get("description", ""),
                    "job_type": row.get("job_type", ""),
                    "playbook": row.get("playbook", ""),
                    "inventory": (sf.get("inventory") or {}).get("name", row.get("inventory")),
                    "project": (sf.get("project") or {}).get("name", row.get("project")),
                    "survey_enabled": bool(row.get("survey_enabled")),
                    "ask_variables_on_launch": bool(row.get("ask_variables_on_launch")),
                }
            )
        return {"ok": True, "count": data.get("count", len(items)), "templates": items}

    async def get_job_template_detail(self, template_id: int) -> dict[str, Any]:
        """Inspect one AWX job template including redacted extra_vars and survey fields."""
        tid = int(template_id)
        row = await self._get(f"/job_templates/{tid}/")
        sf = row.get("summary_fields") or {}
        survey: dict[str, Any] | None = None
        if row.get("survey_enabled"):
            raw_survey = await self._get(f"/job_templates/{tid}/survey_spec/")
            sanitized_spec = []
            for q in raw_survey.get("spec", []):
                q_type = q.get("type", "text")
                sanitized_spec.append(
                    {
                        "question_name": q.get("question_name", ""),
                        "variable": q.get("variable", ""),
                        "type": q_type,
                        "required": bool(q.get("required", False)),
                        "default": "***MASKED***" if q_type == "password" else q.get("default", ""),
                        "choices": q.get("choices", ""),
                    }
                )
            survey = {
                "name": raw_survey.get("name", ""),
                "description": raw_survey.get("description", ""),
                "spec": sanitized_spec,
            }

        return {
            "ok": True,
            "template": {
                "id": row.get("id"),
                "name": row.get("name", ""),
                "description": row.get("description", ""),
                "job_type": row.get("job_type", ""),
                "playbook": row.get("playbook", ""),
                "limit": row.get("limit", ""),
                "verbosity": row.get("verbosity", 0),
                "inventory": (sf.get("inventory") or {}).get("name", row.get("inventory")),
                "project": (sf.get("project") or {}).get("name", row.get("project")),
                "extra_vars": _sanitize_vars_blob(str(row.get("extra_vars", ""))),
                "survey_enabled": bool(row.get("survey_enabled")),
                "survey": survey,
            },
        }

    async def list_inventories(self, *, search: str = "", limit: int = 25) -> dict[str, Any]:
        """List AWX inventories and host failure counts."""
        params: dict[str, Any] = {"page_size": max(1, min(int(limit), 50)), "order_by": "name"}
        if search.strip():
            params["search"] = search.strip()
        data = await self._get("/inventories/", params=params)
        items = []
        for row in data.get("results", []):
            sf = row.get("summary_fields") or {}
            items.append(
                {
                    "id": row.get("id"),
                    "name": row.get("name", ""),
                    "organization": (sf.get("organization") or {}).get("name", ""),
                    "total_hosts": row.get("total_hosts", 0),
                    "hosts_with_active_failures": row.get("hosts_with_active_failures", 0),
                    "variables": _sanitize_vars_blob(str(row.get("variables", ""))),
                }
            )
        return {"ok": True, "count": data.get("count", len(items)), "inventories": items}

    async def list_inventory_hosts(
        self, inventory_id: int, *, search: str = "", limit: int = 50
    ) -> dict[str, Any]:
        """List hosts belonging to a specific AWX inventory."""
        params: dict[str, Any] = {"page_size": max(1, min(int(limit), 100)), "order_by": "name"}
        if search.strip():
            params["search"] = search.strip()
        data = await self._get(f"/inventories/{int(inventory_id)}/hosts/", params=params)
        hosts = [
            {
                "id": h.get("id"),
                "name": h.get("name", ""),
                "enabled": bool(h.get("enabled", True)),
                "has_active_failures": bool(h.get("has_active_failures", False)),
                "description": h.get("description", ""),
            }
            for h in data.get("results", [])
        ]
        return {"ok": True, "count": data.get("count", len(hosts)), "hosts": hosts}

    async def list_projects(self, *, search: str = "", limit: int = 25) -> dict[str, Any]:
        """List AWX SCM projects, branches, and sync status."""
        params: dict[str, Any] = {"page_size": max(1, min(int(limit), 50)), "order_by": "name"}
        if search.strip():
            params["search"] = search.strip()
        data = await self._get("/projects/", params=params)
        projects = [
            {
                "id": p.get("id"),
                "name": p.get("name", ""),
                "scm_type": p.get("scm_type", ""),
                "scm_url": p.get("scm_url", ""),
                "scm_branch": p.get("scm_branch", ""),
                "status": p.get("status", ""),
                "last_job_run": p.get("last_job_run"),
            }
            for p in data.get("results", [])
        ]
        return {"ok": True, "count": data.get("count", len(projects)), "projects": projects}

    async def list_jobs(self, *, status: str = "", limit: int = 20) -> dict[str, Any]:
        """List recent AWX playbook job runs, optionally filtered by status."""
        params: dict[str, Any] = {"page_size": max(1, min(int(limit), 50)), "order_by": "-id"}
        if status.strip():
            params["status"] = status.strip().lower()
        data = await self._get("/jobs/", params=params)
        jobs = [
            {
                "id": j.get("id"),
                "name": j.get("name", ""),
                "status": j.get("status", ""),
                "failed": bool(j.get("failed", False)),
                "playbook": j.get("playbook", ""),
                "started": j.get("started"),
                "finished": j.get("finished"),
                "elapsed": j.get("elapsed"),
            }
            for j in data.get("results", [])
        ]
        return {"ok": True, "count": data.get("count", len(jobs)), "jobs": jobs}

    async def get_job_log(self, job_id: int, *, tail_lines: int = 120) -> dict[str, Any]:
        """Fetch metadata and bounded stdout tail for one AWX job."""
        jid = int(job_id)
        meta = await self._get(f"/jobs/{jid}/")
        stdout_raw = await self._get(
            f"/jobs/{jid}/stdout/", params={"format": "txt"}, expect_json=False
        )
        lines = str(stdout_raw).splitlines()
        keep = max(10, min(int(tail_lines), 300))
        truncated = len(lines) > keep
        excerpt = "\n".join(lines[-keep:])
        if len(excerpt) > _MAX_LOG_CHARS:
            excerpt = excerpt[-_MAX_LOG_CHARS:]
            truncated = True
        return {
            "ok": True,
            "job": {
                "id": meta.get("id"),
                "name": meta.get("name", ""),
                "status": meta.get("status", ""),
                "failed": bool(meta.get("failed", False)),
                "playbook": meta.get("playbook", ""),
                "started": meta.get("started"),
                "finished": meta.get("finished"),
                "elapsed": meta.get("elapsed"),
            },
            "stdout_tail": excerpt,
            "total_lines": len(lines),
            "truncated": truncated,
        }


def _scan_dict_for_secrets(
    mapping: dict[str, Any], *, location: str, findings: list[dict[str, str]]
) -> None:
    for key, val in mapping.items():
        if isinstance(val, dict):
            _scan_dict_for_secrets(val, location=f"{location}.{key}", findings=findings)
            continue
        if _SECRET_KEY_RE.search(str(key)) and not _is_safe_secret_placeholder(val):
            findings.append(
                {
                    "severity": "high",
                    "rule": "plaintext-secret",
                    "location": f"{location}.{key}",
                    "message": (
                        f"Variable {key!r} appears to contain a plaintext secret; move it to "
                        "Ansible Vault (vault_*) or an AWX password Survey."
                    ),
                }
            )


def _detect_task_module(task: dict[str, Any]) -> str:
    for key in task:
        if key in _TASK_IGNORE_KEYS:
            continue
        return str(key)
    return ""


def _audit_task_list(
    tasks: Any, *, scope: str, findings: list[dict[str, str]]
) -> None:
    if not isinstance(tasks, list):
        return
    for idx, task in enumerate(tasks, start=1):
        if not isinstance(task, dict):
            continue
        label = str(task.get("name") or f"task #{idx}")
        loc = f"{scope} -> {label}"

        if not task.get("name"):
            findings.append(
                {
                    "severity": "warning",
                    "rule": "unnamed-task",
                    "location": loc,
                    "message": "Task lacks a descriptive 'name:' field.",
                }
            )

        for nested_key in ("block", "rescue", "always"):
            if nested_key in task:
                _audit_task_list(
                    task[nested_key], scope=f"{loc}.{nested_key}", findings=findings
                )

        if isinstance(task.get("vars"), dict):
            _scan_dict_for_secrets(task["vars"], location=f"{loc}.vars", findings=findings)
        if isinstance(task.get("environment"), dict):
            _scan_dict_for_secrets(
                task["environment"], location=f"{loc}.environment", findings=findings
            )

        module = _detect_task_module(task)
        if not module:
            continue

        short_mod = module.split(".")[-1]
        if module in _SHORT_BUILTIN_MODULES:
            findings.append(
                {
                    "severity": "warning",
                    "rule": "fqcn-builtins",
                    "location": loc,
                    "message": f"Use FQCN 'ansible.builtin.{module}' instead of '{module}'.",
                }
            )

        args = task.get(module)
        if isinstance(args, dict):
            _scan_dict_for_secrets(args, location=f"{loc}.{short_mod}", findings=findings)

        if module in _SHELL_MODULES:
            args_dict = args if isinstance(args, dict) else {}
            task_args = task.get("args") if isinstance(task.get("args"), dict) else {}
            has_guard = bool(
                task.get("changed_when") is not None
                or args_dict.get("creates")
                or args_dict.get("removes")
                or task_args.get("creates")
                or task_args.get("removes")
            )
            if not has_guard:
                findings.append(
                    {
                        "severity": "warning",
                        "rule": "no-idempotent-shell-guard",
                        "location": loc,
                        "message": (
                            f"'{module}' has no 'creates', 'removes', or 'changed_when'; prefer a "
                            "native idempotent module or add changed_when/creates."
                        ),
                    }
                )

        if module in _PACKAGE_MODULES and isinstance(args, dict):
            if str(args.get("state", "")).strip().lower() == "latest":
                findings.append(
                    {
                        "severity": "info",
                        "rule": "package-latest",
                        "location": loc,
                        "message": (
                            "Package task uses state='latest'; prefer 'present' or pinned versions."
                        ),
                    }
                )


def audit_ansible_playbook(content: str, *, source_name: str = "playbook.yml") -> dict[str, Any]:
    """Audit Ansible YAML for syntax, Vault secrets, FQCNs, and idempotency risks."""
    raw = (content or "").strip("\r\n")
    if not raw.strip():
        raise ValueError("Playbook YAML content must be non-empty.")

    if raw.lstrip().startswith("$ANSIBLE_VAULT;"):
        return {
            "ok": True,
            "source": source_name,
            "valid_yaml": True,
            "encrypted_vault": True,
            "findings": [],
            "summary": {"high": 0, "warning": 0, "info": 0},
            "idempotent_ready": True,
        }

    try:
        doc = yaml.load(raw, Loader=_AnsibleSafeLoader)
    except yaml.YAMLError as exc:
        return {
            "ok": False,
            "source": source_name,
            "valid_yaml": False,
            "findings": [
                {
                    "severity": "high",
                    "rule": "yaml-syntax",
                    "location": source_name,
                    "message": f"Invalid YAML syntax: {exc}",
                }
            ],
            "summary": {"high": 1, "warning": 0, "info": 0},
            "idempotent_ready": False,
        }

    findings: list[dict[str, str]] = []
    if isinstance(doc, dict):
        _scan_dict_for_secrets(doc, location=source_name, findings=findings)
    elif isinstance(doc, list):
        for p_idx, play in enumerate(doc, start=1):
            if not isinstance(play, dict):
                findings.append(
                    {
                        "severity": "high",
                        "rule": "invalid-play",
                        "location": f"play #{p_idx}",
                        "message": "Playbook list entries must be play mappings.",
                    }
                )
                continue
            play_label = str(play.get("name") or f"play #{p_idx}")
            if not play.get("name"):
                findings.append(
                    {
                        "severity": "warning",
                        "rule": "unnamed-play",
                        "location": play_label,
                        "message": "Play should include a descriptive 'name:'.",
                    }
                )
            if isinstance(play.get("vars"), dict):
                _scan_dict_for_secrets(
                    play["vars"], location=f"{play_label}.vars", findings=findings
                )
            for section in ("pre_tasks", "tasks", "post_tasks", "handlers"):
                if section in play:
                    _audit_task_list(
                        play[section], scope=f"{play_label}.{section}", findings=findings
                    )
    else:
        findings.append(
            {
                "severity": "high",
                "rule": "unexpected-root",
                "location": source_name,
                "message": "Expected a YAML list of plays or mapping of variables.",
            }
        )

    counts = {
        "high": sum(1 for f in findings if f["severity"] == "high"),
        "warning": sum(1 for f in findings if f["severity"] == "warning"),
        "info": sum(1 for f in findings if f["severity"] == "info"),
    }
    shell_warnings = any(f["rule"] == "no-idempotent-shell-guard" for f in findings)
    return {
        "ok": True,
        "source": source_name,
        "valid_yaml": True,
        "encrypted_vault": False,
        "findings": findings,
        "summary": counts,
        "idempotent_ready": counts["high"] == 0 and not shell_warnings,
    }


def scaffold_awx_bundle(
    workshop: WorkspaceWorkshop,
    *,
    slug: str,
    name: str,
    hosts: str = "all",
    description: str = "",
    survey_vars: list[dict[str, Any]] | None = None,
    become: bool = True,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Generate an idempotent AWX playbook + survey_spec.json + Vault template in workspace."""
    clean_slug = slug.strip().lower()
    if not _SLUG_RE.fullmatch(clean_slug):
        raise ValueError(
            "Invalid slug; use 2-49 lowercase letters, digits, '-' or '_' "
            "starting with alphanumeric."
        )
    if not name.strip():
        raise ValueError("Template/playbook name must be non-empty.")

    spec_entries: list[dict[str, Any]] = []
    assert_clauses: list[str] = []
    vault_examples: dict[str, str] = {"vault_awx_api_token": "replace-with-vault-secret"}

    for idx, item in enumerate(survey_vars or [], start=1):
        var_name = str(item.get("variable", "")).strip()
        if not var_name or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", var_name):
            raise ValueError(f"Invalid survey variable identifier at index {idx}: {var_name!r}")
        q_type = str(item.get("type", "text")).strip().lower()
        if q_type not in _SUPPORTED_SURVEY_TYPES:
            raise ValueError(f"Unsupported AWX survey field type: {q_type!r}")
        required = bool(item.get("required", True))
        spec_entry: dict[str, Any] = {
            "question_name": str(item.get("question_name") or var_name.replace("_", " ").title()),
            "question_description": str(item.get("question_description", "")),
            "required": required,
            "type": q_type,
            "variable": var_name,
            "min": item.get("min", 0),
            "max": item.get("max", 1024),
            "default": "" if q_type == "password" else item.get("default", ""),
            "choices": item.get("choices", ""),
        }
        spec_entries.append(spec_entry)
        if required:
            assert_clauses.append(f"{var_name} is defined")
            if q_type in {"text", "textarea", "password"}:
                assert_clauses.append(f"({var_name} | string | length) > 0")

    survey_doc = {
        "name": f"{name.strip()} Survey",
        "description": description.strip() or f"AWX Survey inputs for {name.strip()}",
        "spec": spec_entries,
    }

    playbook_obj: dict[str, Any] = {
        "name": name.strip(),
        "hosts": hosts.strip() or "all",
        "become": bool(become),
        "gather_facts": True,
    }
    if assert_clauses:
        playbook_obj["pre_tasks"] = [
            {
                "name": "Validate required AWX survey variables",
                "ansible.builtin.assert": {
                    "that": assert_clauses,
                    "fail_msg": "Missing required AWX survey parameters.",
                },
            }
        ]
    playbook_obj["tasks"] = [
        {
            "name": "Verify target connectivity and facts cleanly",
            "ansible.builtin.debug": {
                "msg": (
                    "Host {{ inventory_hostname }} "
                    "({{ ansible_distribution | default('Linux') }}) ready."
                )
            },
        },
        {
            "name": "Apply idempotent changes cleanly",
            "block": [
                {
                    "name": "Placeholder idempotent configuration step",
                    "ansible.builtin.meta": "noop",
                }
            ],
            "rescue": [
                {
                    "name": "Report failure details without leaking secrets",
                    "ansible.builtin.fail": {
                        "msg": "Task failed on {{ inventory_hostname }}; check AWX job output."
                    },
                }
            ],
        },
    ]

    base_dir = f"ansible/{clean_slug}"
    playbook_yaml = (
        "---\n"
        "# Encrypt Vault secrets into group_vars/all/vault.yml before AWX deployment.\n"
        + yaml.safe_dump([playbook_obj], sort_keys=False, allow_unicode=True)
    )
    survey_json = json.dumps(survey_doc, indent=2, ensure_ascii=False) + "\n"
    vault_yaml = (
        "# Encrypt real copy with: ansible-vault encrypt group_vars/all/vault.yml\n"
        + yaml.safe_dump(vault_examples, sort_keys=False, allow_unicode=True)
    )

    p1 = workshop.write_file(f"{base_dir}/playbook.yml", playbook_yaml, overwrite=overwrite)
    p2 = workshop.write_file(f"{base_dir}/survey_spec.json", survey_json, overwrite=overwrite)
    p3 = workshop.write_file(
        f"{base_dir}/group_vars/all/vault.example.yml", vault_yaml, overwrite=overwrite
    )
    audit = audit_ansible_playbook(playbook_yaml, source_name=f"{base_dir}/playbook.yml")
    return {
        "ok": True,
        "directory": base_dir,
        "files": [p1["path"], p2["path"], p3["path"]],
        "audit": audit,
    }
