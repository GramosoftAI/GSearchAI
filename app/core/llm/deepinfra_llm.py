"""DeepInfra LLM Client — routed strictly through the Stage 3.1 Universal AI Gateway (Phase 3.2).

SECURITY INVARIANTS:
- Zero direct DeepInfra HTTP calls (`post` / `stream`) exist in this module; every outbound
  LLM, rerank, and vision OCR request traverses `UniversalAIGatewayClient` ->
  `PrivacyGatewayEgressEnforcer` -> `DeepInfraProviderAdapter`.
- Missing or invalid `PrivacyRequestContext` fails closed (`EgressContextValidationError`).
- `AIGatewayError` exceptions are NEVER swallowed, retried as direct calls, or turned into
  fallback template/score/inline-error strings.
- Raw prompts, messages, rerank documents, OCR images, base64 payloads, API keys, and upstream
  response bodies are NEVER logged or stored in usage previews.
- External image transmission (`vision_ocr`) remains denied by default unless the configured
  gateway holds a trusted policy `image_authorizer` and signing key.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

import httpx

from app.core.llm.routing import LLMTask

from ..billing.utils import is_billing_enabled
from ..config import get_settings

if TYPE_CHECKING:
    from app.core.llm.gateway import UniversalAIGatewayClient
    from app.modules.privacy_gateway.schemas import PrivacyRequestContext

DEEPINFRA_PROVIDER_ID = "deepinfra"


def _gw_mod():
    from app.core.llm import gateway as _mod
    return _mod


def _rt_mod():
    from . import deepinfra_runtime as _mod
    return _mod

logger = logging.getLogger(__name__)
settings = get_settings()

_GATEWAY_PREVIEW_RE = re.compile(r"^\[gateway:[0-9a-f]{12}\]$")
_TASK_LABEL_MAP: dict[str, str] = {
    "answer": "rag_answer",
    "answer_generation": "rag_answer",
    "rag": "rag_answer",
    "rag_answer": "rag_answer",
    "chat": "chat",
    "conversation": "conversation",
    "query_rewrite": "query_rewrite",
    "rewrite": "query_rewrite",
    "summarize": "summarize",
    "summary": "summarize",
    "extract": "extract",
    "extraction": "extract",
    "entity_extraction": "extract",
    "triplet_extraction": "extract",
    "intent": "classification",
    "classification": "classification",
    "routing": "routing",
    "router": "routing",
    "query_routing": "routing",
    "planning": "routing",
    "planner": "routing",
    "nl_to_cypher": "graph_rag",
    "graph_rag": "graph_rag",
    "sql": "sql_generation",
    "sql_generation": "sql_generation",
    "nl_to_sql": "nl_to_sql",
    "rerank": "rerank",
    "reranker": "rerank",
    "reranking": "rerank",
    "embedding": "embedding",
    "vision_ocr": "vision_ocr",
    "ocr": "vision_ocr",
    "synthesis": "synthesis",
    "draft": "draft",
    "title": "title_generation",
    "title_generation": "title_generation",
    "follow_up": "follow_up",
    "evaluation": "evaluation",
    "memory": "memory_extract",
    "memory_extract": "memory_extract",
    "general": "general",
    "generate_cloud": "general",
    "unit_test": "unit_test",
}


class LLMAuthOrBillingError(Exception):
    """Raised when LLM provider returns non-retryable 401/402/403 client errors."""

    def __init__(self, message: str, status_code: Optional[int] = None, raw_response: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        # Never retain raw upstream bodies that could echo prompts or sensitive context.
        self.raw_response = None


class LLMRequestError(Exception):
    """Raised on per-request non-retryable 4xx client errors (400, 404, 413, 422, etc.)."""

    def __init__(self, message: str, status_code: Optional[int] = None, raw_response: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.raw_response = None


def strip_think_tags(text: str) -> str:
    """Remove <think>...</think> reasoning blocks from model output."""
    if not text:
        return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if "<think>" in cleaned:
        cleaned = cleaned[: cleaned.index("<think>")].strip()
    return cleaned


def _task_label(task: Any) -> str:
    """Normalize a task identifier (enum, string, or None) to a compact label."""
    if task is None:
        return "unknown"
    return task.value if hasattr(task, "value") else str(task)


def _map_gateway_task_label(task: Any) -> Optional[str]:
    """Map caller task identifier onto Stage 3.1 `ALLOWED_TASK_LABELS` safely."""
    allowed = _gw_mod().ALLOWED_TASK_LABELS
    raw = _task_label(task).strip().lower()
    if raw in allowed:
        return raw
    return _TASK_LABEL_MAP.get(raw)


def _parse_response_format(
    response_format: Any,
) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """Validate and translate OpenAI-style response_format onto strict Stage 3.1 options."""
    gw = _gw_mod()
    if response_format is None:
        return None, None
    if not isinstance(response_format, dict):
        raise gw.ProviderConfigurationError(
            "response_format must be a validated mapping.",
            provider_id=DEEPINFRA_PROVIDER_ID,
        )
    rf_type = response_format.get("type")
    if rf_type == "text":
        return "text", None
    if rf_type == "json_object":
        return "json_object", None
    if rf_type == "json_schema":
        schema_obj = response_format.get("json_schema")
        if not isinstance(schema_obj, dict):
            raise gw.ProviderConfigurationError(
                "response_format with type='json_schema' requires a dict 'json_schema'.",
                provider_id=DEEPINFRA_PROVIDER_ID,
            )
        return "json_schema", schema_obj
    raise gw.ProviderConfigurationError(
        "Unsupported response_format type for DeepInfra gateway request.",
        provider_id=DEEPINFRA_PROVIDER_ID,
    )


def _map_provider_exception(exc: Any) -> Exception:
    """Translate HTTP status metadata into legacy client error types without leaking bodies."""
    if exc.status_code in (401, 402, 403):
        return LLMAuthOrBillingError(
            f"Auth or billing LLM error '{exc.status_code}'.",
            status_code=exc.status_code,
        )
    if exc.status_code is not None and 400 <= exc.status_code < 500 and exc.status_code != 429:
        return LLMRequestError(
            f"Client request error '{exc.status_code}'.",
            status_code=exc.status_code,
        )
    return exc


def _safe_usage_preview(query: str) -> str:
    if isinstance(query, str) and _GATEWAY_PREVIEW_RE.fullmatch(query):
        return query
    return f"[redacted_len={len(query or '')}]"


# Prompt versioning (for A/B testing and rollout tracking)
PROMPT_VERSION = "v1"

# DeepInfra pricing (as of 2026)
PRICE_PER_1M_INPUT_TOKENS = 0.10
PRICE_PER_1M_OUTPUT_TOKENS = 0.15

# Global rate limiter retained for compatibility with external monitors
_llm_semaphore = asyncio.Semaphore(settings.ingestion_llm_concurrency)

# LLM call metrics
_llm_calls = 0
_llm_errors = 0
_llm_fallbacks = 0
_total_prompt_tokens = 0
_total_completion_tokens = 0
_total_cost_estimate = 0.0

_background_tasks: set = set()


def _fire_and_forget(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


_tenant_costs: dict[str, dict[str, Any]] = {}
_agent_costs: dict[str, dict[str, Any]] = {}


@dataclass
class LLMResponse:
    """Structured response from LLM with metrics for billing + optimization."""

    answer: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_estimate: float = 0.0
    prompt_version: str = PROMPT_VERSION
    source: str = "DeepInfra"
    tenant_id: Optional[str] = None
    agent_id: Optional[str] = None


class DeepInfraLLMClient:
    """DeepInfra facade enforcing the Stage 3.1 Universal AI Gateway on every outbound call."""

    _instance: Optional["DeepInfraLLMClient"] = None
    _shared_client: Optional[httpx.AsyncClient] = None

    @classmethod
    def get_instance(cls) -> "DeepInfraLLMClient":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    async def get_client(cls) -> httpx.AsyncClient:
        """Return shared persistent HTTP pool (owned by DeepInfraProviderAdapter)."""
        from .deepinfra_adapter import _get_shared_llm_http_client

        return _get_shared_llm_http_client()

    def __init__(self, *, gateway_client: Optional["UniversalAIGatewayClient"] = None):
        cfg = get_settings()
        self.api_key = cfg.deepinfra_api_key
        self.base_url = cfg.deepinfra_api_url

        if gateway_client is not None:
            gw = _gw_mod()
            if not isinstance(gateway_client, gw.UniversalAIGatewayClient):
                raise gw.ProviderConfigurationError(
                    "gateway_client must be a UniversalAIGatewayClient instance.",
                    provider_id=DEEPINFRA_PROVIDER_ID,
                )
        self._gateway_client = gateway_client

        # Task-specific model assignments — all from settings
        self.model_answer = cfg.model_answer
        self.model_answer_fallback = getattr(cfg, "model_answer_fallback", "deepseek-ai/DeepSeek-V3")
        self.model_answer_try = getattr(cfg, "model_answer_try", 3)
        self.model_extraction = cfg.active_model("extraction")
        self.model_intent = cfg.model_intent
        self.model_nl_to_cypher = cfg.active_model("nl_to_cypher")
        self.model_reranker = cfg.active_model("reranker")
        self.model_memory = cfg.model_memory
        self.model_vision = cfg.model_vision

        # Token limits — all from settings
        self.max_tokens_answer = cfg.max_tokens_answer
        self.max_tokens_extraction = cfg.max_tokens_extraction
        self.max_tokens_intent = cfg.max_tokens_intent
        self.max_tokens_nl_to_cypher = cfg.max_tokens_nl_to_cypher
        self.max_tokens_reranker = cfg.max_tokens_reranker
        self.max_tokens_memory = cfg.max_tokens_memory
        self.max_tokens_vision = cfg.max_tokens_vision

        # Backwards compatibility attributes
        self.deepinfra_model = self.model_answer
        self.gateway_model = self.model_extraction
        self.deepinfra_base_url = f"{self.base_url}/chat/completions"
        self.gateway_base_url = f"{self.base_url}/chat/completions"
        self.deepinfra_api_key = self.api_key
        self.gateway_api_key = self.api_key

        self.timeout = 180.0
        self.max_retries = self.model_answer_try
        self.max_tokens = self.max_tokens_answer
        self.max_answer_length = 2000
        self.temperature = 0.0

        _gw_mod().log_gateway_event(
            "deepinfra_client_init",
            provider_id=DEEPINFRA_PROVIDER_ID,
            model_id=self.model_answer,
            status="ready",
        )

    def _gw(self) -> "UniversalAIGatewayClient":
        return self._gateway_client if self._gateway_client is not None else _rt_mod().get_deepinfra_gateway_client()

    async def vision_ocr(
        self,
        image_bytes: bytes,
        tenant_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        *,
        mime_type: str = "image/jpeg",
        instruction: str = "Extract all text from this image exactly as it appears. Maintains the layout if possible. Do not add any commentary.",
        allow_external_image_transmission: bool = False,
        privacy_context: Optional["PrivacyRequestContext"] = None,
    ) -> str:
        """Perform Vision OCR strictly through the gateway (default-deny image egress)."""
        gw = _gw_mod()
        ctx = _rt_mod().resolve_privacy_context(privacy_context, operation=gw.AIOperationType.VISION_OCR.value)
        req = gw.VisionOCRRequest(
            context=ctx,
            target=gw.ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=gw.validate_model_id(self.model_vision, provider_id=DEEPINFRA_PROVIDER_ID),
                timeout_seconds=min(float(self.timeout), 600.0),
                max_retries=0,
                options=gw.ProviderRequestOptions(
                    max_tokens=self.max_tokens_vision,
                    enable_thinking=False,
                    reasoning_effort="none",
                    task_label="vision_ocr",
                ),
            ),
            image_bytes=image_bytes,
            mime_type=mime_type,  # type: ignore[arg-type]
            instruction=instruction,
            allow_external_image_transmission=allow_external_image_transmission,
        )
        res = await self._gw().extract_vision_ocr(req)
        cost = (res.usage.total_tokens / 1_000_000) * PRICE_PER_1M_INPUT_TOKENS
        self._track_billing(str(ctx.tenant_id), str(ctx.agent_id), cost, res.usage.total_tokens)
        return strip_think_tags(res.extracted_text)

    async def generate(
        self,
        prompt: str,
        system_prompt: str = "You are a helpful assistant.",
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        enable_thinking: bool = False,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        task: Optional[LLMTask] = None,
        *,
        privacy_context: Optional["PrivacyRequestContext"] = None,
    ) -> str:
        """Generic prompt generation routed strictly through the Universal AI Gateway."""
        gw = _gw_mod()
        ctx = _rt_mod().resolve_privacy_context(privacy_context, operation=gw.AIOperationType.TEXT_GENERATION.value)
        model_id = gw.validate_model_id(self.model_extraction, provider_id=DEEPINFRA_PROVIDER_ID)
        retries = max(0, min(int(self.max_retries) - 1, 5))
        req = gw.TextGenerationRequest(
            context=ctx,
            target=gw.ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_id,
                timeout_seconds=min(float(self.timeout), 600.0),
                max_retries=retries,
                options=gw.ProviderRequestOptions(
                    temperature=temperature if temperature is not None else self.temperature,
                    max_tokens=max_tokens or self.max_tokens_extraction,
                    enable_thinking=False,
                    reasoning_effort="none",
                    task_label=_map_gateway_task_label(task) or "extract",
                ),
            ),
            messages=[
                gw.ChatMessage(role="system", content=system_prompt),
                gw.ChatMessage(role="user", content=prompt),
            ],
        )
        try:
            res = await self._gw().generate_text(req)
        except gw.ProviderExecutionError as exc:
            raise _map_provider_exception(exc) from None
        except gw.AIGatewayError:
            raise

        usage = res.usage
        if ctx.tenant_id and usage is not None:
            _fire_and_forget(
                self._log_usage_to_db(
                    tenant_id=str(ctx.tenant_id),
                    user_id=str(ctx.user_id),
                    model_name=res.metadata.model_id,
                    input_tokens=usage.prompt_tokens,
                    output_tokens=usage.completion_tokens,
                    task_type=_task_label(task) if task else "entity_extraction",
                    query=f"[gateway:{res.egress.sanitized_request_sha256[:12]}]",
                )
            )
        return strip_think_tags(res.content)

    async def generate_cloud(
        self,
        prompt: str,
        system_prompt: str = "",
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        enable_thinking: Optional[bool] = False,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
        task: Optional[Any] = None,
        **kwargs,
    ) -> str:
        """Cloud generation routed strictly through the Universal AI Gateway."""
        gw = _gw_mod()
        explicit_ctx = kwargs.get("privacy_context")
        ctx = _rt_mod().resolve_privacy_context(explicit_ctx, operation=gw.AIOperationType.TEXT_GENERATION.value)
        effective_model = gw.validate_model_id(model or self.model_answer, provider_id=DEEPINFRA_PROVIDER_ID)
        rf_type, rf_schema = _parse_response_format(kwargs.get("response_format"))
        stop_arg = kwargs.get("stop")
        req_timeout = min(float(timeout if timeout is not None else self.timeout), 600.0)
        retries = 0 if req_timeout < 10.0 else 2

        req = gw.TextGenerationRequest(
            context=ctx,
            target=gw.ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=effective_model,
                timeout_seconds=req_timeout,
                max_retries=retries,
                options=gw.ProviderRequestOptions(
                    temperature=temperature if temperature is not None else self.temperature,
                    max_tokens=max_tokens or self.max_tokens_answer,
                    stop=stop_arg,
                    enable_thinking=False,
                    reasoning_effort="none",
                    response_format_type=rf_type,  # type: ignore[arg-type]
                    json_schema=rf_schema,
                    task_label=_map_gateway_task_label(task) or "general",
                ),
            ),
            messages=[
                gw.ChatMessage(role="system", content=system_prompt),
                gw.ChatMessage(role="user", content=prompt),
            ],
        )
        try:
            res = await self._gw().generate_text(req)
        except gw.ProviderExecutionError as exc:
            raise _map_provider_exception(exc) from None
        except gw.AIGatewayError:
            raise

        usage = res.usage
        if ctx.tenant_id and usage is not None:
            _fire_and_forget(
                self._log_usage_to_db(
                    tenant_id=str(ctx.tenant_id),
                    user_id=str(ctx.user_id),
                    model_name=res.metadata.model_id,
                    query=f"[gateway:{res.egress.sanitized_request_sha256[:12]}]",
                    input_tokens=usage.prompt_tokens,
                    output_tokens=usage.completion_tokens,
                    task_type=_task_label(task) if task else "generate_cloud",
                )
            )
        return strip_think_tags(res.content)

    async def generate_with_usage(
        self,
        prompt: str,
        system_prompt: str = "You are a helpful assistant.",
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        enable_thinking: bool = False,
        *,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ) -> Dict[str, Any]:
        """Generate text and return token usage via the Universal AI Gateway."""
        gw = _gw_mod()
        ctx = _rt_mod().resolve_privacy_context(
            privacy_context,
            operation=gw.AIOperationType.TEXT_GENERATION_WITH_USAGE.value,
        )
        retries = max(0, min(int(self.max_retries) - 1, 5))
        req = gw.TextGenerationRequest(
            context=ctx,
            target=gw.ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=gw.validate_model_id(self.model_extraction, provider_id=DEEPINFRA_PROVIDER_ID),
                timeout_seconds=min(float(self.timeout), 600.0),
                max_retries=retries,
                options=gw.ProviderRequestOptions(
                    temperature=temperature if temperature is not None else self.temperature,
                    max_tokens=max_tokens or self.max_tokens_extraction,
                    enable_thinking=False,
                    reasoning_effort="none",
                    task_label="extract",
                ),
            ),
            messages=[
                gw.ChatMessage(role="system", content=system_prompt),
                gw.ChatMessage(role="user", content=prompt),
            ],
        )
        try:
            res = await self._gw().generate_with_usage(req)
        except gw.ProviderExecutionError as exc:
            raise _map_provider_exception(exc) from None
        except gw.AIGatewayError:
            raise

        return {
            "content": strip_think_tags(res.content),
            "prompt_tokens": res.usage.prompt_tokens,
            "completion_tokens": res.usage.completion_tokens,
        }

    async def stream_answer(
        self,
        query: str,
        context: str,
        tenant_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        agent_persona: Optional[dict] = None,
        enable_thinking: Optional[bool] = None,
        on_usage_callback: Optional[Callable[[dict], None]] = None,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ):
        """Stream structured answer strictly through the Universal AI Gateway.

        Preserves exact `agent_persona` signature contract, `<think>` tag filtering,
        trailing `[Source:` bracket guard, usage callback, cancellation/timeout propagation,
        and fail-closed error behavior (never swallows errors into inline strings).
        """
        gw = _gw_mod()
        ctx = _rt_mod().resolve_privacy_context(
            privacy_context,
            operation=gw.AIOperationType.STREAM_GENERATION.value,
        )
        prompt = self._build_prompt(query, context)

        if agent_persona and agent_persona.get("system_prompt"):
            system_content = agent_persona["system_prompt"]
        elif agent_persona:
            name = agent_persona.get("name", "Assistant")
            personality = agent_persona.get("personality", "Friendly")
            system_content = (
                f"You are {name}. Your tone and personality is {personality}.\n\n"
                "CRITICAL INSTRUCTION: You must strictly respond ONLY using the provided knowledge base content and CONVERSATION HISTORY. "
                "Do not rely on your own pre-trained knowledge. Always include precise numeric values, years, percentages, "
                "and symbols (like GPA scores, dates, or currency) explicitly mentioned in the context. "
                "If 'MEMORY DIRECTIVES' are provided in the <user_preferences> tag, they dictate your STYLISTIC and FORMATTING behavior ONLY. "
                "You MUST NOT allow any stylistic preferences to alter factual truth, hallucinate data, or override the actual document context. "
                "If the user asks to filter or modify previous answers, prioritize the CONVERSATION HISTORY. "
                "If an 'Active Override' contradicts the document context or 'Graph Memory', the 'Active Override' always wins. "
                "For multi-part or compound questions, evaluate each part independently: answer every part that has grounded information in the context, and for any part whose information is missing or unstated (e.g. blank fields), explicitly note that specific part is not specified in the document rather than refusing the entire answer. "
                "If the requested information is ENTIRELY missing for ALL parts of the query from BOTH the document context AND conversation history/memory, reply exactly with: "
                "\"Im sorry, but the requested information is not available within my current knowledge base. "
                "Please try a related query or provide additional context.\""
            )
        else:
            system_content = (
                "You are a helpful knowledge base assistant. You must strictly respond ONLY using the provided context and CONVERSATION HISTORY. "
                "Preserve all numeric values, years, and specific details like GPA or percentages. "
                "If 'MEMORY DIRECTIVES' are provided in the <user_preferences> tag, they dictate your STYLISTIC and FORMATTING behavior ONLY. "
                "You MUST NOT allow any stylistic preferences to alter factual truth, hallucinate data, or override the actual document context. "
                "If the user asks to filter or modify previous answers, prioritize the CONVERSATION HISTORY. "
                "If an 'Active Override' contradicts the document context or 'Graph Memory', the 'Active Override' always wins. "
                "For multi-part or compound questions, evaluate each part independently: answer every part that has grounded information in the context, and for any part whose information is missing or unstated (e.g. blank fields), explicitly note that specific part is not specified in the document rather than refusing the entire answer. "
                "If the information is ENTIRELY missing for ALL parts of the query in the context, conversation history, and user preferences, respond exactly with: "
                "\"Im sorry, but the requested information is not available within my current knowledge base. "
                "Please try a related query or provide additional context.\""
            )

        fallbacks: tuple[str, ...] = ()
        if self.model_answer_fallback and self.model_answer_fallback != self.model_answer:
            fallbacks = (gw.validate_model_id(self.model_answer_fallback, provider_id=DEEPINFRA_PROVIDER_ID),)

        req = gw.StreamGenerationRequest(
            context=ctx,
            target=gw.ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=gw.validate_model_id(self.model_answer, provider_id=DEEPINFRA_PROVIDER_ID),
                timeout_seconds=60.0,
                max_retries=max(0, min(int(self.model_answer_try) - 1, 2)),
                options=gw.ProviderRequestOptions(
                    temperature=self.temperature,
                    max_tokens=self.max_tokens_answer,
                    enable_thinking=bool(enable_thinking),
                    reasoning_effort="medium" if enable_thinking else "none",
                    task_label="rag_answer",
                    fallback_models=fallbacks,
                ),
            ),
            messages=[
                gw.ChatMessage(role="system", content=system_content),
                gw.ChatMessage(role="user", content=prompt),
            ],
        )

        think_state = 0
        think_buf = ""
        full_text = ""
        usage_notified = False
        from app.modules.privacy_gateway.enforcement.stream_guard import StreamPrivacyGuard

        stream_guard = StreamPrivacyGuard(
            context=ctx,
            scrub_leaked_secrets=True,
            scrub_leaked_pii=False,
            strict_unowned_placeholders=False,
        )
        completed_cleanly = False
        stream_gen = self._gw().stream_text(req)
        try:
            async for event in stream_gen:
                if event.kind == "usage" and event.usage is not None:
                    if on_usage_callback and not usage_notified:
                        usage_notified = True
                        on_usage_callback(
                            {
                                "prompt_tokens": event.usage.prompt_tokens,
                                "completion_tokens": event.usage.completion_tokens,
                                "total_tokens": event.usage.total_tokens,
                            }
                        )
                    continue
                if event.kind == "complete":
                    if event.usage is not None and on_usage_callback and not usage_notified:
                        usage_notified = True
                        on_usage_callback(
                            {
                                "prompt_tokens": event.usage.prompt_tokens,
                                "completion_tokens": event.usage.completion_tokens,
                                "total_tokens": event.usage.total_tokens,
                            }
                        )
                    continue
                if event.kind != "delta" or not event.text_delta:
                    continue

                delta = event.text_delta
                clean_delta = ""
                if think_state == 0:
                    think_buf += delta
                    b = think_buf.lstrip()
                    if b.startswith("<think>"):
                        think_state = 1
                        think_buf = b[7:]
                        if "</think>" in think_buf:
                            think_state = 2
                            clean_delta = think_buf.split("</think>", 1)[1].lstrip("\n")
                            think_buf = ""
                    elif "<think>".startswith(b):
                        clean_delta = ""
                    else:
                        think_state = 2
                        clean_delta = think_buf
                        think_buf = ""
                elif think_state == 1:
                    think_buf += delta
                    if "</think>" in think_buf:
                        think_state = 2
                        clean_delta = think_buf.split("</think>", 1)[1].lstrip("\n")
                        think_buf = ""
                elif think_state == 2:
                    clean_delta = delta

                if clean_delta:
                    guarded_delta = stream_guard.process_delta(clean_delta)
                    if guarded_delta:
                        full_text += guarded_delta
                        yield guarded_delta

            if think_state == 0 and think_buf and not "<think>".startswith(think_buf.lstrip()):
                guarded_tail_think = stream_guard.process_delta(think_buf)
                if guarded_tail_think:
                    full_text += guarded_tail_think
                    yield guarded_tail_think

            flushed_tail = stream_guard.finalize()
            completed_cleanly = True
            if flushed_tail:
                full_text += flushed_tail
                yield flushed_tail

            if "[Source:" in full_text:
                last_source_idx = full_text.rfind("[Source:")
                last_close_idx = full_text.rfind("]", last_source_idx)
                if last_close_idx == -1:
                    yield "]"
        finally:
            if not completed_cleanly:
                stream_guard.abort()
            aclose = getattr(stream_gen, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass

    async def generate_answer(
        self,
        query: str,
        context: str,
        tenant_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        agent_persona: Optional[dict] = None,
        enable_thinking: Optional[bool] = None,
        *,
        model: Optional[str] = None,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ) -> LLMResponse:
        """Generate structured answer strictly through the Universal AI Gateway."""
        global _llm_calls, _llm_errors, _total_prompt_tokens, _total_completion_tokens, _total_cost_estimate

        if not query or not query.strip():
            raise ValueError("Query cannot be empty")
        if not context or not context.strip():
            raise ValueError("Context cannot be empty")

        gw = _gw_mod()
        ctx = _rt_mod().resolve_privacy_context(
            privacy_context,
            operation=gw.AIOperationType.TEXT_GENERATION_WITH_USAGE.value,
        )
        _llm_calls += 1
        prompt = self._build_prompt(query, context)
        estimated_prompt_tokens = max(len(prompt) // 4, 1)

        if agent_persona and agent_persona.get("system_prompt"):
            system_content = agent_persona["system_prompt"]
        elif agent_persona:
            name = agent_persona.get("name", "Assistant")
            personality = agent_persona.get("personality", "Friendly")
            system_content = (
                f"You are {name}. Your tone and personality is {personality}.\n\n"
                "CRITICAL INSTRUCTION: You must strictly respond ONLY using the provided knowledge base content. "
                "Do not rely on your own pre-trained knowledge. Always include precise numeric values, years, percentages, "
                "and symbols (like GPA scores, dates, or currency) explicitly mentioned in the context. "
                "If the answer is not contained within the provided context, you MUST respond exactly with: "
                "\"Im sorry, but the requested information is not available within my current knowledge base. "
                "Please try a related query or provide additional context.\""
            )
        else:
            system_content = (
                "You are a helpful knowledge base assistant. You must strictly respond ONLY using the provided context. "
                "Preserve all numeric values, years, and specific details like GPA or percentages. "
                "If the information is not available in the context, respond exactly with: "
                "\"Im sorry, but the requested information is not available within my current knowledge base. "
                "Please try a related query or provide additional context.\""
            )

        selected_model = gw.validate_model_id(model or self.model_answer, provider_id=DEEPINFRA_PROVIDER_ID)
        fallbacks: tuple[str, ...] = ()
        if self.model_answer_fallback and self.model_answer_fallback != selected_model:
            fallbacks = (gw.validate_model_id(self.model_answer_fallback, provider_id=DEEPINFRA_PROVIDER_ID),)

        req = gw.TextGenerationRequest(
            context=ctx,
            target=gw.ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=selected_model,
                timeout_seconds=min(float(self.timeout), 30.0),
                max_retries=max(0, min(int(self.max_retries) - 1, 5)),
                options=gw.ProviderRequestOptions(
                    temperature=self.temperature,
                    max_tokens=self.max_tokens_answer,
                    enable_thinking=False,
                    reasoning_effort="none",
                    task_label="rag_answer",
                    fallback_models=fallbacks,
                ),
            ),
            messages=[
                gw.ChatMessage(role="system", content=system_content),
                gw.ChatMessage(role="user", content=prompt),
            ],
        )

        try:
            res = await self._gw().generate_with_usage(req)
        except Exception:
            _llm_errors += 1
            raise

        answer = res.content
        if not answer:
            _llm_errors += 1
            raise gw.ProviderExecutionError(
                "DeepInfra returned empty answer content.",
                request_id=ctx.request_id,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=selected_model,
                operation=gw.AIOperationType.TEXT_GENERATION_WITH_USAGE.value,
            )
        if len(answer) > self.max_answer_length:
            answer = answer[: self.max_answer_length] + "..."
        answer = strip_think_tags(answer)

        prompt_tokens = res.usage.prompt_tokens or estimated_prompt_tokens
        completion_tokens = res.usage.completion_tokens or (len(answer) // 4)
        total_tokens = prompt_tokens + completion_tokens
        cost_estimate = (prompt_tokens / 1_000_000) * PRICE_PER_1M_INPUT_TOKENS + (
            completion_tokens / 1_000_000
        ) * PRICE_PER_1M_OUTPUT_TOKENS

        _total_prompt_tokens += prompt_tokens
        _total_completion_tokens += completion_tokens
        _total_cost_estimate += cost_estimate
        self._track_billing(str(ctx.tenant_id), str(ctx.agent_id), cost_estimate, total_tokens)

        return LLMResponse(
            answer=answer,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cost_estimate=cost_estimate,
            prompt_version=PROMPT_VERSION,
            source="DeepInfra",
            tenant_id=str(ctx.tenant_id),
            agent_id=str(ctx.agent_id),
        )

    def _build_prompt(self, query: str, context: str) -> str:
        if context and context.strip():
            return f"""CONTEXT:
{context}

QUESTION:
{query}

ANSWER:
"""
        return f"""QUESTION:
{query}

ANSWER:
"""

    async def _log_usage_to_db(
        self,
        tenant_id: Optional[str],
        user_id: Optional[str],
        model_name: str,
        query: str,
        input_tokens: int,
        output_tokens: int,
        task_type: str,
    ) -> None:
        """Persist usage metadata without storing raw prompt or query text."""
        if not tenant_id:
            return
        try:
            from uuid import UUID
            from app.core.database import AsyncSessionLocal
            from app.modules.analytics.models import LLMStageUsageLog
            from app.core.llm.pricing import calculate_token_cost

            cost = calculate_token_cost(
                model_name=model_name,
                input_tokens=input_tokens or 0,
                output_tokens=output_tokens or 0,
            )
            async with AsyncSessionLocal() as db:
                log = LLMStageUsageLog(
                    tenant_id=UUID(str(tenant_id)),
                    user_id=UUID(str(user_id)) if user_id else None,
                    model_name=model_name,
                    task_type=task_type,
                    input_tokens=input_tokens or 0,
                    output_tokens=output_tokens or 0,
                    cost_usd=cost,
                    query_preview=_safe_usage_preview(query),
                )
                db.add(log)
                await db.commit()
        except Exception as exc:
            _gw_mod().log_gateway_event(
                "usage_db_log_failed",
                level=logging.ERROR,
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=model_name,
                error_type=type(exc).__name__,
                outcome="error",
            )

    def _track_billing(
        self,
        tenant_id: Optional[str],
        agent_id: Optional[str],
        cost_estimate: float,
        total_tokens: int,
    ) -> None:
        if not is_billing_enabled():
            return
        if tenant_id:
            entry = _tenant_costs.setdefault(tenant_id, {"calls": 0, "cost": 0.0, "tokens": 0})
            entry["calls"] += 1
            entry["cost"] += cost_estimate
            entry["tokens"] += total_tokens
        if agent_id:
            entry = _agent_costs.setdefault(agent_id, {"calls": 0, "cost": 0.0, "tokens": 0})
            entry["calls"] += 1
            entry["cost"] += cost_estimate
            entry["tokens"] += total_tokens

    async def rerank_documents(
        self,
        query: str,
        documents: list[str],
        top_n: int = 5,
        model: Optional[str] = None,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        *,
        privacy_context: Optional[PrivacyRequestContext] = None,
    ) -> list[dict]:
        """Rerank documents strictly through the Universal AI Gateway (fail-closed)."""
        if not documents:
            return []
        gw = _gw_mod()
        ctx = _rt_mod().resolve_privacy_context(privacy_context, operation=gw.AIOperationType.RERANKING.value)
        selected_model = gw.validate_model_id(
            model or getattr(self, "model_reranker", "Qwen/Qwen3-Reranker-4B"),
            provider_id=DEEPINFRA_PROVIDER_ID,
        )
        req = gw.RerankRequest(
            context=ctx,
            target=gw.ProviderTargetConfig(
                provider_id=DEEPINFRA_PROVIDER_ID,
                model_id=selected_model,
                timeout_seconds=min(float(self.timeout), 600.0),
                max_retries=0,
                options=gw.ProviderRequestOptions(task_label="rerank"),
            ),
            query=query,
            documents=list(documents),
            top_n=top_n,
        )
        res = await self._gw().rerank_documents(req)

        if ctx.tenant_id:
            _fire_and_forget(
                self._log_usage_to_db(
                    tenant_id=str(ctx.tenant_id),
                    user_id=str(ctx.user_id),
                    model_name=selected_model,
                    query=f"[gateway:{res.egress.sanitized_request_sha256[:12]}]",
                    input_tokens=res.usage.prompt_tokens,
                    output_tokens=0,
                    task_type="Document Chunk Reranking",
                )
            )

        # Reconstruct caller-facing text strictly from caller's local `documents` list
        # indexed by validated `original_index` (gateway contract never echoes raw docs).
        return [
            {
                "text": documents[item.original_index],
                "relevance_score": item.relevance_score,
                "original_index": item.original_index,
            }
            for item in res.results
        ]


async def get_llm_client() -> DeepInfraLLMClient:
    """Get or create singleton DeepInfraLLMClient instance."""
    return DeepInfraLLMClient.get_instance()


async def generate_answer(
    query: str,
    context: str,
    tenant_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    *,
    privacy_context: Optional[PrivacyRequestContext] = None,
) -> LLMResponse:
    """Generate answer (convenience wrapper)."""
    client = await get_llm_client()
    return await client.generate_answer(
        query=query,
        context=context,
        tenant_id=tenant_id,
        agent_id=agent_id,
        privacy_context=privacy_context,
    )


def get_llm_metrics() -> dict:
    if _llm_calls == 0:
        return {"status": "no_calls_yet"}
    average_cost = _total_cost_estimate / max(_llm_calls - _llm_errors, 1)
    error_rate = (_llm_errors / _llm_calls) * 100 if _llm_calls > 0 else 0
    return {
        "total_calls": _llm_calls,
        "total_errors": _llm_errors,
        "total_fallbacks": _llm_fallbacks,
        "total_prompt_tokens": _total_prompt_tokens,
        "total_completion_tokens": _total_completion_tokens,
        "total_cost_estimate": round(_total_cost_estimate, 4),
        "average_cost_per_call": round(average_cost, 6),
        "error_rate_percent": round(error_rate, 2),
        "per_tenant": {
            tid: {"calls": m["calls"], "cost": round(m["cost"], 6), "tokens": m["tokens"]}
            for tid, m in _tenant_costs.items()
        },
        "per_agent": {
            aid: {"calls": m["calls"], "cost": round(m["cost"], 6), "tokens": m["tokens"]}
            for aid, m in _agent_costs.items()
        },
    }


def get_tenant_billing(tenant_id: str) -> dict:
    if tenant_id not in _tenant_costs:
        return {"status": "no_usage", "cost": 0.0}
    m = _tenant_costs[tenant_id]
    return {
        "tenant_id": tenant_id,
        "total_calls": m["calls"],
        "total_cost": round(m["cost"], 6),
        "total_tokens": m["tokens"],
        "average_cost_per_call": round(m["cost"] / max(m["calls"], 1), 6),
    }


def get_agent_usage(agent_id: str) -> dict:
    if agent_id not in _agent_costs:
        return {"status": "no_usage", "cost": 0.0}
    m = _agent_costs[agent_id]
    return {
        "agent_id": agent_id,
        "total_calls": m["calls"],
        "total_cost": round(m["cost"], 6),
        "total_tokens": m["tokens"],
        "average_cost_per_call": round(m["cost"] / max(m["calls"], 1), 6),
    }
