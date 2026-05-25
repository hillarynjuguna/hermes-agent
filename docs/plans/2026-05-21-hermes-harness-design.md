# Hermes Telegram Agentic Harness — Design Document
**Date:** 2026-05-21  
**Status:** Implemented & Running

---

## Goal

A production-ready **agentic automation system** using the NousResearch Hermes Agent codebase as the runtime engine. Telegram is the UI layer. The system is a tool-using autonomous agent — not a chatbot.

---

## Architecture

```
Telegram User
     │
     ▼
Telegram Gateway (hermes_cli.main gateway run)
     │
     ▼
GatewayRunner (gateway/run.py)
     │
     ├──► Agent Loop Engine (run_agent.py / AIAgent)
     │         │
     │         ├──► LLM Orchestration Layer
     │         │       ├── PRIMARY:   Groq (llama-3.3-70b-versatile)
     │         │       ├── FALLBACK1: Gemini (gemini-2.0-flash)
     │         │       ├── FALLBACK2: Mistral (mistral-large-latest)
     │         │       └── FALLBACK3: OpenRouter (llama-3.3-70b:free)
     │         │
     │         └──► MCP Tool Registry
     │                 ├── filesystem  → read/write/list files
     │                 ├── github      → issues, PRs, repos
     │                 ├── browser     → Playwright web automation
     │                 └── sqlite      → persistent memory/sessions
     │
     └──► Session Manager (per-user context isolation)
```

---

## Provider Cascade

All providers are **free-tier APIs**. Failover is automatic on 429, quota exceeded, 5xx, or timeout.

| Tier | Provider | Model | Key Env Var |
|------|----------|-------|-------------|
| Primary | Groq | `llama-3.3-70b-versatile` | `GROQ_API_KEY` |
| Fallback 1 | Google Gemini | `gemini-2.0-flash` | `GEMINI_API_KEY` |
| Fallback 2 | Mistral | `mistral-large-latest` | `MISTRAL_API_KEY` |
| Fallback 3 | OpenRouter | `meta-llama/llama-3.3-70b-instruct:free` | `OPENROUTER_API_KEY` |

**Why Groq first?** Fastest free inference available. 6000 TPM free tier. Sub-second TTFT.  
**Why not OpenRouter first?** Free models on OpenRouter are community-hosted and slower; better as safety net.

---

## MCP Tool Registry

Tools are auto-discovered at startup and registered as `mcp_<server>_<tool_name>`.

### A. filesystem
- Provider: `@modelcontextprotocol/server-filesystem`
- Access: `C:\Users\jacef` (full home directory)
- Tools: read_file, write_file, list_directory, create_directory, etc.

### B. github
- Provider: `@modelcontextprotocol/server-github`
- Requires: `GITHUB_TOKEN` env var (optional — disabled if unset)
- Tools: create_issue, list_issues, get_file_contents, create_pull_request, etc.

### C. browser
- Provider: `@playwright/mcp`
- Tools: navigate, screenshot, click, fill_form, extract_content
- No parallel calls (browser state is serial)

### D. sqlite (persistent memory)
- Provider: `@modelcontextprotocol/server-sqlite`
- DB path: `.hermes/memory.db`
- Used for: user profiles, conversation summaries, task history

---

## Agent Loop

The native Hermes AIAgent loop handles:
1. Send prompt + full MCP tool schema to LLM
2. Parse response — detect tool calls
3. Execute tool via MCP runtime
4. Feed result back to LLM
5. Repeat until final text answer (max 30 iterations)

---

## Config Files

| File | Purpose |
|------|---------|
| `.hermes/config.yaml` | Provider cascade, MCP servers, agent settings |
| `.hermes/.env` | All API keys (never in source) |
| `run_harness.ps1` | PowerShell launcher — sets env vars, starts gateway |

---

## Environment Variables

```
GROQ_API_KEY        — Primary LLM
GEMINI_API_KEY      — Fallback 1
MISTRAL_API_KEY     — Fallback 2
OPENROUTER_API_KEY  — Fallback 3
TAVILY_API_KEY      — Web search tool
JINA_API_KEY        — Web extraction tool
RESEND_API_KEY      — Email tool (optional)
TELEGRAM_BOT_TOKEN  — Bot authentication
TELEGRAM_ALLOW_ALL_USERS=true — Open access
GITHUB_TOKEN        — GitHub MCP (optional)
```

---

## Security

- All secrets in `.hermes/.env` — never hardcoded in source
- `.hermes/.env` is gitignored
- MCP filesystem access scoped to user home only
- GitHub token scoped to repo-level operations

---

## Failure Handling

- Provider 429/quota → automatic cascade to next provider
- MCP tool failure → error returned to agent, agent decides how to proceed
- Gateway never crashes — all exceptions caught at gateway level
- Structured logs in `.hermes/logs/`
