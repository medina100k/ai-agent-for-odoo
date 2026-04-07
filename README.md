# AI Agent Bridge — Native AI Assistant for Odoo 18

An autonomous AI agent natively embedded in Odoo 18, built on a **6-Pillar Hybrid Architecture**: Async UX, Static Macro-Actions, Dynamic Sandbox, Intelligent Routing, Multimodality, and Proactive Analysis.

Compatible with any OpenAI-compatible API: **Gemini, OpenAI, Anthropic, Groq, Ollama**, and others.

![Odoo 18](https://img.shields.io/badge/Odoo-18%20Community-714B67?style=flat-square&logo=odoo)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python)
![License: LGPL-3](https://img.shields.io/badge/License-LGPL--3-blue?style=flat-square)

---

## Features

### Core capabilities
- **Floating chat panel** — always visible in the Odoo backend (bottom-right corner)
- **Agentic Loop** — up to 10 autonomous iterations to complete complex tasks
- **30 built-in tools** — CRM, Sales, Inventory, Contacts, Invoices, Calendar, and more
- **Dynamic Python sandbox** — the LLM writes and executes ORM code on the fly for ad-hoc queries
- **Multimodal input** — attach PDF, PNG, or JPG files; the agent reads and processes them
- **Voice input** — Speech-to-Text via Whisper or native Gemini audio

### Security (7 layers)
- Session authentication (`auth='user'`)
- Explicit group authorization (`group_ai_user`)
- Prompt injection sanitizer
- Security gate — blocks dangerous models and sensitive fields
- ORM enforcement — no `sudo()`, respects field-level and record-level access rules
- Immutable audit log with SHA-256 input hashing
- Dynamic sandbox with `safe_eval` and automatic savepoint rollback

### Observability
- **Token usage dashboard** — cost audit per user and month (pivot + bar chart)
- **Audit log** — every interaction logged with response time, tool calls, and loop iterations
- **User feedback** — thumbs up/down rating per response, visible only to admins
- **Proactive analysis cron** — detects expired quotations, zero-stock products, and stale CRM opportunities (disabled by default)

---

## Requirements

- Odoo 18 Community or Enterprise
- Python 3.10+
- Odoo modules: `base`, `web`, `mail`, `bus`, `crm`, `sale`, `sale_crm`, `sale_management`, `account`, `stock`, `calendar`
- An API key from any OpenAI-compatible provider (Gemini, OpenAI, Groq, etc.)

---

## Installation

**1. Copy the module to your addons path:**
```bash
cp -r ai_agent_bridge /mnt/extra-addons/
```

**2. Update the addons list and install:**
```bash
odoo -c /etc/odoo/odoo.conf -d YOUR_DB -i ai_agent_bridge --stop-after-init
```

Or from the UI: **Apps → search `AI Agent Bridge` → Install** (with developer mode active).

---

## Configuration

Go to **Settings → Technical → System Parameters** and configure the following keys:

- `ai_agent.llm_api_key` — API key for your LLM provider *(required)*
- `ai_agent.llm_model` — Model name. Default: `gemini-2.5-flash`
- `ai_agent.llm_base_url` — Base URL in OpenAI-compatible format. Default: `https://generativelanguage.googleapis.com/v1beta/openai`
- `ai_agent.stt_api_key` — Speech-to-Text API key (Whisper). Falls back to `llm_api_key` if empty *(optional)*
- `ai_agent.stt_base_url` — Speech-to-Text base URL. Default: `https://api.openai.com/v1`
- `ai_agent.session_ttl_hours` — Session TTL in hours. Default: `24`
- `ai_agent.max_context_length` — Max context length in tokens. Default: `4000`
- `ai_agent.audit_log_retention_days` — Audit log retention in days. Default: `90`

### Provider examples

**Google Gemini:**
```
llm_base_url = https://generativelanguage.googleapis.com/v1beta/openai
llm_model    = gemini-2.5-flash
```

**OpenAI:**
```
llm_base_url = https://api.openai.com/v1
llm_model    = gpt-4o
```

**Groq:**
```
llm_base_url = https://api.groq.com/openai/v1
llm_model    = llama-3.3-70b-versatile
```

**Local (Ollama):**
```
llm_base_url = http://localhost:11434/v1
llm_model    = llama3.2
llm_api_key  = ollama
```

### User access

Assign the group **AI Agent / User** (`ai_agent_bridge.group_ai_user`) to any user who should have access to the chat panel.

---

## Architecture

```
User message
    │
    ▼
Controller  ──► returns {"status": "processing"} immediately
    │
    ▼
Background thread (own DB cursor, user env — no sudo)
    │
    ├── Prompt sanitizer
    ├── Security gate
    │
    ▼
Agentic Loop (max 10 iterations)
    │
    ├── LLM call (OpenAI-compatible API)
    │
    ├── tool_calls? ──► Tool executor ──► back to LLM
    │
    └── text response
            │
            ├── Anti-hallucination check
            ├── Audit log (SHA-256 + token usage)
            └── bus.bus push ──► OWL widget update
```

### Available tools (30)

- **CRM / Sales** — `search_opportunities`, `get_opportunity`, `create_opportunity`, `update_opportunity_stage`, `search_quotations`, `get_quotation`, `create_quotation`
- **Products / Stock** — `search_products`, `get_stock_level`
- **Invoices** — `get_invoices`
- **Partners** — `search_partners`, `get_partner`, `summarize_record`
- **Universal CRUD** — `search_read_records`, `create_record`, `write_record`, `delete_record`
- **Macro-actions** — `execute_full_sale_flow`, `create_calendar_event`
- **Dynamic sandbox** — `execute_dynamic_odoo_script`
- **File generation** — `generar_reporte_pdf`, `generar_excel_dinamico`, `generar_pdf_dinamico`
- **Scheduled tasks** — `create_scheduled_task`, `list_scheduled_tasks`, `manage_scheduled_task`
- **Introspection** — `search_odoo_models`, `get_model_fields`, `get_available_reports`
- **Multimodal** — `get_document_ingestion_guide`

### Hard limits

- **DB timeout 20s** — `SET LOCAL statement_timeout = '20s'` + pgcode 57014 catch
- **Max 200 records per query** — enforced via system prompt
- **Thread safety** — each background thread uses its own cursor; `finally: cr.close()` guaranteed

---

## Menus

After installation, a new top-level menu **Agente IA** appears (visible to admins):

- **Logs de Auditoría** — full interaction history
- **Uso de Tokens** — cost audit pivot and chart
- **Calificaciones de Usuarios** — user feedback summary

---

## Database models

- `ai.agent.session` — conversation sessions per user (message history)
- `ai.agent.log` — immutable audit log (SHA-256 hash, tokens, tool calls)
- `ai.agent.scheduled.task` — tasks scheduled by the agent (e.g., daily reminders)

---

## License

[LGPL-3](https://www.gnu.org/licenses/lgpl-3.0.html) — same as Odoo Community modules.

---

## Author

Juan Medina — contributions and issues welcome via GitHub.
