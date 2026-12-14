# NEO — Neural Executive Orchestrator (JARVIS Real)

> *"Started out, JARVIS was just a natural language UI. Now he runs the Iron Legion. He runs more of the business than anyone besides Pepper."* — Tony Stark

**NEO** es un asistente personal y copiloto de ingeniería inspirado en el funcionamiento real de **J.A.R.V.I.S.** (trilogía de *Iron Man*): orientado a eventos, con criterio técnico propio, memoria persistente, control domótico verificado, análisis de infraestructura Linux/AWX y capacidad real de investigar y programar en cualquier lenguaje.

---

**Mark II** · [Vincular Android y autorizar por voz o biometría](docs/VOZ_MOVIL.md)

**Mark II** · [Verificar la voz desde el micrófono del panel y preparar Assist](docs/VOZ_PANEL.md)

## Por qué nace `neo-core` (Paso 0 -> Mark I)

Este proyecto sustituye la arquitectura previa basada en n8n (`NEO-Command-Center-v2.5.1-Stability.json`) por un núcleo limpio en **Python**:

- **Sin jaulas lógicas ni respuestas preprogramadas:** desaparecen los enrutadores por regex, las respuestas de plantilla fija y los bloqueos post-respuesta que impedían pensar al modelo.
- **Sin depender del PC Gaming 24/7:** el cerebro cognitivo corre vía API con tope de gasto mensual y `neo-core` vive en un contenedor ligero en tu servidor siempre encendido (junto a PostgreSQL y Home Assistant).
- **Determinismo donde corresponde:** la verificación física de dispositivos, la seguridad de envío de correos (*borrador -> lectura -> aprobación -> envío*) y los permisos de sistema viven en el código de las herramientas, dejando al modelo total libertad para razonar y conversar.
- **Mark I listo para probar:** adaptador nativo de Anthropic (`Haiku` + `Sonnet` con *Prompt Caching*), bucle agéntico abierto, **Web HUD** (`/`), conector opcional de **Telegram** (con soporte de imágenes), despertador conversacional, cola nocturna y guía de despliegue en Proxmox ([`deploy/PROXMOX_DEPLOY.md`](deploy/PROXMOX_DEPLOY.md)).

---

## Estructura del proyecto

```text
neo-core/
├── docs/
│   ├── ARCHITECTURE.md          # Arquitectura de 5 capas, lecciones de v2.5.1 y esquema mental
│   ├── API_PROVIDERS.md         # Comparativa real de APIs IA, calidad/precio y estrategia de 2 marchas
│   ├── ESSENCE_AND_PROTOCOLS.md # Personalidad "Ingeniero", fricción saludable y Protocolos
│   └── ROADMAP.md               # Hoja de ruta Paso 0 -> Mark IV
├── sql/
│   └── 001_init.sql             # Esquema PostgreSQL (neo_v3): proyectos, agenda, despertador, eventos, drafts
├── src/neo_core/
│   ├── config.py                # Configuración tipada con pydantic-settings
│   ├── main.py                  # Servidor FastAPI (healthcheck, estado, protocolos)
│   ├── core/protocols.py        # Política de Quiet Hours y motor base de Protocolos
│   ├── llm/router.py            # Cliente unificado OpenRouter / OpenAI-compatible (2 marchas)
│   ├── prompts/jarvis_persona.py# Identidad y contexto dinámico (sin guiones rígidos)
│   └── tools/home_assistant.py  # Cliente Home Assistant con acción + verificación atómica
├── tests/                       # Pruebas unitarias automatizadas (pytest)
├── .env.example                 # Plantilla segura de variables de entorno
├── Dockerfile                   # Imagen ligera Python 3.12+
├── docker-compose.yml           # Stack base: PostgreSQL (pgvector) + neo-core
└── pyproject.toml               # Dependencias y configuración de pytest / ruff
```

---

## Documentación clave del Paso 0

1. [Arquitectura completa (`docs/ARCHITECTURE.md`)](docs/ARCHITECTURE.md)
2. [Comparativa de APIs IA y Calidad/Precio (`docs/API_PROVIDERS.md`)](docs/API_PROVIDERS.md)
3. [Esencia JARVIS y Protocolos (`docs/ESSENCE_AND_PROTOCOLS.md`)](docs/ESSENCE_AND_PROTOCOLS.md)
4. [Hoja de ruta Paso 0 a Mark IV (`docs/ROADMAP.md`)](docs/ROADMAP.md)

---

## Arranque rápido (Paso 0 — pruebas locales)

### 1. Entorno virtual y dependencias

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Linux/macOS:
# source .venv/bin/activate

pip install -e ".[dev]"
```

### 2. Configuración

```bash
cp .env.example .env
# Edita .env con tu OPENROUTER_API_KEY (u otra API) y datos de Home Assistant / Postgres
```

### 3. Ejecutar tests y servidor base

```bash
pytest
uvicorn neo_core.main:app --reload --port 8080
```

### 4. Despliegue futuro en tu servidor Linux / Proxmox CT

```bash
docker compose up -d --build
```

---

## Publicar en GitHub

Si aún no vinculaste el remoto en GitHub:

```bash
# 1. Crea un repositorio vacío en https://github.com/new llamado neo-core (privado recomendado)
# 2. Conecta y sube:
git remote add origin https://github.com/<TU_USUARIO>/neo-core.git
git push -u origin main
```
