#!/bin/sh
# Ejecutar desde la consola privada del servidor de NEO. No interpretar .env como shell.
set -eu
cd "$(dirname "$0")/.."
if [ ! -f .env ]; then
    echo "Falta el .env de esta instalación." >&2
    exit 1
fi
if grep -Eq '^[[:space:]]*(export[[:space:]]+)?NEO_OWNER_AUDIO[[:space:]]*=' .env &&
   ! grep -Eq '^NEO_OWNER_AUDIO=1[[:space:]]*$' .env; then
    echo "Revise el valor existente de NEO_OWNER_AUDIO en .env y ajústelo a 1." >&2
    exit 1
fi
export NEO_OWNER_AUDIO=1
docker compose build neo-core
if ! grep -Eq '^NEO_OWNER_AUDIO=1[[:space:]]*$' .env; then
    printf '\nNEO_OWNER_AUDIO=1\n' >> .env
fi
docker compose up -d --no-deps neo-core
docker compose exec -T neo-core python -c '
import time
import urllib.request

for _ in range(60):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/health",timeout=2) as res:
            if res.status == 200:
                break
    except OSError:
        pass
    time.sleep(1)
else:
    raise SystemExit("NEO aún no responde. Consulte docker compose logs --tail 40 neo-core.")
'
docker compose exec -T neo-core python -m neo_core.voice.owner_audio
