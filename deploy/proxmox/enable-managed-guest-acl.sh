#!/usr/bin/env bash
# Grant minimal non-destructive Proxmox VE ACLs on specific opted-in VMIDs (e.g. CT 106)
# so NEO (neo-lab@pve) can resize disks, update CPU/RAM, and manage snapshots when
# NEO_PVE_MANAGED_VMIDS includes those IDs, while NEVER granting VM.Allocate (destroy).
#
# Usage (run as root on the Proxmox VE host):
#   bash enable-managed-guest-acl.sh 106
#   bash enable-managed-guest-acl.sh 106 --with-power
#   bash enable-managed-guest-acl.sh 106 --storage local-lvm
#   bash enable-managed-guest-acl.sh 106 --revoke

set -euo pipefail

PVE_LAB_USER="${PVE_LAB_USER:-neo-lab@pve}"
NODE_NAME="${NODE_NAME:-$(hostname -s)}"
EXTRA_STORAGES=()
VMIDS=()
WITH_POWER="false"
REVOKE="false"

usage() {
  cat <<'EOF'
Usage: bash enable-managed-guest-acl.sh <VMID...> [options]

Options:
  --storage <id>   Also grant Datastore.AllocateSpace on this Proxmox storage ID
  --with-power     Include VM.PowerMgmt and VM.Snapshot.Rollback on /vms/<VMID>
  --revoke         Remove NeoManagedGuest ACL on /vms/<VMID>
  -h, --help       Show this help message

Example for CT 106 (pmadinf-neo01):
  bash enable-managed-guest-acl.sh 106
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --storage)
      [ "$#" -ge 2 ] || { echo "Missing value for --storage" >&2; exit 1; }
      EXTRA_STORAGES+=("$2")
      shift 2
      ;;
    --with-power)
      WITH_POWER="true"
      shift
      ;;
    --revoke)
      REVOKE="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      if [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 100 ]; then
        VMIDS+=("$1")
        shift
      else
        echo "Invalid argument or VMID: '$1' (VMIDs must be integers >= 100)" >&2
        usage
        exit 1
      fi
      ;;
  esac
done

if [ "${#VMIDS[@]}" -eq 0 ]; then
  usage
  exit 1
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this script as root on the Proxmox VE host." >&2
  exit 1
fi

if ! command -v pveum >/dev/null 2>&1; then
  echo "Command 'pveum' not found: run this on the Proxmox VE host (root@pve), not inside an LXC." >&2
  exit 1
fi

USER_EXISTS="$(pveum user list --output-format json | python3 -c "import json,sys; print('1' if any(u.get('userid')=='${PVE_LAB_USER}' for u in json.load(sys.stdin)) else '0')")"
if [ "$USER_EXISTS" != "1" ]; then
  echo "Proxmox user '${PVE_LAB_USER}' was not found." >&2
  exit 1
fi

# Collect any privsep=1 API tokens belonging to PVE_LAB_USER so ACLs cover both privsep=0 and privsep=1.
PRIVSEP_TOKENS=()
while IFS= read -r tok; do
  [ -n "$tok" ] && PRIVSEP_TOKENS+=("$tok")
done < <(pveum user token list "$PVE_LAB_USER" --output-format json | python3 -c "
import json, sys
for row in json.load(sys.stdin):
    if int(row.get('privsep') or 0) == 1 and row.get('tokenid'):
        print('${PVE_LAB_USER}!' + row['tokenid'])
")

apply_acl_role() {
  local path="$1"
  local role="$2"
  pveum acl modify "$path" --users "$PVE_LAB_USER" --roles "$role"
  for tok in "${PRIVSEP_TOKENS[@]}"; do
    pveum acl modify "$path" --tokens "$tok" --roles "$role"
  done
}

delete_acl_role() {
  local path="$1"
  local role="$2"
  pveum acl delete "$path" --users "$PVE_LAB_USER" --roles "$role" >/dev/null 2>&1 || true
  for tok in "${PRIVSEP_TOKENS[@]}"; do
    pveum acl delete "$path" --tokens "$tok" --roles "$role" >/dev/null 2>&1 || true
  done
}

if [ "$REVOKE" = "true" ]; then
  for vmid in "${VMIDS[@]}"; do
    echo "Revoking NeoManagedGuest ACL on /vms/${vmid} for ${PVE_LAB_USER} ..."
    delete_acl_role "/vms/${vmid}" "NeoManagedGuest"
  done
  echo "Done. Datastore roles were left untouched so neo-lab storage allocations remain intact."
  exit 0
fi

GUEST_PRIVS="VM.Audit VM.Config.Disk VM.Config.CPU VM.Config.Memory VM.Config.Options VM.Snapshot"
if [ "$WITH_POWER" = "true" ]; then
  GUEST_PRIVS="${GUEST_PRIVS} VM.PowerMgmt VM.Snapshot.Rollback"
fi

echo "[1/4] Creating/updating minimal Proxmox roles (no VM.Allocate) ..."
pveum role modify NeoManagedGuest --privs "$GUEST_PRIVS" >/dev/null 2>&1 \
  || pveum role add NeoManagedGuest --privs "$GUEST_PRIVS"

pveum role modify NeoManagedDatastore --privs "Datastore.Audit Datastore.AllocateSpace" >/dev/null 2>&1 \
  || pveum role add NeoManagedDatastore --privs "Datastore.Audit Datastore.AllocateSpace"

pveum role modify NeoManagedNodeAudit --privs "Sys.Audit" >/dev/null 2>&1 \
  || pveum role add NeoManagedNodeAudit --privs "Sys.Audit"

echo "[2/4] Ensuring task-status audit privilege on /nodes/${NODE_NAME} ..."
apply_acl_role "/nodes/${NODE_NAME}" "NeoManagedNodeAudit"

STORAGES_TO_GRANT=()
declare -A SEEN_STORAGE=()
for st in "${EXTRA_STORAGES[@]}"; do
  if [ -n "$st" ] && [ -z "${SEEN_STORAGE[$st]:-}" ]; then
    STORAGES_TO_GRANT+=("$st")
    SEEN_STORAGE["$st"]=1
  fi
done

echo "[3/4] Applying NeoManagedGuest ACLs and discovering attached storages ..."
for vmid in "${VMIDS[@]}"; do
  CFG_OUT=""
  if pct status "$vmid" >/dev/null 2>&1; then
    CFG_OUT="$(pct config "$vmid")"
  elif qm status "$vmid" >/dev/null 2>&1; then
    CFG_OUT="$(qm config "$vmid")"
  else
    echo "Guest VMID ${vmid} not found on node '${NODE_NAME}'." >&2
    exit 1
  fi

  apply_acl_role "/vms/${vmid}" "NeoManagedGuest"
  echo "  -> Granted '${GUEST_PRIVS}' on /vms/${vmid}"

  while IFS= read -r st; do
    if [ -n "$st" ] && [ -z "${SEEN_STORAGE[$st]:-}" ]; then
      STORAGES_TO_GRANT+=("$st")
      SEEN_STORAGE["$st"]=1
    fi
  done < <(python3 -c "
import re, sys
seen = set()
for line in sys.stdin:
    m = re.match(r'^(?:rootfs|mp\d+|scsi\d+|virtio\d+|sata\d+|ide\d+|nvme\d+):\s*([a-zA-Z0-9_.-]+):', line.strip())
    if m and m.group(1) not in seen:
        seen.add(m.group(1))
        print(m.group(1))
" <<< "$CFG_OUT")
done

if [ "${#STORAGES_TO_GRANT[@]}" -eq 0 ]; then
  STORAGES_TO_GRANT+=("local-lvm")
fi

for st in "${STORAGES_TO_GRANT[@]}"; do
  apply_acl_role "/storage/${st}" "NeoManagedDatastore"
  echo "  -> Granted 'Datastore.Audit Datastore.AllocateSpace' on /storage/${st}"
done

echo "[4/4] Effective ACL check:"
for vmid in "${VMIDS[@]}"; do
  echo "--- pveum user permissions ${PVE_LAB_USER} --path /vms/${vmid} ---"
  pveum user permissions "$PVE_LAB_USER" --path "/vms/${vmid}" || true
done

VMID_CSV="$(IFS=,; echo "${VMIDS[*]}")"
cat <<EOF

Proxmox ACLs updated successfully.
Next step inside pmadinf-neo01 (/opt/neo-core):
  1. Set in /opt/neo-core/.env:
       NEO_PVE_MANAGED_VMIDS=${VMID_CSV}
  2. Recreate neo-core:
       cd /opt/neo-core && git pull --ff-only && docker compose up -d neo-core
EOF
