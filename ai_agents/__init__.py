"""Multi-agent AI package for Cedarline ERP."""

from ai_agents.contracts import (
    AgentOutcome,
    DraftProposal,
    ERPContext,
    VALID_DRAFT_KINDS,
    register_draft,
    validate_draft,
)
from ai_agents.orchestrator_agent import (
    SPECIALIST_SPECS,
    build_default_specialists,
    build_orchestrator_agent,
    build_placeholder_specialist,
    format_event_prompt,
    run_orchestrator,
    run_orchestrator_async,
)
from ai_agents.runtime import (
    AIRuntime,
    DEFAULT_META_API_URL,
    DEFAULT_MUSE_MODEL,
    load_project_env,
)

__all__ = [
    "AIRuntime",
    "AgentOutcome",
    "DEFAULT_META_API_URL",
    "DEFAULT_MUSE_MODEL",
    "DraftProposal",
    "ERPContext",
    "SPECIALIST_SPECS",
    "VALID_DRAFT_KINDS",
    "build_default_specialists",
    "build_orchestrator_agent",
    "build_placeholder_specialist",
    "format_event_prompt",
    "load_project_env",
    "register_draft",
    "run_orchestrator",
    "run_orchestrator_async",
    "validate_draft",
]
