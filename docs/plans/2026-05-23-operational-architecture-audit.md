# Hermes Agentic Harness — Operational Architecture Audit
## Principal Systems Engineer Review
### Date: 2026-05-23 | Codebase: hermes-telegram-harness

---

## PREFACE: WHAT THIS SYSTEM ACTUALLY IS

This is not a prototype. It is a 700+ test, production-deployed agentic
runtime that has been running for 17+ hours, is handling real Telegram
traffic, and has a sophisticated internal architecture already solving
most of the problems the prompt asks about.

The audit below is honest about what already works well, what is genuinely
fragile, and what needs hardening. No prior ideas are protected from
criticism.

---

# PART ONE: FAILURE PATTERN AUDIT
## What is actually drifting and where

---

### 1.1 CONFIRMED: Abstraction Accumulation

**Evidence:**
- `conversation_loop.py`: 4,191 lines. One function.
- `run_agent.py`: referenced via `_ra()` lazy import to allow monkey-patching.
  This is a test-seam that has become load-bearing production code.
- `api_server.py`: 3,524 lines. One file handles HTTP, SSE, WebSocket,
  session management, approval gates, run lifecycle, and health checks.

**Impact:**
- Any change to `conversation_loop.py` requires understanding ~4,000 lines
  of interleaved state. Cognitive overhead is enormous.
- The `_ra()` pattern means production behavior depends on import order.
  This is not testable in isolation.

**Severity: HIGH**

---

### 1.2 CONFIRMED: State Ambiguity

**Evidence in `_run_conversation_inner`:**
```
agent._invalid_tool_retries = 0
agent._invalid_json_retries = 0
agent._empty_content_retries = 0
agent._incomplete_scratchpad_retries = 0
agent._codex_incomplete_retries = 0
agent._thinking_prefill_retries = 0
agent._post_tool_empty_retried = False
agent._last_content_with_tools = None
agent._last_content_tools_all_housekeeping = False
agent._mute_post_response = False
agent._unicode_sanitization_passes = 0
agent._tool_guardrails.reset_for_turn()
agent._tool_guardrail_halt_decision = None
agent._vision_supported = True
```

14 separate per-turn counters reset at turn start, scattered across the
agent instance. These are not a state machine — they are independent
boolean/counter flags with no unified transition model.

**Concrete risk:** If `_restore_primary_runtime()` raises before these
resets complete, a turn begins with stale counter state from the prior turn.

**Additional:** `_turns_since_memory` and `_iters_since_skill` are
explicitly NOT reset between turns (documented in comments). The asymmetry
between what gets reset and what persists is only documented in prose
comments, not enforced structurally.

**Severity: HIGH**

---

### 1.3 CONFIRMED: Orchestration Ownership Blur

**Evidence:**
The agent loop in `conversation_loop.py` directly:
- Calls `agent._compress_context()`
- Invokes `agent._rebuild_tool_index()` via tool_router
- Fires `hermes_cli.plugins.invoke_hook()` for pre_llm_call
- Manages `agent._cached_system_prompt` mutation
- Controls `agent._execution_thread_id` registration
- Handles interrupt polling
- Manages `agent._stream_callback`

There is no clean boundary between:
- The execution kernel (what runs)
- The orchestration layer (what decides what runs next)
- The observation layer (what watches what runs)

Everything is collapsed into one agent instance.

**Severity: MEDIUM-HIGH**

---

### 1.4 CONFIRMED: Unverifiable Cognition Paths

**Evidence:**
```python
# agent/conversation_loop.py ~line 280
agent._cached_system_prompt = _router.render_system_tool_section(
    agent._cached_system_prompt, intent=_decision.intent
)
```

The system prompt is silently mutated by the tool router BEFORE being sent
to the model. The mutation is not logged, not diffed, not stored separately
from the original. If the router produces a corrupted or empty section, the
agent proceeds with a damaged system prompt and there is no record of what
was sent vs. what was intended.

**Additional:**
- `build_memory_context_block()` injects content into the user message at
  API-call time. This injection is ephemeral (not persisted) by design, but
  it means the stored conversation history is NOT what the model actually saw.
- Plugin hooks (`pre_llm_call`) can inject arbitrary context into user
  messages. The result is not recorded in session DB.

**Severity: MEDIUM**

---

### 1.5 CONFIRMED: Bounded Recursion — Partially Enforced

**What works well:**
- `IterationBudget` is correct. Thread-safe, per-agent, with `consume()`/`refund()`.
- Subagents get an independent budget (50 iterations default) separate from
  the parent (90 iterations default).
- `ToolCallGuardrailController` correctly detects exact-failure loops and
  idempotent-no-progress loops.

**What is fragile:**
- Total iteration depth is `parent_budget × subagent_budget` in the worst case.
  With defaults: 90 × 50 = 4,500 potential LLM calls before any hard stop.
- `delegate_task` can spawn subagents. Nothing prevents a subagent from
  also calling `delegate_task`. The recursion depth of agent spawning is
  NOT bounded by `IterationBudget` — that only counts LLM calls within
  one agent, not cross-agent spawn depth.
- There is no global spawn depth counter. A planning loop that decides to
  delegate could theoretically spawn O(N) subagents on a single turn.

**Severity: MEDIUM**

---

### 1.6 CONFIRMED: Memory Write Discipline — Missing Hard Boundaries

**Evidence:**
The system has `_memory_write_origin` (ContextVar, via `skill_provenance.py`)
distinguishing foreground vs. background writes. This is good.

**What is missing:**
- No maximum memory entry size enforcement at write time.
- No TTL on working memory entries.
- No content-based deduplication before write (the model can write the same
  fact N times in N turns).
- The `background_review` fork can write skills during a live turn without
  the foreground agent knowing. The `set_current_write_origin()` contextvar
  provides attribution but not prevention.
- SQLite memory (`mcp_sqlite`) is uncapped. The MCP server timeout (30s) is
  the only practical limit.

**Severity: MEDIUM**

---

### 1.7 CONFIRMED: Tool Schema Injection Risk (Already Partially Mitigated)

**What the tool router does well:**
- Filters to intent-relevant tool subsets (reduces 413 risk).
- Zero tools for GENERAL intent prevents Groq XML-format tool-call pollution.
- `strip_pattern_and_format()` in `schema_sanitizer.py` removes llama.cpp
  grammar-incompatible regex patterns before sending to local models.

**What remains fragile:**
- Tool descriptions are injected verbatim from MCP server responses.
  An MCP server that injects instructions into tool descriptions (prompt
  injection via tool schema) has direct access to the model's context.
- No output validation after tool execution beyond `ToolCallGuardrailController`.
  A tool that returns a large response does not get size-checked before
  being appended to `messages`. The `tool_output_limits.py` module exists
  but its application in the hot path is not consistent across all tools.

**Severity: MEDIUM**

---

### 1.8 CONFIRMED: Current Active Failure

**From agent.log (last 80 lines):**
```
telegram.error.NetworkError: httpx.ConnectError: All connection attempts failed
WARNING: Telegram polling reconnect failed
WARNING: Telegram network error (attempt 2/10), reconnecting in 10s
INFO: Telegram polling resumed after network error (attempt 2)
```

The Telegram connection is flapping but auto-recovering (attempt 2/10 succeeded).
This is correct behavior. The retry loop in `telegram_network.py` is working.

**Not a code failure. Network condition.** Gateway has been up 17.6 hours.
Memory at 26MB RSS (healthy). GC cycles nominal.

---

# PART TWO: MINIMUM VIABLE COGNITIVE KERNEL
## The smallest architecture that actually runs

---

The system already HAS a kernel. The problem is it is not explicitly
separated from its scaffolding. Here is what the kernel actually is,
expressed as a formal specification:

```
KERNEL STATE MACHINE
====================

States:
  IDLE → INTAKE → PLAN → ROUTE → EXECUTE → VERIFY → COMMIT → IDLE
                                    ↓
                               COMPRESS (on context overflow)
                                    ↓
                               FALLBACK (on provider failure)
                                    ↓
                               HALT (on budget exhaustion or guardrail trip)

Per-turn state bundle (should be ONE dataclass, not 14 scattered attrs):

TurnState:
  session_id:          str
  task_id:             str           # uuid, auto-generated
  turn_index:          int
  budget:              IterationBudget
  provider:            str
  model:               str
  intent:              Intent
  tool_filter:         list[str]
  system_prompt_hash:  str           # SHA256 of what was actually sent
  messages_sent:       int           # count at turn start
  retry_counts:        RetryCounters # one dataclass for all 14 counters
  guardrail:           ToolCallGuardrailController
  interrupt_flag:      threading.Event
  stream_callback:     Optional[Callable]
  compression_passes:  int
  fallback_depth:      int           # how many providers have been tried
  exit_reason:         str           # populated at end
```

**The 10 required capabilities and their current implementation locations:**

| Capability              | Location                            | Status   |
|-------------------------|-------------------------------------|----------|
| 1. Receive task         | gateway/platforms/telegram.py       | ✓ Solid  |
| 2. Plan execution       | conversation_loop.py (tool_router)  | ✓ Works  |
| 3. Select tools         | agent/tool_router.py                | ✓ Solid  |
| 4. Execute safely       | tools/ + ToolCallGuardrailController| ✓ Works  |
| 5. Validate outputs     | tool_guardrails.py (partial)        | △ Partial|
| 6. Reconcile failures   | error_classifier.py                 | ✓ Solid  |
| 7. Persist memory       | tools/memory_tool.py + SQLite MCP   | △ No TTL |
| 8. Expose telemetry     | tui_gateway/event_publisher.py      | △ PTY-only|
| 9. Retry intelligently  | retry_utils.py + jittered_backoff   | ✓ Solid  |
| 10. Terminate cleanly   | iteration_budget.py + guardrails    | ✓ Solid  |

---

# PART THREE: AGENT HIERARCHY
## Strict classification of every agent type in the system

---

```
AGENT HIERARCHY
===============

TIER 0: GATEWAY (Persistent, Authoritative, Cannot spawn)
─────────────────────────────────────────────────────────
  - gateway/run.py → GatewayRunner
  - Owns: platform connections, session dispatch, agent cache
  - Persistent: yes (daemon process)
  - Authoritative: yes (owns session lifecycle)
  - Can spawn: YES — spawns Tier 1 agents only
  - Max concurrent: config.max_concurrent_sessions (enforced by gateway)
  - Max depth: 1 (gateway → agent, no further)

TIER 1: PRIMARY AGENT (Ephemeral per-turn OR cached, Authoritative for turn)
─────────────────────────────────────────────────────────────────────────────
  - run_agent.py → AIAgent (via agent_cache.py)
  - Persistent: cached up to idle_timeout (default varies), evicted on config change
  - Authoritative: yes (owns tool dispatch, memory, provider selection)
  - Can spawn: YES — Tier 2 subagents only, via delegate_task
  - Budget: 90 iterations (config: agent.max_iterations)
  - Max spawn depth from here: 1 (cannot spawn Tier 1 from Tier 1)
  - MISSING ENFORCEMENT: spawn depth counter needed

TIER 2: SUBAGENT (Ephemeral, Advisory/Executing, Bounded)
──────────────────────────────────────────────────────────
  - tools/delegate_tool.py → spawned AIAgent
  - Ephemeral: yes (created per delegate_task call, destroyed on completion)
  - Authoritative: NO — results reported back to Tier 1
  - Can spawn: SHOULD NOT — currently not enforced. NEEDS HARD BLOCK.
  - Budget: 50 iterations (config: delegation.max_iterations)
  - REQUIRED FIX: inject spawn_depth counter; raise DelegationDepthError at depth > 1

TIER 3: BACKGROUND REVIEW (Ephemeral, Advisory only, Read-mostly)
───────────────────────────────────────────────────────────────────
  - agent/background_review.py → fork thread
  - Ephemeral: yes (per-turn background fork)
  - Authoritative: NO — writes skills only via set_current_write_origin("background_review")
  - Can spawn: NO
  - Budget: separate iteration limit (not shared with Tier 1)
  - Status: already correctly isolated via skill_provenance ContextVar

TIER 4: CRON JOBS (Persistent scheduler, Isolated, No user context)
────────────────────────────────────────────────────────────────────
  - cron/scheduler.py
  - Isolated: yes (separate session, no access to user conversation)
  - Can spawn: NO
  - Budget: per-job iteration limits

BOUNDED RECURSION ENFORCEMENT (Missing Piece):
─────────────────────────────────────────────
  Currently missing: a global spawn depth counter passed via ContextVar.

  Required addition to delegate_tool.py:

    _SPAWN_DEPTH = contextvars.ContextVar("hermes_spawn_depth", default=0)
    MAX_SPAWN_DEPTH = 2  # Tier 1 → Tier 2 only. Tier 2 cannot delegate.

    def delegate_task(...):
        current_depth = _SPAWN_DEPTH.get()
        if current_depth >= MAX_SPAWN_DEPTH:
            raise DelegationDepthError(
                f"Max delegation depth {MAX_SPAWN_DEPTH} reached. "
                "Cannot spawn further subagents."
            )
        token = _SPAWN_DEPTH.set(current_depth + 1)
        try:
            # ... existing delegation logic
        finally:
            _SPAWN_DEPTH.reset(token)
```

---

# PART FOUR: HARDENED EXECUTION LIFECYCLE
## Per-stage specification

---

```
STAGE 1: INTAKE
───────────────
Input:    Raw platform message (Telegram update / API request / CLI input)
Output:   Normalized InboundMessage(session_id, user_id, content, attachments,
                                    source_platform, received_at)
Failure:  Encoding errors → sanitize surrogates and proceed
          Oversized message → truncate at MAX_USER_MESSAGE_CHARS (64KB)
          Auth failure → reject with 401, do not create session
Retry:    None — intake is stateless
Escalate: Persistent parse failures logged to errors.log, message dropped

STAGE 2: INTENT CLASSIFICATION
────────────────────────────────
Input:    InboundMessage.content + last N assistant turns (for context)
Output:   Intent enum + selected_servers list + confidence score
Failure:  Regex error → default to Intent.GENERAL (safe fallback)
          All zeros → Intent.GENERAL
Retry:    None — classification is deterministic/heuristic
Escalate: None — GENERAL is always safe
State:    TurnState.intent = classified intent
          TurnState.tool_filter = selected tool names

  CURRENT GAP: classification uses only the current message. The last
  assistant turn is included in conversation_loop.py but not the full
  intent signal from prior turns. A "continue that analysis" message
  will classify as GENERAL (no signal words) and get zero tools.

  FIX: Pass last_assistant_turn + current_message to classify_intent().
  Already partially done in conversation_loop.py:
    _route_text += "\n" + str(conversation_history[-1].get("content", ""))
  This is correct. Verify it reaches classify_intent().

STAGE 3: PLANNING
──────────────────
Input:    TurnState + active_system_prompt + tool_filter
Output:   api_messages[] (sanitized, with system prompt prepended)
          effective_tool_list (filtered by router decision)
Failure:  System prompt rebuild fails → use cached or empty string, log WARNING
          Message sanitization fails → log and continue (sanitize_surrogates
          already runs unconditionally)
Retry:    None — planning is synchronous and deterministic
Escalate: Logged WARNING if system prompt state is "empty" or "null" (already
          implemented in _restore_or_build_system_prompt)
State:    TurnState.system_prompt_hash = SHA256(active_system_prompt)
          NOTE: THIS IS CURRENTLY MISSING. Add it.

STAGE 4: TOOL ROUTING
──────────────────────
Input:    Intent + available tools
Output:   Filtered tool list for this LLM call
Failure:  Router raises → log WARNING, use full tool list (already implemented)
Retry:    None
Escalate: If filtered list is empty for non-GENERAL intent → log WARNING
State:    TurnState.tool_filter confirmed

STAGE 5: PROVIDER REQUEST (SANDBOXED EXECUTION)
─────────────────────────────────────────────────
Input:    api_messages[], effective_tool_list, provider, model
Output:   LLM response (text + optional tool_calls)
Failure:  Classified via error_classifier.classify_api_error()
          Actions per FailoverReason:
            auth            → rotate credential → if exhausted: fallback
            billing         → fallback immediately
            rate_limit      → jittered backoff → rotate → fallback
            context_overflow→ compress → retry same provider
            payload_too_large→ compress → retry
            timeout         → rebuild client → retry up to 3×
            model_not_found → fallback
            server_error    → backoff retry × 3 → fallback
            overloaded      → backoff retry × 3 → fallback
            unknown         → backoff retry × 2 → fallback
Retry:    Per above, with jittered_backoff() from retry_utils.py
Escalate: All provider fallbacks exhausted → TurnState.exit_reason = "providers_exhausted"
          → return error response to user
State:    TurnState.provider updated on fallback
          TurnState.fallback_depth incremented

STAGE 6: VERIFICATION
──────────────────────
Input:    LLM response content
Output:   Verified response OR recovery action
Failure conditions detected:
  - Empty content → _empty_content_retries counter
  - Thinking-only assistant turn → _drop_thinking_only_and_merge_users()
  - Truncated tool call JSON → _repair_tool_call_arguments()
  - Surrogate characters → _sanitize_messages_surrogates()
  - Malformed role alternation → _repair_message_sequence()
  - Oversized tool output → tool_output_limits.py (partially applied)
Retry:    Up to agent.max_iterations (budget-bounded)
Escalate: Repeated verification failures → force-exit with last_valid_response

  CURRENT GAP: tool output size is not consistently enforced before
  appending to messages. Large tool results can cause the next API call
  to hit context limits. Fix: run tool_output_limits.apply() on every
  tool result before appending to messages[].

STAGE 7: CRITIQUE (GUARDRAIL CHECK)
─────────────────────────────────────
Input:    Tool call name + args + result
Output:   ToolGuardrailDecision (allow/warn/block/halt)
Failure:  Guardrail controller raises → log and allow (safety: allow > crash)
          hard_stop_enabled=False (default) → warnings only, never blocks
Retry:    N/A — critique does not retry; it gates the next tool call
Escalate: halt decision → set agent._tool_guardrail_halt_decision
          → exit loop after current iteration
State:    TurnState.guardrail updated

  NOTE: hard_stop_enabled is False by default. This means the guardrail
  can warn but never block in production unless explicitly configured.
  Recommend: set hard_stop_enabled=True for autonomous/background tasks.
  Leave False for interactive CLI sessions (user can interrupt manually).

STAGE 8: RECONCILIATION
─────────────────────────
Input:    All tool results for this iteration
Output:   Updated messages[] + decision to continue or halt
Actions:
  - Pending /steer drain (injected into tool result)
  - File mutation verifier check (_turn_failed_file_mutations)
  - Compression check (if new token estimate >= threshold)
  - Budget check (iteration_budget.remaining)
  - Interrupt check (_interrupt_requested)
Failure:  Any reconciliation step raising → log and continue
Escalate: Budget = 0 → _budget_grace_call (one final LLM call) → halt
          Interrupt → interrupted=True → break loop

STAGE 9: COMMIT / ROLLBACK
───────────────────────────
Input:    Completed turn messages[]
Output:   Persisted session record in state.db
Actions:
  - _flush_messages_to_session_db()
  - update_system_prompt() (if first turn)
  - memory nudge check (_should_review_memory)
  - background_review fork (skill curator)
  - title generation (async)
Failure:  DB write fails → log WARNING (prefix cache miss on next turn, not fatal)
Rollback: No transactional rollback exists. Partial writes can leave session
          in inconsistent state if the process crashes mid-flush.

  CURRENT GAP: session DB writes are not transactional across the whole
  turn. A crash between message flush and system_prompt update leaves the
  session in the "null prompt" state that _restore_or_build_system_prompt
  already handles gracefully.

  Acceptable as-is. The recovery path works. Not worth adding transaction
  complexity unless DB corruption becomes a real operational problem.

STAGE 10: MEMORY UPDATE
────────────────────────
Input:    Should_review_memory flag + turn content
Output:   Memory store updated (if interval threshold met)
Failure:  Memory write fails → log WARNING, skip this turn's update
Escalate: Persistent failures → _memory_nudge_interval effectively broken
State:    agent._turns_since_memory reset to 0

STAGE 11: TELEMETRY EMISSION
──────────────────────────────
Input:    Completed turn metadata
Output:   Events published to tui_gateway.event_publisher.WsPublisherTransport
Failure:  WsPublisher dead → silent drop (by design, correct)
          Event queue full → silent drop (by design, correct)
State:    Not transactional — fire-and-forget
Gap:      Telemetry only flows when TUI is active (--tui flag).
          API server path (port 8642) has its own SSE stream (/v1/runs/{id}/events)
          but it is independent of the WsPublisher.
          The Telegram path emits NO structured events to the PWA.

  PRIORITY FIX: Wire the existing WsPublisher into the Telegram gateway
  path at message receipt, agent dispatch, and response delivery.
  Do NOT redesign — just call event_publisher.write() at the existing
  hook points in gateway/platforms/telegram.py.

STAGE 12: TERMINATION
──────────────────────
Input:    exit_reason string
Output:   Final response delivered to platform + session closed
Actions:
  - _finalize_turn() (tool hooks, trajectory save)
  - Restore primary runtime (_restore_primary_runtime)
  - Clear interrupt flag
  - Deliver response to platform
Exit codes:
  - budget_exhausted: deliver partial result + "I've reached my iteration limit" notice
  - interrupted_by_user: deliver "Interrupted" notice + partial result
  - providers_exhausted: deliver error to user
  - complete: normal delivery
  - guardrail_halt: deliver last valid response + warning
```

---

# PART SIX: TOOL GOVERNANCE
## Current classification and enforcement gaps

---

```
TOOL TRUST TAXONOMY
===================

TRUSTED (agent-controlled, bounded, audited)
─────────────────────────────────────────────
  read_file, write_file, patch
  search_files, terminal (local)
  web_search (built-in Hermes tavily)
  memory (built-in memory_tool.py)
  todo, clarify, session_search
  text_to_speech, vision_analyze

  Properties:
  - Implemented in tools/ (auditable Python)
  - Output size bounded by tool_output_limits.py
  - No external network except defined endpoints
  - Timeout enforced by agent.tool_executor

SEMI-TRUSTED (MCP servers, schema-validated, process-isolated)
───────────────────────────────────────────────────────────────
  mcp_filesystem_* (npx @modelcontextprotocol/server-filesystem)
  mcp_github_*     (npx @modelcontextprotocol/server-github)
  mcp_sqlite_*     (npx @modelcontextprotocol/server-sqlite)

  Properties:
  - Run as child processes (OS-level isolation)
  - Timeout: 30s (config.yaml)
  - Output: passed through as JSON string
  - Schema sanitized by schema_sanitizer.strip_pattern_and_format()
  - RISK: tool descriptions loaded from MCP server — prompt injection vector
  - RISK: no output size cap before appending to messages[]

  RECOMMENDED HARDENING:
  1. Add output_size_cap: 50000 chars to MCP tool config
  2. Validate tool description strings: reject any description
     containing instruction-like patterns (heuristic check)

UNTRUSTED (browser automation, network-exposed, arbitrary content)
───────────────────────────────────────────────────────────────────
  mcp_browser_*    (npx @playwright/mcp@latest)
  web_extract      (external HTTP)
  web_search       (external API)
  delegate_task    (spawns another agent — highest risk category)

  Properties:
  - Arbitrary external content enters context
  - Browser can execute JS, access local network
  - Playwright MCP: supports_parallel_tool_calls: false (correct)
  - delegate_task: can spawn subagent with different tool permissions
  - RISK: prompt injection from web content
  - RISK: browser can access localhost endpoints

  CURRENT MITIGATIONS:
  - url_safety.py checks for SSRF patterns
  - browser_camofox.py fingerprint spoofing (reduces tracking risk)
  - website_policy.py content policy checks

  MISSING:
  - No sandboxing of browser output before injection into context
  - No content-length cap on browser_snapshot results
  - No allowlist of trusted domains for browser operations

PERMISSION LAYERS (Current implementation):
─────────────────────────────────────────────
  Layer 1: Tool router (intent-based filtering) — already implemented
  Layer 2: Tool guardrails (loop detection) — already implemented
  Layer 3: Approval gate (high-risk ops) — already implemented in
           tools/approval.py + api_server.py /v1/runs/{id}/approval
  Layer 4: Hardline blocklist — tools/tirith_security.py (exists)
  Layer 5: Slash confirm — tools/slash_confirm.py (interactive only)

  MISSING Layer: Output size cap before messages[] append.
  MISSING Layer: Tool description injection filter.

TIMEOUT SYSTEM (Current):
───────────────────────────
  MCP servers: 30-60s (config.yaml)
  Agent iterations: IterationBudget (count-based, not time-based)
  API calls: httpx timeout from openai client config
  Background review: separate thread with its own budget

  GAP: No wall-clock timeout on a full agent turn. A turn could take
  hours if the model calls 90 tools each taking 30s.
  Max theoretical turn time: 90 iterations × 60s/tool = 90 minutes.
  Recommend: Add turn_timeout_seconds to config.yaml (default: 600).
```

---

# PART SEVEN: MEMORY DISCIPLINE
## What to write, discard, compress, never persist

---

```
MEMORY HIERARCHY (Current implementation)
==========================================

LAYER 1: Ephemeral Runtime State (TurnState)
─────────────────────────────────────────────
  What: retry counters, vision_supported flag, interrupt state,
        current tool filter, compression passes this turn
  Lives in: AIAgent instance attributes
  TTL: one turn (reset at start of each run_conversation call)
  Persists: NEVER
  Problem: stored on the agent instance, not in a TurnState dataclass
  Fix: consolidate into RetryCounters dataclass (structural, not behavioral change)

LAYER 2: Working Memory (api_messages[])
─────────────────────────────────────────
  What: the full message list sent to the API this turn
  Lives in: local variable in _run_conversation_inner
  TTL: one function call
  Persists: NEVER (api_messages is a modified copy, not the stored list)
  Status: correctly ephemeral

LAYER 3: Session Memory (state.db)
────────────────────────────────────
  What: conversation_history, system_prompt, tool_calls, results
  Lives in: SQLite .hermes/state.db
  TTL: session lifetime (until /clear or session timeout)
  Persists: YES
  Compression: context_compressor.py triggered at threshold_tokens
  Problem: no maximum session age. Old sessions accumulate indefinitely.
  Fix: add session_max_age_days config. Default: 30 days.
  Problem: system_prompt stored verbatim. If model or config changes,
           the stored prompt becomes stale. Already handled by
           config_signature mismatch check in agent_cache.py (evicts
           cached agent). State.db prompt is rewritten on next turn.
           Acceptable.

LAYER 4: Long-term Memory (tools/memory_tool.py + mcp_sqlite)
───────────────────────────────────────────────────────────────
  What: facts, preferences, knowledge the model decides to persist
  Lives in: .hermes/memories/ files + SQLite memory.db
  TTL: indefinite (no expiry)
  Persists: YES, across sessions
  Problem: no max entries per namespace
  Problem: no content-based deduplication
  Problem: model can write arbitrary content — no schema validation
  Fix: add max_memory_entries: 1000 per namespace in config
       add memory_entry_max_chars: 4096 per entry
       add dedup check before write (semantic hash or exact match)
  What to NEVER persist: API keys, tokens, passwords, PII beyond
                         what user explicitly requests

LAYER 5: Execution History (.hermes/sessions/ request dumps)
─────────────────────────────────────────────────────────────
  What: full API request/response dumps (JSON)
  Lives in: .hermes/sessions/*.json
  TTL: none (accumulates)
  Problem: each dump can be 500KB+. 100 sessions = 50MB minimum.
  Fix: add max_session_dumps: 50 to config. Rotate oldest on overflow.
       Already present as session_dumps in config (verify).

LAYER 6: Failure Memory (errors.log)
──────────────────────────────────────
  What: ERROR and WARNING level log entries
  Lives in: .hermes/logs/errors.log
  TTL: none currently
  Fix: add log rotation (max 10MB, keep 5 files). Standard logrotate config.

WHAT SHOULD NEVER PERSIST:
────────────────────────────
  - Raw API keys (already excluded from session dumps via agent/redact.py)
  - Intermediate planning thoughts (<think> tags — already stripped from
    persisted messages, kept only in trajectory for training)
  - Ephemeral prefill_messages (already ephemeral by design)
  - Plugin injected context (already ephemeral by design)
  - api_messages[] (already local variable, not persisted)
```

---

# PART EIGHT: TELEMETRY & INSPECTION
## What exists and what's missing

---

```
EXISTING TELEMETRY INFRASTRUCTURE
===================================

1. Structured Logging (hermes_logging.py)
   - Session context tagging (set_session_context)
   - Structured log fields: session, model, provider, platform, history_len
   - agent.log (all levels), errors.log (WARNING+)
   - Log level: INFO (configured in config.yaml)
   Status: GOOD

2. Gateway Status (gateway/status.py)
   - Exposes runtime health at /health and /health/detailed
   - Memory, thread count, uptime, session count
   Status: GOOD

3. API Server SSE Events (/v1/runs/{run_id}/events)
   - Structured lifecycle events per run
   - Approval gate events
   - Step callbacks (agent:step)
   Status: GOOD (API path only)

4. TUI WebSocket Publisher (tui_gateway/event_publisher.py)
   - WsPublisherTransport: fire-and-forget, bounded queue (256)
   - Mirrors events to dashboard /api/pub endpoint
   Status: WORKS (TUI path only)

5. Memory Monitor (gateway/memory_monitor.py)
   - RSS, GC counts, thread count, uptime — every 5 minutes
   Status: GOOD

6. Request Dumps (.hermes/sessions/*.json)
   - Full API request/response captured on each turn
   - Replayable for debugging
   Status: GOOD (verbose, large)

MISSING TELEMETRY
==================

1. Telegram path events
   Gap: Messages arriving via Telegram emit no structured events to any
   observable stream. The gateway logs them, but there is no event bus
   subscription for the PWA to consume.

   Fix: In gateway/platforms/telegram.py, at the message handler:
     - emit event: "message.received" (user_id, session_id, content_preview)
     - emit event: "agent.turn.started" (session_id, provider, model)
     - emit event: "agent.turn.completed" (session_id, turn_index, exit_reason)
   Wire these through the existing WsPublisherTransport OR the
   step_callback mechanism already in the agent loop.

2. Provider selection events
   Gap: Fallback is logged but not structured.
   Fix: Already partially in conversation_loop.py via logger.info.
   Promote to structured event with provider_from, provider_to, reason.

3. Turn-level token accounting
   Gap: Token counts are estimated but not emitted as events.
   Fix: Emit token_count event after each API call with
        prompt_tokens, completion_tokens, estimated_cost.

4. Recursion depth monitoring
   Gap: No spawn depth counter exists. Cannot answer "how deep is
   the current delegation chain?"
   Fix: _SPAWN_DEPTH ContextVar (see Part Three).

5. Replay capability
   Gap: .hermes/sessions/*.json dumps exist and are replayable,
   but there is no API endpoint to retrieve them.
   Fix: Add GET /v1/sessions/{session_id}/replay to api_server.py
   that returns the request dumps for a session.

OPERATOR OBSERVABILITY CHECKLIST
==================================
Q: What happened?
A: agent.log with session context filter: `hermes logs --session <id>`

Q: Why did it happen?
A: Request dump in .hermes/sessions/ for the turn

Q: Which agent caused it?
A: session_id in every log line. Subagent turns log separately.

Q: Which tool executed?
A: tool_call entries in agent.log + session DB tool_calls column

Q: What failed?
A: error_classifier reason logged at WARNING level in errors.log

Q: Where did divergence begin?
A: MISSING. No event that marks "this is where the plan changed."
   The model's reasoning is captured in <think> tags in trajectory
   but not surfaced as an observable event.
   Fix: Emit a plan_divergence event when fallback_depth increases
   or when compression is triggered unexpectedly.
```

---

# PART NINE: FAILURE CONTAINMENT
## Detection, containment, and recovery for each risk

---

```
RISK 1: INFINITE RECURSION (subagent spawn loop)
─────────────────────────────────────────────────
Detection: _SPAWN_DEPTH ContextVar (currently missing)
Containment: MAX_SPAWN_DEPTH = 2; raise DelegationDepthError at depth > 1
Recovery: DelegationDepthError becomes tool result: "Max delegation depth reached"
Status: NEEDS IMPLEMENTATION

RISK 2: PLANNER DRIFT (model ignores plan, chases tangents)
────────────────────────────────────────────────────────────
Detection: IterationBudget.remaining decreasing without task progress
           Tool guardrail SAME_TOOL_FAILURE warnings
Containment: Budget exhaustion halts the loop. Grace call gives one more chance.
Recovery: Budget halt → return partial result to user
Status: ADEQUATE. Hard_stop_enabled=True for background tasks recommended.

RISK 3: HALLUCINATED SUCCESS (model claims task done, it isn't)
────────────────────────────────────────────────────────────────
Detection: _turn_failed_file_mutations dict (already implemented)
           Checks if write_file/patch calls succeeded vs. model claiming success
Containment: Advisory footer appended to response ("Note: these files were not
             successfully written: ...")
Recovery: User re-issues task or model retries on next turn
Status: PARTIAL. Only covers file mutations. No verification for other tool types.
Fix needed: Extend to terminal commands (check exit_code) and API calls.

RISK 4: MEMORY POISONING (bad writes corrupt memory store)
───────────────────────────────────────────────────────────
Detection: No current detection for semantic corruption
Containment: Memory writes are append-only (not destructive updates)
Recovery: Manual deletion via hermes memory --delete
Status: WEAK. No automated detection.
Fix: Add memory validation at write time (size cap, schema check, PII filter).
     Add memory integrity check at session start (compare entry count vs. expected).

RISK 5: CRITIC DEADLOCK (not applicable to this architecture)
──────────────────────────────────────────────────────────────
This system uses a single-model loop, not a critic/generator pair.
The "critic" function is performed by the guardrail controller and
error classifier, neither of which can deadlock.
Status: NOT APPLICABLE

RISK 6: EXECUTION STORMS (parallel tool calls overwhelming resources)
──────────────────────────────────────────────────────────────────────
Detection: Gateway concurrent session limiter
Containment: Browser MCP: supports_parallel_tool_calls: false
             Agent: single-threaded tool dispatch per turn
             Gateway: max_concurrent_sessions config limit
Recovery: Queue backpressure (platform-specific)
Status: ADEQUATELY MITIGATED for single-user deployment.
        For multi-user: verify max_concurrent_sessions is set appropriately.

RISK 7: RUNAWAY SPAWNING (delegate_task called in tight loop)
─────────────────────────────────────────────────────────────
Detection: Missing (no spawn counter)
Containment: IterationBudget (parent) consumed by each spawn + wait cycle
Recovery: Budget exhaustion
Status: PARTIAL. Add spawn depth counter from Risk 1 fix.

RISK 8: SILENT FAILURE (tool fails, model proceeds as if successful)
─────────────────────────────────────────────────────────────────────
Detection: tool_result_classification.py + ToolCallGuardrailController
           _detect_tool_failure() in display.py
Containment: Guardrail appends failure count to tool result
             Model sees failure status in next context window
Recovery: Model should self-correct; guardrail warns on repeat failure
Status: ADEQUATE for detected failures.
        Gap: some failures return success-looking output (exit code 0 with
             error message in stdout). These are undetected.

RISK 9: STALE CONTEXT DEPENDENCE (old session data misleads model)
────────────────────────────────────────────────────────────────────
Detection: Preflight compression check before turn starts
           Context compressor tracks token count
Containment: Compression triggered at threshold_tokens
             Compression summarizes and truncates old messages
Recovery: Compression creates new session segment preserving recent context
Status: WELL IMPLEMENTED. The preflight compression is particularly good —
        it handles the case where a user switches to a small-context model
        with an existing large session.
```

---

# PART TEN: REAL ARCHITECTURE
## Current topology and proposed delta

---

```
CURRENT RUNTIME TOPOLOGY
=========================

    [Telegram Bot API]
          │
          │ polling (telegram_network.py, retry on disconnect)
          ▼
    [Gateway Process]──────────────────────────────────────────┐
    gateway/run.py                                             │
          │                                                    │
          ├─[Platform Adapters]                                │
          │  telegram.py, discord.py, api_server.py, ...       │
          │                                                    │
          ├─[Session Manager]                                  │
          │  gateway/session.py                                │
          │  gateway/session_context.py                        │
          │                                                    │
          ├─[Agent Cache]                                      │
          │  gateway/session.py._agent_cache                   │
          │  (LRU eviction on idle timeout / config change)    │
          │                                                    │
          ├─[Message Delivery]                                  │
          │  gateway/delivery.py                               │
          │  (streaming, chunked, reply threading)             │
          │                                                    │
          └─[Memory Monitor]                                   │
             gateway/memory_monitor.py                        │
                                                              │
    ┌─────────────────────────────────────────────────────────┘
    │  (spawns per-session)
    ▼
    [AIAgent Instance]
    run_agent.py → AIAgent
          │
          ├─[Conversation Loop]
          │  agent/conversation_loop.py
          │   ├─ Intent Classification (tool_router.py)
          │   ├─ Context Management (context_compressor.py)
          │   ├─ System Prompt Cache (prompt_builder.py)
          │   ├─ API Call + Stream (transports/)
          │   ├─ Error Classification (error_classifier.py)
          │   ├─ Retry + Fallback (retry_utils.py)
          │   ├─ Tool Dispatch (tool_executor.py)
          │   └─ Guardrails (tool_guardrails.py)
          │
          ├─[Tool Registry]
          │  tools/registry.py
          │  tools/ (50+ tool implementations)
          │  MCP tool processes (npx, subprocess)
          │
          ├─[Memory System]
          │  agent/memory_manager.py
          │  tools/memory_tool.py
          │  .hermes/memories/
          │
          ├─[Session DB]
          │  hermes_state.py → .hermes/state.db (SQLite)
          │
          └─[Background Review]
             agent/background_review.py (fork thread)

    [API Server] (port 8642, optional)
    gateway/platforms/api_server.py
    ├─ /v1/chat/completions (OpenAI compat)
    ├─ /v1/runs/* (lifecycle + SSE events)
    └─ /v1/models, /health

    [TUI Gateway] (optional, --tui flag)
    tui_gateway/server.py
    ├─ event_publisher.WsPublisherTransport (→ dashboard)
    └─ tui_gateway/ws.py (← dashboard)

    [Web Dashboard] (web/, port 5173 dev)
    React/Vite PWA
    ├─ Connects to tui_gateway WS
    └─ Reads /api/events SSE stream


PROPOSED DELTA (minimal, targeted fixes only)
==============================================

DELTA 1: Consolidate TurnState (refactor, no behavior change)
─────────────────────────────────────────────────────────────
File: agent/turn_state.py (new file)

@dataclasses.dataclass
class RetryCounters:
    invalid_tool: int = 0
    invalid_json: int = 0
    empty_content: int = 0
    incomplete_scratchpad: int = 0
    codex_incomplete: int = 0
    thinking_prefill: int = 0
    post_tool_empty_retried: bool = False
    unicode_passes: int = 0

@dataclasses.dataclass
class TurnState:
    session_id: str
    task_id: str
    turn_index: int
    provider: str
    model: str
    intent: Intent = Intent.GENERAL
    fallback_depth: int = 0
    compression_passes: int = 0
    spawn_depth: int = 0         # ← NEW
    system_prompt_hash: str = "" # ← NEW
    exit_reason: str = "unknown"
    retries: RetryCounters = dataclasses.field(default_factory=RetryCounters)

Replace 14 scattered agent._ attrs with turn_state.retries.* accesses.
This is a pure refactor — no behavior changes, just structural clarity.

DELTA 2: Add spawn depth enforcement
──────────────────────────────────────
File: tools/delegate_tool.py

import contextvars
_SPAWN_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar(
    "hermes_spawn_depth", default=0
)
MAX_SPAWN_DEPTH = 2

def _execute_delegate_task(agent, ...):
    depth = _SPAWN_DEPTH.get()
    if depth >= MAX_SPAWN_DEPTH:
        return {"error": f"Delegation depth limit ({MAX_SPAWN_DEPTH}) reached. "
                          "Cannot spawn further subagents from a subagent."}
    token = _SPAWN_DEPTH.set(depth + 1)
    try:
        return _run_subagent(...)
    finally:
        _SPAWN_DEPTH.reset(token)

DELTA 3: Wire Telegram events to PWA
──────────────────────────────────────
File: gateway/platforms/telegram.py

Add at message receipt:
    _emit_event("message.received", {
        "session_id": session_id,
        "user_id": user_id,
        "platform": "telegram",
        "content_preview": content[:100],
        "timestamp": time.time(),
    })

Add at agent dispatch:
    _emit_event("agent.turn.started", {
        "session_id": session_id,
        "provider": agent.provider,
        "model": agent.model,
    })

Add at response delivery:
    _emit_event("agent.turn.completed", {
        "session_id": session_id,
        "exit_reason": result.get("exit_reason", "unknown"),
        "token_count": result.get("usage", {}).get("total_tokens", 0),
        "turn_index": agent._user_turn_count,
    })

Use existing WsPublisherTransport if connected, else log only.
These three emit calls are the ENTIRE required change.

DELTA 4: Tool output size cap (consistent enforcement)
────────────────────────────────────────────────────────
File: agent/tool_executor.py (or wherever tool results are assembled)

Before appending tool result to messages[]:
    result_str = str(tool_result)
    if len(result_str) > MAX_TOOL_RESULT_CHARS:  # e.g. 65536
        result_str = result_str[:MAX_TOOL_RESULT_CHARS] + (
            f"\n[TRUNCATED: result exceeded {MAX_TOOL_RESULT_CHARS} chars]"
        )

This is a 5-line change. It prevents a single large tool result from
causing context overflow on the next API call.

DELTA 5: Add wall-clock turn timeout
──────────────────────────────────────
File: gateway/session.py or conversation_loop.py

Add to config.yaml:
    agent:
      turn_timeout_seconds: 600  # 10 minutes max per turn

In the gateway, wrap the agent.run_conversation() call:
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(agent.run_conversation, ...),
            timeout=turn_timeout_seconds
        )
    except asyncio.TimeoutError:
        agent._set_interrupt(True)
        result = {"response": "Turn timed out after 10 minutes.",
                  "exit_reason": "turn_timeout"}

NONE of these deltas require architectural redesign.
Each is a targeted addition to an existing well-structured codebase.


DEPLOYMENT PATH (current → production hardened)
================================================

CURRENT STATE:
  - Single process, Windows, running 17+ hours
  - Telegram connected, auto-recovering network errors
  - 26MB RSS (extremely lean)
  - Config-driven: config.yaml in .hermes/

STEP 1 (this week): Apply Deltas 1-5 above
  - No architectural risk
  - Each delta is independently testable
  - Delta 3 immediately gives PWA live events from Telegram

STEP 2 (next week): Add turn_timeout, log rotation, session max age
  - Config additions with safe defaults
  - No code risk

STEP 3 (when needed): Docker containerization
  - Dockerfile already exists
  - docker-compose.yml already exists
  - Only change needed: ensure .hermes/ is mounted as volume

STEP 4 (multi-user): Add rate limiting per user_id at gateway layer
  - gateway/signal_rate_limit.py already exists for Signal
  - Port pattern to Telegram adapter

STEP 5 (observability): Connect hermes-ui PWA to real event stream
  - After Delta 3, the events exist
  - Point hermes-ui WS client at existing tui_gateway/ws.py endpoint
  - OR expose /api/pub as a WebSocket (1 endpoint addition to api_server.py)
```

---

# SUMMARY: PRIORITY ACTION LIST

```
PRIORITY  DELTA  DESCRIPTION                              RISK    EFFORT
────────  ─────  ───────────────────────────────────────  ──────  ──────
P0        D3     Wire Telegram events to PWA              LOW     2h
P0        D4     Consistent tool output size cap          LOW     1h
P1        D2     Spawn depth enforcement                  LOW     2h
P1        D5     Wall-clock turn timeout                  LOW     3h
P2        D1     TurnState dataclass refactor             MEDIUM  4h
P2        —      Log rotation config                      LOW     30min
P2        —      Session max age config                   LOW     30min
P3        —      Memory entry size caps                   LOW     2h
P3        —      Memory deduplication at write            MEDIUM  4h
P4        —      Hard_stop_enabled=True for background    LOW     5min
P4        —      Tool description injection filter        MEDIUM  4h
```

**The system is fundamentally sound. The conversation loop, error
classifier, tool router, and guardrail system are well-engineered and
battle-tested. The gaps are specific and fixable without redesign.**

**The biggest single-turn win is Delta 3: wire three emit() calls in
telegram.py and the PWA becomes a live mission control dashboard for
real Telegram conversations. That is a 2-hour change.**
