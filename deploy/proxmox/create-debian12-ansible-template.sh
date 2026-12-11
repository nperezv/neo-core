#!/usr/bin/env bash
# Build an Ansible-ready Debian 12 LXC template on Proxmox VE (openssh-server + python3 + neo_lab_ed25519).
# Run directly on the Proxmox VE host as root (outside /pool/neo-lab so destroy_pool never touches it).

set -euo pipefail

TEMPLATE_VMID="${TEMPLATE_VMID:-8900}"
TEMPLATE_NAME="${TEMPLATE_NAME:-debian12-ansible}"
NEO_URL="${NEO_URL:-http://10.100.30.106:8080}"
STORAGE_POOL="${STORAGE_POOL:-local-lvm}"
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
BRIDGE="${BRIDGE:-vmbr0}"
PVE_LAB_USER="${PVE_LAB_USER:-neo-lab@pve}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this script as root on the Proxmox VE host." >&2
  exit 1
fi

if ! command -v pct >/dev/null 2>&1; then
  echo "Command 'pct' not found: run this script on the Proxmox VE host (root@pve), not inside pmadinf-neo01." >&2
  exit 1
fi

if pct status "$TEMPLATE_VMID" >/dev/null 2>&1; then
  echo "VMID $TEMPLATE_VMID already exists. Remove it first or pass TEMPLATE_VMID=<free_id>." >&2
  exit 1
fi

echo "[1/6] Fetching NEO lab SSH public key from ${NEO_URL}/v1/lab/ssh-key ..."
PUB_KEY="${PUB_KEY:-$(python3 -c "import json,urllib.request; print(json.load(urllib.request.urlopen('${NEO_URL}/v1/lab/ssh-key', timeout=10))['public_key'])")}"
if [ -z "$PUB_KEY" ]; then
  echo "Could not fetch neo_lab_ed25519 public key from NEO." >&2
  exit 1
fi

echo "[2/6] Checking Debian 12 LXC appliance on ${TEMPLATE_STORAGE} ..."
pveam update >/dev/null
DEBIAN_TEMPLATE="$(pveam list "$TEMPLATE_STORAGE" | awk '/debian-12-standard/ {print $1; exit}')"
if [ -z "$DEBIAN_TEMPLATE" ]; then
  DEBIAN_PKG="$(pveam available --section system | awk '/debian-12-standard/ {print $2; exit}')"
  if [ -z "$DEBIAN_PKG" ]; then
    echo "Unable to find debian-12-standard in pveam catalog." >&2
    exit 1
  fi
  pveam download "$TEMPLATE_STORAGE" "$DEBIAN_PKG"
  DEBIAN_TEMPLATE="$(pveam list "$TEMPLATE_STORAGE" | awk '/debian-12-standard/ {print $1; exit}')"
fi

echo "[3/6] Creating temporary CT ${TEMPLATE_VMID} (${TEMPLATE_NAME}) ..."
pct create "$TEMPLATE_VMID" "$DEBIAN_TEMPLATE" \
  --hostname "$TEMPLATE_NAME" \
  --cores 1 \
  --memory 512 \
  --swap 256 \
  --rootfs "${STORAGE_POOL}:4" \
  --net0 "name=eth0,bridge=${BRIDGE},ip=dhcp" \
  --unprivileged 1 \
  --features nesting=1 \
  --ostype debian

cleanup_on_err() {
  pct stop "$TEMPLATE_VMID" >/dev/null 2>&1 || true
}
trap cleanup_on_err ERR

pct start "$TEMPLATE_VMID"

echo "[4/6] Waiting for DHCP networking and installing openssh-server + python3 ..."
for _ in $(seq 1 20); do
  if pct exec "$TEMPLATE_VMID" -- getent hosts deb.debian.org >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

pct exec "$TEMPLATE_VMID" -- env DEBIAN_FRONTEND=noninteractive apt-get update
pct exec "$TEMPLATE_VMID" -- env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  openssh-server python3 sudo ca-certificates

echo "[5/6] Configuring SSH key access and first-boot host key regeneration ..."
pct exec "$TEMPLATE_VMID" -- mkdir -p /root/.ssh
pct exec "$TEMPLATE_VMID" -- chmod 700 /root/.ssh
printf '%s\n' "$PUB_KEY" | pct exec "$TEMPLATE_VMID" -- tee /root/.ssh/authorized_keys >/dev/null
pct exec "$TEMPLATE_VMID" -- chmod 600 /root/.ssh/authorized_keys

pct exec "$TEMPLATE_VMID" -- tee /etc/ssh/sshd_config.d/90-neo-lab.conf >/dev/null <<'EOF'
PermitRootLogin prohibit-password
PasswordAuthentication no
PubkeyAuthentication yes
EOF

pct exec "$TEMPLATE_VMID" -- tee /etc/systemd/system/ssh-keygen-firstboot.service >/dev/null <<'EOF'
[Unit]
Description=Regenerate OpenSSH host keys on first boot
Before=ssh.service
ConditionPathExists=!/etc/ssh/ssh_host_ed25519_key

[Service]
Type=oneshot
ExecStart=/usr/bin/ssh-keygen -A

[Install]
WantedBy=multi-user.target
EOF

pct exec "$TEMPLATE_VMID" -- systemctl enable ssh
pct exec "$TEMPLATE_VMID" -- systemctl enable ssh-keygen-firstboot.service
pct exec "$TEMPLATE_VMID" -- apt-get clean
pct exec "$TEMPLATE_VMID" -- rm -f /etc/ssh/ssh_host_*
pct exec "$TEMPLATE_VMID" -- truncate -s 0 /etc/machine-id
pct exec "$TEMPLATE_VMID" -- rm -f /var/lib/dbus/machine-id

echo "[6/6] Converting VMID ${TEMPLATE_VMID} into Proxmox template ..."
pct stop "$TEMPLATE_VMID"
pct template "$TEMPLATE_VMID"

if pveum user list | awk '{print $1}' | grep -qx "$PVE_LAB_USER"; then
  pveum acl modify "/vms/${TEMPLATE_VMID}" --users "$PVE_LAB_USER" --roles PVETemplateUser || true
fi

echo "Done: template ${TEMPLATE_VMID} (${TEMPLATE_NAME}) is ready for pve_lab_provision clone."
