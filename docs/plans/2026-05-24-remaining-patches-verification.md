# Remaining Patches Verification Report
## `docs/plans/2026-05-24-remaining-patches-verification.md`

**Date:** 2026-05-24  
**Engineer:** Claude (Principal Systems — automated patch session)  
**Codebase:** `hermes-telegram-harness`  
**Files modified:** `agent/tool_executor.py`, `gateway/run.py`

---

## 0. Starting State

The previous patch session applied 6/10 intended changes and left four artefacts:

| Issue | File | Lines |
|---|---|---|
| Duplicate `_cap_tool_result_for_context` helper (import + fn body copied twice) | `tool_executor.py` | 84–116 |
| Duplicate `_cap_tool_result_for_context(...)` call (applied twice on same line) | `tool_executor.py` | 511–512 |
| Duplicate `_emit_turn_event` method definition | `run.py` | 7879–7900 |
| `agent.turn.completed` / `agent.turn.error` events not emitted | `run.py` | — |
| `asyncio.TimeoutError` from `wait_for` not caught | `run.py` | — |

---

## 1. What Changed

### Fix 1 — `agent/tool_executor.py`: remove duplicate helper
**Function:** module-level (between import block and `logger =`)

**Before (lines 83–117):**
```python
    return truncated + notice
from tools.budget_config import DEFAULT_RESULT_SIZE_CHARS as _MAX_TOOL_RESULT_CHARS


def _cap_tool_result_for_context(result: str, tool_name: str) -> str:
    """Hard cap on string tool results ..."""
    ...
    return truncated + notice

logger = logging.getLogger(__name__)
```

**After:**
```python
    return truncated + notice

logger = logging.getLogger(__name__)
```

*Diff: `-33` lines. One canonical definition remains.*

---

### Fix 2 — `agent/tool_executor.py`: remove duplicate cap call
**Function:** `execute_tool_calls_concurrent` (parallel path)

**Before (lines 511–512):**
```python
        function_result = _cap_tool_result_for_context(function_result, name)
        function_result = _cap_tool_result_for_context(function_result, name)
        _tool_content = agent._tool_result_content_for_active_model(name, function_result)
```

**After:**
```python
        function_result = _cap_tool_result_for_context(function_result, name)
        _tool_content = agent._tool_result_content_for_active_model(name, function_result)
```

*Diff: `-1` line. Cap applied exactly once per tool result.*

---

### Fix 3 — `gateway/run.py`: remove duplicate `_emit_turn_event` method
**Class:** `GatewayRunner` (lines 7879–7900 removed)

**Before:** Two identical `def _emit_turn_event(...)` method bodies separated by a blank line — Python silently uses the second definition, but the duplication is confusing and increases file size unnecessarily.

**After:** One definition at line 7856. `-23` lines.

---

### Fix 4a — `gateway/run.py`: emit `agent.turn.completed`
**Function:** `_handle_message_with_agent` — inserted after the `"response ready"` logger.info call

**Before (line 8590):**
```python
            )

            # Successful turn — clear any stuck-loop counter for this session.
```

**After:**
```python
            )

            # ── PWA telemetry: agent.turn.completed ─────────────────────────
            self._emit_turn_event(
                "agent.turn.completed",
                session_key=session_key or "",
                source=source,
                session_id=session_entry.session_id,
                exit_reason=agent_result.get("exit_reason", "complete"),
                api_calls=_api_calls,
                duration_secs=round(_response_time, 2),
                response_chars=_resp_len,
                failed=bool(agent_result.get("failed")),
            )

            # Successful turn — clear any stuck-loop counter for this session.
```

*Diff: `+13` lines. Emitted on every successful turn path including failed-but-returned turns.*

---

### Fix 4b — `gateway/run.py`: emit `agent.turn.error` on exception
**Function:** `_handle_message_with_agent` — `except Exception as e:` block at line 8913

**Before:**
```python
        except Exception as e:
            ...
            logger.exception("Agent error in session %s", session_key)
            error_type = type(e).__name__
```

**After:**
```python
        except Exception as e:
            ...
            logger.exception("Agent error in session %s", session_key)
            # ── PWA telemetry: agent.turn.error ─────────────────────────────
            self._emit_turn_event(
                "agent.turn.error",
                session_key=session_key or "",
                source=source,
                session_id=getattr(session_entry, "session_id", "") if "session_entry" in dir() else "",
                error_type=type(e).__name__,
                exit_reason="exception",
            )
            error_type = type(e).__name__
```

*Diff: `+9` lines. Error type exposed to PWA without leaking stack trace or secrets.*

---

### Fix 5 — `gateway/run.py`: catch `asyncio.TimeoutError` from `wait_for`
**Function:** `_run_agent` inner scope — after the inactivity poll loop exits, before "Track fallback model state"

**Before:** No handler. A `TimeoutError` from `wait_for` would propagate as `_executor_task.exception()` but be silently swallowed by `result_holder[0]` remaining `None`, causing a `None`-response delivery bug.

**After (inserted block, `+40` lines):**
```python
            # ── Wall-clock turn timeout (asyncio.wait_for) ──────────────────
            if (
                _executor_task.done()
                and not _executor_task.cancelled()
                and _executor_task.exception() is not None
                and isinstance(_executor_task.exception(), asyncio.TimeoutError)
            ):
                _t = int(_turn_timeout_raw)
                _wall_agent = agent_holder[0]
                if _wall_agent is not None:
                    try:
                        _wall_agent.interrupt()
                    except Exception:
                        pass
                response = {
                    "final_response": (
                        f"⏱️ Turn cancelled after {_t}s wall-clock limit. "
                        "Break your request into smaller steps or increase "
                        "`agent.turn_timeout_seconds` in config.yaml."
                    ),
                    "messages": ..., "api_calls": 0, "tools": [],
                    "history_offset": 0, "failed": True,
                }
                self._emit_turn_event("agent.turn.error", ..., exit_reason="turn_timeout", ...)
                logger.warning("Wall-clock turn timeout (%ss) for session %s", ...)
```

*Agent thread is interrupted, graceful response delivered, event emitted.*

---

### Fix 6 — `gateway/run.py`: emit `agent.turn.error` on inactivity timeout
**Function:** `_run_agent` inner scope — inside the inactivity-timeout branch, after `_timed_out_agent.interrupt()`

**After (`+11` lines):**
```python
                # ── PWA telemetry: agent.turn.error (inactivity) ────────────
                self._emit_turn_event(
                    "agent.turn.error",
                    session_key=session_key or "",
                    source=source,
                    ...,
                    error_type="InactivityTimeout",
                    exit_reason="inactivity_timeout",
                    timeout_secs=int(_agent_timeout),
                )
```

---

## 2. Verification

All checks run via `C:\Projects\verify.py` + `C:\Projects\verify2.py` from the repo root.

### Command
```
C:\Python314\python.exe C:\Projects\verify2.py
# cwd: C:\Users\jacef\.gemini\antigravity-ide\scratch\hermes-telegram-harness
```

### Results: **25/25 passed, 0 failed**

| Check | Result |
|---|---|
| `syntax:agent/tool_executor.py` | PASS |
| `syntax:gateway/run.py` | PASS |
| `import:tool_output_limits` (max=100,000) | PASS |
| `import:WsPublisherTransport` | PASS |
| `cap:short-passthrough` | PASS |
| `cap:dict-passthrough` | PASS |
| `cap:truncated` (100,164 < 105,000) | PASS |
| `cap:notice-present` | PASS |
| `cap:not-called-twice` (count=1) | PASS |
| `emit:no-publisher-no-crash` | PASS |
| `emit:event-recorded` | PASS |
| `emit:type` | PASS |
| `emit:session_key` | PASS |
| `emit:exit_reason` | PASS |
| `emit:api_calls` | PASS |
| `emit:ts-present` | PASS |
| `emit:platform` | PASS |
| `emit:error-type` | PASS |
| `emit:exit-timeout` | PASS |
| `emit:timeout-secs` | PASS |
| `timeout:task-done` | PASS |
| `timeout:not-cancelled` | PASS |
| `timeout:is-TimeoutError` | PASS |
| `seq:length` (`['message.received', 'agent.turn.started', 'agent.turn.completed']`) | PASS |
| `seq:msg-recv` / `seq:started` / `seq:completed` | PASS |

**Expected stderr during test run:**
```
WARNING:root:tool big_tool result capped: 105000 -> 100000 chars (no sandbox write)
```
This is correct: the cap helper logs a WARNING when it truncates, exactly as designed.

### Manual Telegram verification steps
1. Start gateway: `python -m hermes --gateway`
2. Set env: `HERMES_WS_PUB_URL=ws://localhost:5173/api/pub`  
   (or start the PWA dev server and set this in `.hermes/config.yaml` as `agent.ws_pub_url`)
3. Send any message from Telegram
4. In PWA Logs Viewer: expect three events in order:
   - `message.received` with `content_preview`
   - `agent.turn.started` with `session_id`
   - `agent.turn.completed` with `exit_reason`, `api_calls`, `duration_secs`
5. To test turn timeout: set `agent.turn_timeout_seconds: 3` in `.hermes/config.yaml`,
   send "sleep for 60 seconds" — expect `agent.turn.error` with `exit_reason: turn_timeout`
   within ~3 seconds, and a graceful Telegram reply.

---

## 3. Complete Delta State After All Sessions

| Delta | Status | Files |
|---|---|---|
| A: `_cap_tool_result_for_context` at both choke-points | ✅ Complete | `agent/tool_executor.py` |
| B: `turn_timeout_seconds` config bridge | ✅ Complete | `gateway/run.py:710` |
| B: `asyncio.wait_for` wrapping executor | ✅ Complete | `gateway/run.py:17233` |
| B: `TimeoutError` handler + graceful response | ✅ Complete | `gateway/run.py:17394` |
| B: `agent.turn.error` on inactivity timeout | ✅ Complete | `gateway/run.py:17355` |
| C: `_ws_publisher` on `GatewayRunner.__init__` | ✅ Complete | `gateway/run.py:1518` |
| C: `_emit_turn_event` helper method | ✅ Complete | `gateway/run.py:7856` |
| C: `message.received` emit | ✅ Complete | `gateway/run.py:7913` |
| C: `agent.turn.started` emit | ✅ Complete | `gateway/run.py:7930` |
| C: `agent.turn.completed` emit | ✅ Complete | `gateway/run.py:8591` |
| C: `agent.turn.error` emit (exception path) | ✅ Complete | `gateway/run.py:8921` |
| C: `agent.turn.error` emit (timeout path) | ✅ Complete | `gateway/run.py:17394` |

---

## 4. Remaining Risk and Next Step

**Remaining risk:** The `_ws_publisher` is initialized in `GatewayRunner.__init__` from
`HERMES_WS_PUB_URL`. If the env var is not set (the default), all six `_emit_turn_event`
calls are silent no-ops and the PWA receives no events. This is intentional and safe —
but it means the feature is invisible until `HERMES_WS_PUB_URL` is configured.

**Next smallest hardening step (one item):** Add `ws_pub_url` to the config bridge at
`gateway/run.py:706–721` alongside the existing `gateway_timeout` bridge:

```python
# in the _agent_cfg config bridge block
if "ws_pub_url" in _agent_cfg:
    os.environ["HERMES_WS_PUB_URL"] = str(_agent_cfg["ws_pub_url"])
```

Then document in `.hermes/config.yaml.example`:
```yaml
agent:
  ws_pub_url: "ws://localhost:5173/api/pub"   # optional: PWA event stream
  turn_timeout_seconds: 600
```

This is a 2-line change and makes the feature discoverable without requiring the user
to know the env var name.
