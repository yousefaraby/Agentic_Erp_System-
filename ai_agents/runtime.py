"""Muse Spark 1.3 and OpenAI Tracing runtime wrapper for Cedarline AI agents."""

import asyncio
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
import os
from pathlib import Path
from typing import Any, AsyncIterator, Callable
from uuid import uuid4

import agents
from agents import Agent, ModelSettings, OpenAIChatCompletionsModel, RunConfig, Runner
from dotenv import load_dotenv
from openai import AsyncOpenAI
from openai.types.shared import Reasoning

from ai_agents.contracts import ERPContext


DEFAULT_META_API_URL = "https://api.meta.ai/v1"
DEFAULT_MUSE_MODEL = "muse-spark-1.3"


def load_project_env(env_path: Path | None = None) -> Path:
    """Load environment variables from the project's .env file."""
    target = env_path or (Path(__file__).resolve().parent.parent / ".env")
    load_dotenv(target)
    return target


class AIRuntime:
    """Manages Meta Muse Spark 1.3 model sessions and optional OpenAI tracing."""

    def __init__(
        self,
        *,
        model_enabled: bool = True,
        tracing_enabled: bool = False,
        api_key: str | None = None,
        base_url: str | None = None,
        model_name: str | None = None,
        trace_api_key: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 1,
        reasoning_effort: str = "minimal",
    ) -> None:
        self.model_enabled = model_enabled
        self.tracing_enabled = tracing_enabled
        self.timeout = timeout
        self.max_retries = max_retries
        self.reasoning_effort = reasoning_effort

        resolved_api_key = (
            api_key if api_key is not None else os.getenv("MODEL_API_KEY", "")
        ).strip()
        resolved_base_url = (
            base_url if base_url is not None else os.getenv("MODEL_BASE_URL", DEFAULT_META_API_URL)
        ).strip() or DEFAULT_META_API_URL
        resolved_model_name = (
            model_name if model_name is not None else os.getenv("MODEL_NAME", DEFAULT_MUSE_MODEL)
        ).strip() or DEFAULT_MUSE_MODEL
        resolved_trace_key = (
            trace_api_key if trace_api_key is not None else os.getenv("OPENAI_API_KEY", "")
        ).strip()

        if model_enabled and not resolved_api_key:
            raise ValueError("Set MODEL_API_KEY in .env before enabling Muse Spark.")
        if tracing_enabled and not resolved_trace_key:
            raise ValueError("Set OPENAI_API_KEY in .env before enabling OpenAI tracing.")

        self.api_key = resolved_api_key
        self.base_url = resolved_base_url
        self.model_name = resolved_model_name
        self.trace_api_key = resolved_trace_key

        if tracing_enabled:
            agents.set_tracing_export_api_key(resolved_trace_key)

    def model_settings(self) -> ModelSettings:
        """Build default ModelSettings with configured reasoning effort."""
        return ModelSettings(reasoning=Reasoning(effort=self.reasoning_effort))

    def run_config(self) -> RunConfig:
        """Build RunConfig disabling sensitive data export when tracing is active."""
        return RunConfig(
            tracing_disabled=not self.tracing_enabled,
            trace_include_sensitive_data=False,
        )

    def trace(self, kind: str) -> tuple[str, AbstractContextManager[Any]]:
        """Start an OpenAI trace context when tracing is enabled, or return a local trace ID."""
        if self.tracing_enabled:
            trace_ctx = agents.trace("Cedarline ERP multi-agent", metadata={"event_kind": kind})
            return trace_ctx.trace_id, trace_ctx
        return f"local_{uuid4().hex}", nullcontext()

    def span(self, name: str) -> AbstractContextManager[Any]:
        """Create a custom tracing span when tracing is enabled."""
        return agents.custom_span(name) if self.tracing_enabled else nullcontext()

    @asynccontextmanager
    async def model_session(self) -> AsyncIterator[OpenAIChatCompletionsModel]:
        """Open an AsyncOpenAI client session bound to the current event loop."""
        if not self.model_enabled:
            raise ValueError("AIRuntime model_session requested while model_enabled=False.")
        async with AsyncOpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            timeout=self.timeout,
            max_retries=self.max_retries,
        ) as client:
            yield OpenAIChatCompletionsModel(model=self.model_name, openai_client=client)

    async def run_agent_async(
        self,
        agent_or_factory: Agent[ERPContext] | Callable[[OpenAIChatCompletionsModel], Agent[ERPContext]],
        input_text: str,
        context: ERPContext,
        *,
        max_turns: int = 8,
    ) -> Any:
        """Execute an agent or factory-built agent inside a managed model session."""
        async with self.model_session() as model:
            agent = (
                agent_or_factory(model)
                if callable(agent_or_factory) and not isinstance(agent_or_factory, Agent)
                else agent_or_factory
            )
            result = await Runner.run(
                agent,
                input_text,
                context=context,
                max_turns=max_turns,
                run_config=self.run_config(),
            )
            return result.final_output

    def run_agent(
        self,
        agent_or_factory: Agent[ERPContext] | Callable[[OpenAIChatCompletionsModel], Agent[ERPContext]],
        input_text: str,
        context: ERPContext,
        *,
        max_turns: int = 8,
    ) -> Any:
        """Synchronous wrapper around run_agent_async."""
        return asyncio.run(
            self.run_agent_async(
                agent_or_factory,
                input_text,
                context,
                max_turns=max_turns,
            )
        )

    def flush(self) -> None:
        """Flush buffered OpenAI traces if tracing is enabled."""
        if self.tracing_enabled and hasattr(agents, "flush_traces"):
            agents.flush_traces()
