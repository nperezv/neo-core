#!/usr/bin/env bash
# Backwards-compatible wrapper for creating the Debian 12 Ansible LXC template.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "${SCRIPT_DIR}/create-ansible-template.sh" ]; then
  exec bash "${SCRIPT_DIR}/create-ansible-template.sh" debian12 "$@"
fi

TMP_SCRIPT="$(mktemp)"
trap 'rm -f "$TMP_SCRIPT"' EXIT
curl -fsSL https://raw.githubusercontent.com/nperezv/neo-core/main/deploy/proxmox/create-ansible-template.sh -o "$TMP_SCRIPT"
exec bash "$TMP_SCRIPT" debian12 "$@"
