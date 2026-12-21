"""NexusCore Deterministic Tool-Grounded Agent Core (Increments 3.1–3.2).

Zero LLM calls, zero external API credentials, zero database mutations, and zero
autonomous hardware control. All tools are strictly read-only with server-injected
TrustedAuthContext scope enforcement.
"""

from __future__ import annotations

AGENT_CONTRACT_VERSION = "1.0"
EXECUTION_MODE = "deterministic_tool_core"
