# Despliegue en Proxmox CT (Mark I)

Esta guía te permite desplegar **`neo-core`** dentro de tu contenedor LXC (`CT`) de Proxmox conviviendo limpiamente con tu instalación actual sin romper `neo_v2` ni n8n.

---

## Opción A — Usando Docker dentro de tu CT (conectado a tu Postgres actual o stack propio)

### 1. Clonar el repositorio en `/opt/neo-core`

```bash
cd /opt
git clone https://github.com/nperezv/neo-core.git
cd neo-core
cp .env.example .env
```

### 2. Editar `.env` con tus datos reales

* **`NEO_LLM_PROVIDER=anthropic`** (o `auto`)
* **`NEO_LLM_API_KEY=sk-ant-...`** (tu clave nueva de Claude Console)
* **`NEO_MODEL_FAST=claude-haiku-5-5`**
* **`NEO_MODEL_ENGINEER=claude-sonnet-5-5`**
* **`NEO_HA_URL=http://10.100.30.102`**
* **`NEO_HA_TOKEN=...`** (tu token de Home Assistant)
* **`NEO_PG_DSN=postgresql://neo:<TU_PASSWORD>@<HOST_POSTGRES>:5432/neo`**
  *(NEO crea automáticamente su esquema aislado `neo_v3.*`, así que puedes usar el mismo PostgreSQL donde ya tienes `neo_v2` sin tocar nada).*
* *(Opcional)* **`NEO_TELEGRAM_BOT_TOKEN=...`** y **`NEO_TELEGRAM_ALLOWED_USER_IDS=...`**

### 3. Levantar con Docker Compose

Si quieres que `neo-core` use su propio Postgres incluido en `docker-compose.yml`:

```bash
docker compose up -d --build
```

Si ya tienes tu Postgres corriendo en la misma red Docker o en otro contenedor, puedes lanzar solo `neo-core`:

```bash
docker build -t neo-core:latest .
docker run -d --name neo-core --restart unless-stopped \
  --env-file .env -p 8080:8080 neo-core:latest
```

---

## Opción B — Sin Docker (Python nativo + `systemd` dentro del CT)

Si tu LXC en Proxmox no usa Docker anidado:

```bash
apt update && apt install -y python3.12 python3.12-venv git
cd /opt
git clone https://github.com/nperezv/neo-core.git
cd neo-core
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip && pip install .
cp .env.example .env
nano .env
```

Crea el servicio `/etc/systemd/system/neo-core.service`:

```ini
[Unit]
Description=NEO Core (JARVIS Assistant)
After=network-online.target postgresql.service

[Service]
Type=simple
WorkingDirectory=/opt/neo-core
EnvironmentFile=/opt/neo-core/.env
ExecStart=/opt/neo-core/.venv/bin/uvicorn neo_core.main:app --host 0.0.0.0 --port 8080
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Activa y arranca:

```bash
systemctl daemon-reload
systemctl enable --now neo-core
systemctl status neo-core
```

---

## Verificación

Abre en tu navegador:
* **Web HUD:** `http://<IP_DEL_CT>:8080/`
* **Estado JSON:** `http://<IP_DEL_CT>:8080/v1/status`

---

## Ampliación de disco y mantenimiento de invitados fuera de `neo-lab` (opcional)

Por seguridad, `neo-lab@pve` solo puede operar dentro del pool `neo-lab` (`9000..9999`). Si quieres permitir que NEO amplíe el disco o ajuste recursos de contenedores/VMs puntuales fuera del pool (por ejemplo CT `106`, `pmadinf-neo01`), ejecuta en el host Proxmox (`root@pve`):

```bash
curl -fsSL https://raw.githubusercontent.com/nperezv/neo-core/main/deploy/proxmox/enable-managed-guest-acl.sh -o /tmp/enable-managed-guest-acl.sh
bash /tmp/enable-managed-guest-acl.sh 106
```

Esto crea roles mínimos sin `VM.Allocate` (el borrado y conversión a plantilla siguen bloqueados tanto en Proxmox como en NEO) y luego añade en `/opt/neo-core/.env` del CT `106`:

```env
NEO_PVE_MANAGED_VMIDS=106
```
