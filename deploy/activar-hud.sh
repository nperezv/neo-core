#!/bin/sh
# One NEO service, two listeners. Never source the deployment's .env in a shell.
set -eu
cd "$(dirname "$0")/.."
if [ ! -f .env ]; then
    echo "Falta el .env de esta instalación." >&2
    exit 1
fi
ip=${1:-}
if ! printf '%s\n' "$ip" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$' ||
   [ "$(printf '%s' "$ip" | tr -cd '0123456789.')" != "$ip" ]; then
    echo "Uso: sh deploy/activar-hud.sh IP_PRIVADA_DEL_SERVIDOR" >&2
    exit 1
fi
# Do not replace custom Compose settings, even if a different file has higher precedence.
if [ -n "${COMPOSE_FILE:-}" ] || grep -Eq '^[[:space:]]*(export[[:space:]]+)?COMPOSE_FILE[[:space:]]*=' .env; then
    echo "Hay una selección de Compose propia. Consulte docs/VOZ_PANEL.md." >&2
    exit 1
fi
for other in compose.yaml compose.yml docker-compose.yaml compose.override.yml compose.override.yaml docker-compose.override.yaml; do
    if [ -e "$other" ]; then
        echo "Conserve su configuración de Compose. Revise docs/VOZ_PANEL.md." >&2
        exit 1
    fi
done
override=docker-compose.override.yml
umask 077
stage=$(mktemp .neo-hud.XXXXXX)
trap 'rm -f -- "$stage"' EXIT
cat > "$stage" <<YAML
# NEO HUD HTTPS - generado por deploy/activar-hud.sh
services:
  neo-core:
    build:
      args:
        NEO_OWNER_AUDIO: "1"
    command: ["python", "-m", "neo_core.hud_tls"]
    environment:
      NEO_HUD_HTTPS_IP: "$ip"
    ports:
      - "$ip:8443:8443"
YAML
if [ -L "$override" ] || { [ -e "$override" ] && ! cmp -s "$stage" "$override"; }; then
    echo "Ya existe otro docker-compose.override.yml. No se ha modificado." >&2
    exit 1
fi
candidate() {
    docker compose -f docker-compose.yml -f "$stage" "$@"
}
candidate config --quiet
candidate build neo-core
candidate run --rm --no-deps -T neo-core python -m neo_core.hud_tls --prepare
added=no
if [ ! -e "$override" ]; then
    ln "$stage" "$override"
    added=yes
fi
if ! docker compose up -d --no-deps neo-core ||
   ! docker compose exec -T neo-core python -m neo_core.hud_tls --check; then
    if [ "$added" = yes ] && [ "$stage" -ef "$override" ]; then
        echo "No arrancó HTTPS. Recuperando el modo anterior." >&2
        rm -- "$override"
        docker compose up -d --no-deps neo-core
    fi
    exit 1
fi
docker compose exec -T neo-core python -m neo_core.hud_tls --info
docker compose exec -T neo-core python -m neo_core.voice.owner_audio --if-needed
