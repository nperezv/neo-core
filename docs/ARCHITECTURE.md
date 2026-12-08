# Arquitectura de NEO v3

## 1. Lecciones aprendidas de la etapa anterior (n8n v2.5.1)

El punto de partida anterior (`NEO-Command-Center-v2.5.1-Stability.json`) demostró dónde aparece la fricción cuando se intenta construir un asistente complejo con herramientas visuales y modelos pequeños restringidos:

1. **Regla de Oro — Separar la fiabilidad de la herramienta de la libertad del cerebro:**
   * Antes, para compensar a `qwen3.5:9b` (`think: false`, `numCtx: 8192`), se introdujeron enrutadores por expresiones regulares (`NEO Router`), selectores binarios (`0`/`1`), censores de salida (`NEO Guardian`) y un prompt con decenas de reglas negativas contradictorias.
   * En **NEO v3**, la integridad física y de seguridad vive **dentro del código Python de cada herramienta**, nunca amordazando el razonamiento del LLM.
2. **Verificación atómica en lugar de bucles ReAct largos:**
   * Apagar luces y verificar su estado físico no debe requerir 7 llamadas secuenciales del LLM. Una única llamada a la herramienta de domótica ejecuta la acción, espera brevemente, consulta los estados reales y devuelve un informe JSON estructurado al modelo.
3. **Memoria unificada (sin *split-brain*):**
   * Todas las interfaces (Web HUD, Telegram, voz futura, eventos nocturnos) comparten el mismo estado de sesión y esquema PostgreSQL `neo_v3`.
4. **Cero dependencia de PC Gaming 24/7:**
   * El servidor siempre encendido ejecuta únicamente `neo-core` (Python ligero), `PostgreSQL + pgvector` y tu `Home Assistant` existente. El razonamiento corre vía API con tope de gasto mensual.

---

## 2. Arquitectura de 5 Capas

```text
                       ┌──────────────────────────────────────┐
                       │      CEREBRO COGNITIVO (Python)      │
                       │  FastAPI + Bucle Agéntico + MCP      │
                       │  (API LLM con Razonamiento Libre)    │
                       └──────────────────┬───────────────────┘
                                          │
          ┌───────────────────────────────┼───────────────────────────────┐
          ▼                               ▼                               ▼
┌───────────────────┐          ┌────────────────────┐          ┌─────────────────────┐
│   MEMORIA VIVA    │          │  ACCIONES SEGURAS  │          │   SISTEMA NERVIOSO  │
│  Postgres+pgvector│          │  (Deterministas)   │          │   (Event Bus 24/7)  │
├───────────────────┤          ├────────────────────┤          ├─────────────────────┤
│• Proyectos Mark II│          │• Home Assistant    │          │• WebSocket HA       │
│• Búsqueda híbrida │          │  (acción+verif.)   │          │• Watchdog servicios │
│• Agenda/Wakeups   │          │• Sandbox Código    │          │• Quiet Hours Queue  │
│• Borradores HITL  │          │• AWX / Sysadmin RO │          │• Scheduler exacto   │
│                   │          │• Correo (2 pasos)  │          │                     │
└───────────────────┘          └────────────────────┘          └──────────┬──────────┘
                                                                          │
                                  Habla o avisa primero si algo importa ──┘
                                          ▼
                       ┌──────────────────────────────────────┐
                       │      CANALES (Entrada / Salida)      │
                       │  Web HUD · Telegram · Voz en casa    │
                       └──────────────────────────────────────┘
```

---

## 3. Frontera de Seguridad y Privacidad (Diseño Sysadmin)

1. **Cero secretos hacia la API del LLM:**
   * Tokens de Home Assistant, claves SSH, credenciales SMTP/IMAP, contraseñas de Postgres y tokens de AWX viven únicamente en `.env` y en los clientes locales dentro de `neo-core`. El LLM recibe identificadores lógicos y métricas sanitizadas.
2. **Niveles de autorización en código (no en prompts):**
   * **Nivel 0 (Lectura libre):** Consultar luces, clima, calendario, métricas de servicios, logs filtrados, búsqueda web.
   * **Nivel 1 (Acción reversible):** Control domótico normal, crear tareas/alarmas, escribir código en el sandbox aislado.
   * **Nivel 2 (Human-in-the-Loop obligatorio):** Enviar correos o mensajes (`draft -> read -> approve -> send`), reiniciar servicios en producción, ejecutar cambios destructivos. El backend exige confirmación vinculada a un `action_id` / `draft_id` que el propio LLM no puede auto-aprobar.
3. **Sandbox de código aislado:**
   * La capacidad de programar en cualquier lenguaje (`Python`, `Go`, `Bash`, `Ansible/AWX`, `Node`, etc.) ejecutará pruebas dentro de un contenedor Docker aislado sin acceso directo a secretos ni a la red LAN crítica.

---

## 4. Política de Silencio Nocturno (*Quiet Hours*) y Despertador

Inspirado en la escena matinal de *Iron Man (2008)*:

- **Durante horas de descanso (ej. 23:30 hasta la hora de despertar):**
  - Los eventos informativos y alertas no críticas se insertan en `neo_v3.events_queue` con estado `queued_for_morning`.
  - Solo eventos marcados explícitamente como emergencia física crítica (si el usuario los habilita, p. ej. detector de humo/agua o intrusión estando fuera de casa) pueden saltarse el silencio.
- **Al llegar la alarma programada (`neo_v3.wake_schedules`):**
  1. Dispara las acciones físicas pactadas en Home Assistant (luz gradual, música/escena, TTS).
  2. Compila en tiempo real: eventos ocurridos de madrugada + clima en Madrid con recomendaciones prácticas para salir + agenda del día.
  3. Marca los eventos nocturnos como entregados en el parte matinal.
