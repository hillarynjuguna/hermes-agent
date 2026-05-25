"""Tool Router Module for Hermes / Antigravity

Purpose
-------
Keep LLM requests under control by loading only the MCP tool groups that are
relevant to the current user message.

This module is intentionally self-contained and dependency-light so it can be
copied into an existing harness with minimal changes.

Core ideas
----------
1. Classify intent with cheap heuristics first.
2. Select a minimal MCP server subset.
3. Build a compact tool manifest for the model.
4. Expand to full tool schema only on demand.

Typical routing policy
----------------------
- general chat / reasoning -> no MCP tools or a tiny memory toolset
- coding / file edits       -> filesystem (+ optional sqlite)
- web research              -> browser (+ optional memory)
- git / repo work            -> github (+ optional filesystem)
- persistence / recall       -> sqlite

This design reduces schema injection bloat and helps avoid 413 / context
pressure when running smaller, faster models like Groq free-tier models.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence, Tuple
import json
import logging
import re
from datetime import datetime

logger = logging.getLogger(__name__)


class Intent(str, Enum):
    GENERAL = "general"
    CODING = "coding"
    WEB = "web"
    GITHUB = "github"
    MEMORY = "memory"
    AUTOMATION = "automation"
    MULTI_STEP = "multi_step"
    FILESYSTEM = "filesystem"


@dataclass(frozen=True)
class ToolSchema:
    """A single MCP tool description."""

    name: str
    description: str
    input_schema: Mapping[str, Any] = field(default_factory=dict)

    def compact(self) -> Dict[str, Any]:
        """Compact representation for prompt injection."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


@dataclass(frozen=True)
class MCPServer:
    """MCP server metadata plus its discovered tools."""

    name: str
    description: str = ""
    tools: Tuple[ToolSchema, ...] = ()


@dataclass(frozen=True)
class RouterDecision:
    """What the router decided to expose to the model."""

    intent: Intent
    selected_servers: Tuple[str, ...]
    selected_tools: Tuple[str, ...]
    compact_manifest: str
    full_manifest_needed: bool = False
    reasoning: str = ""


@dataclass
class RouterConfig:
    """Configuration knobs for the router."""

    max_tool_manifest_chars: int = 12_000
    include_memory_for_general: bool = False
    include_filesystem_for_general: bool = False
    prefer_minimal_manifest: bool = True
    enable_two_phase_tooling: bool = True

    # Server group policy: adjust these to match your stack.
    server_aliases: Dict[str, str] = field(default_factory=lambda: {
        "fs": "filesystem",
        "file": "filesystem",
        "files": "filesystem",
        "github": "github",
        "git": "github",
        "repo": "github",
        "browser": "browser",
        "web": "browser",
        "scrape": "browser",
        "crawl": "browser",
        "sqlite": "sqlite",
        "db": "sqlite",
        "memory": "sqlite",
        "email": "email",
        "drive": "gdrive",
        "docs": "gdrive",
    })


class ToolRouter:
    """Routes user requests to a minimal set of MCP tools."""

    _CODE_RE = re.compile(
        r"\b(code|bug|fix|patch|refactor|implement|function|class|module|python|javascript|typescript|rust|go|sql)\b",
        re.IGNORECASE,
    )
    _WEB_RE = re.compile(
        r"\b(search|browse|web|website|page|scrape|extract|read this site|look up|current|latest)\b",
        re.IGNORECASE,
    )
    _GITHUB_RE = re.compile(
        r"\b(github|repository|repo|issue|pull request|pr|commit|branch|clone)\b",
        re.IGNORECASE,
    )
    _MEMORY_RE = re.compile(
        r"\b(memory|remember|recall|history|persist|store this|save this|profile)\b",
        re.IGNORECASE,
    )
    _AUTOMATION_RE = re.compile(
        r"\b(automate|workflow|schedule|repeat|watch|monitor|fill form|login|dashboard|download)\b",
        re.IGNORECASE,
    )
    _FILESYSTEM_RE = re.compile(
        r"\b(file|folder|directory|path|rename|move|copy|save to disk|local project)\b",
        re.IGNORECASE,
    )

    def __init__(self, servers: Iterable[MCPServer], config: Optional[RouterConfig] = None) -> None:
        self.config = config or RouterConfig()
        self._servers: Dict[str, MCPServer] = {server.name: server for server in servers}
        self._tool_index: Dict[str, Tuple[str, ToolSchema]] = {}
        self._build_tool_index()

    def _build_tool_index(self) -> None:
        for server_name, server in self._servers.items():
            for tool in server.tools:
                self._tool_index[f"{server_name}.{tool.name}"] = (server_name, tool)

    def add_server(self, server: MCPServer) -> None:
        self._servers[server.name] = server
        self._build_tool_index()

    def classify_intent(self, text: str) -> Intent:
        text = (text or "").strip()
        if not text:
            return Intent.GENERAL

        hits = {
            Intent.CODING: bool(self._CODE_RE.search(text)),
            Intent.WEB: bool(self._WEB_RE.search(text)),
            Intent.GITHUB: bool(self._GITHUB_RE.search(text)),
            Intent.MEMORY: bool(self._MEMORY_RE.search(text)),
            Intent.AUTOMATION: bool(self._AUTOMATION_RE.search(text)),
            Intent.FILESYSTEM: bool(self._FILESYSTEM_RE.search(text)),
        }

        score = {intent: 1 if matched else 0 for intent, matched in hits.items()}
        # Multi-step tasks often combine web + coding + file/repo signals.
        if sum(score.values()) >= 2:
            return Intent.MULTI_STEP

        for intent, matched in hits.items():
            if matched:
                return intent
        return Intent.GENERAL

    def select_servers(self, text: str, *, intent: Optional[Intent] = None) -> Tuple[str, ...]:
        intent = intent or self.classify_intent(text)
        selected: List[str] = []

        def add(name: str) -> None:
            if name in self._servers and name not in selected:
                selected.append(name)

        # Base selection.
        if intent == Intent.GENERAL:
            if self.config.include_memory_for_general:
                add("sqlite")
            if self.config.include_filesystem_for_general:
                add("filesystem")
            return tuple(selected)

        if intent in {Intent.CODING, Intent.FILESYSTEM, Intent.MULTI_STEP}:
            add("filesystem")
        if intent in {Intent.GITHUB, Intent.MULTI_STEP}:
            add("github")
        if intent in {Intent.WEB, Intent.AUTOMATION, Intent.MULTI_STEP}:
            add("browser")
        if intent in {Intent.MEMORY, Intent.MULTI_STEP}:
            add("sqlite")

        # Useful adjuncts.
        if intent in {Intent.AUTOMATION, Intent.MULTI_STEP} and "email" in self._servers:
            add("email")
        if intent in {Intent.AUTOMATION, Intent.MULTI_STEP} and "gdrive" in self._servers:
            add("gdrive")

        return tuple(selected)

    def select_tools(self, text: str, *, intent: Optional[Intent] = None) -> Tuple[str, ...]:
        selected_servers = self.select_servers(text, intent=intent)
        tools: List[str] = []
        for server_name in selected_servers:
            server = self._servers.get(server_name)
            if not server:
                continue
            for tool in server.tools:
                tools.append(f"{server_name}.{tool.name}")
        return tuple(tools)

    def build_compact_manifest(self, text: str, *, intent: Optional[Intent] = None) -> RouterDecision:
        intent = intent or self.classify_intent(text)
        selected_servers = self.select_servers(text, intent=intent)
        selected_tools = self.select_tools(text, intent=intent)

        grouped = self._group_tools_by_server(selected_servers)
        compact = {
            "intent": intent.value,
            "selected_servers": list(selected_servers),
            "tool_groups": grouped,
            "timestamp_utc": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        }

        manifest = json.dumps(compact, ensure_ascii=False, indent=2)
        full_needed = len(manifest) > self.config.max_tool_manifest_chars
        if full_needed and self.config.prefer_minimal_manifest:
            manifest = self._compress_manifest(compact)

        reasoning = self._reason_for_intent(intent, selected_servers)
        return RouterDecision(
            intent=intent,
            selected_servers=selected_servers,
            selected_tools=selected_tools,
            compact_manifest=manifest,
            full_manifest_needed=full_needed,
            reasoning=reasoning,
        )

    def render_system_tool_section(self, text: str, *, intent: Optional[Intent] = None) -> str:
        """Return a prompt-ready tool section with only selected tools."""
        decision = self.build_compact_manifest(text, intent=intent)
        lines = [
            "You have access to the following MCP tools for this request:",
            decision.compact_manifest,
            "",
            "Use only the tools listed above unless the task clearly requires a second phase.",
            "If you need another tool group, ask for it explicitly in your next reasoning step.",
        ]
        return "\n".join(lines)

    def route_for_message(self, message: str) -> RouterDecision:
        """Main entry point used by the agent runtime."""
        decision = self.build_compact_manifest(message)
        logger.info(
            "tool-router decision intent=%s servers=%s tools=%d full_manifest_needed=%s",
            decision.intent.value,
            ",".join(decision.selected_servers) or "<none>",
            len(decision.selected_tools),
            decision.full_manifest_needed,
        )
        return decision

    def expand_tool(self, tool_fqn: str) -> Optional[Dict[str, Any]]:
        """Return the full schema for one tool when the agent requests it."""
        item = self._tool_index.get(tool_fqn)
        if not item:
            return None
        server_name, tool = item
        return {
            "server": server_name,
            "tool": tool.compact(),
        }

    def build_two_phase_prompt(self, message: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Two-phase mode: send a tiny router prompt first, then expand if needed.

        Returns
        -------
        (prompt_section, hint)
            prompt_section: a compact tool summary to inject into the model.
            hint: optional metadata the runtime can keep around for phase 2.
        """
        decision = self.route_for_message(message)
        prompt_section = self.render_system_tool_section(message, intent=decision.intent)
        hint = {
            "intent": decision.intent.value,
            "selected_servers": list(decision.selected_servers),
            "selected_tools": list(decision.selected_tools),
            "full_manifest_needed": decision.full_manifest_needed,
        }
        return prompt_section, hint

    def _group_tools_by_server(self, selected_servers: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for server_name in selected_servers:
            server = self._servers.get(server_name)
            if not server:
                continue
            grouped[server_name] = [tool.compact() for tool in server.tools]
        return grouped

    @staticmethod
    def _compress_manifest(compact: Mapping[str, Any]) -> str:
        # Keep the shortest useful view if the manifest grows too much.
        minimal = {
            "intent": compact.get("intent"),
            "selected_servers": compact.get("selected_servers", []),
            "tool_groups": {
                server: [t.get("name") for t in tools]
                for server, tools in compact.get("tool_groups", {}).items()
            },
        }
        return json.dumps(minimal, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _reason_for_intent(intent: Intent, selected_servers: Sequence[str]) -> str:
        if intent == Intent.GENERAL:
            return "No MCP tools required; keep the request compact."
        if intent == Intent.MULTI_STEP:
            return f"Multi-step task detected; loading coordinated tool groups: {', '.join(selected_servers) or 'none'}."
        return f"Loading focused tool groups for {intent.value}: {', '.join(selected_servers) or 'none'}."


# ---------------------------------------------------------------------------
# Default server factory helpers
# ---------------------------------------------------------------------------

def build_dynamic_router(tools: List[Dict[str, Any]], config: Optional[RouterConfig] = None) -> ToolRouter:
    """Build a ToolRouter dynamically from a list of actual OpenAI-style tool schemas.
    
    This replaces the hardcoded `default_servers` by inspecting the tool prefix
    (e.g. `mcp_github_create_issue` -> server: `github`).
    """
    server_map: Dict[str, List[ToolSchema]] = {}
    
    for t in tools:
        if t.get("type") != "function":
            continue
            
        fn = t.get("function", {})
        name = fn.get("name", "")
        desc = fn.get("description", "")
        schema = fn.get("parameters", {})
        
        # Infer server name from the prefix
        server_name = "core"
        if name.startswith("mcp_"):
            parts = name.split("_", 2)
            if len(parts) >= 3:
                server_name = parts[1]
                
        if server_name not in server_map:
            server_map[server_name] = []
            
        server_map[server_name].append(ToolSchema(name=name, description=desc, input_schema=schema))
        
    mcp_servers = [
        MCPServer(name=srv, description=f"Tools for {srv}", tools=tuple(ts))
        for srv, ts in server_map.items()
    ]
    
    return ToolRouter(mcp_servers, config=config)



