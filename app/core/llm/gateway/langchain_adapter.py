"""LangChain BaseChatModel adapter routing through UniversalAIGatewayClient (Stage 3.3)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from .contracts import (
    AIOperationType,
    ChatMessage,
    ProviderRequestOptions,
    ProviderTargetConfig,
    TextGenerationRequest,
)
from .exceptions import EgressEnforcementError


def _to_gateway_messages(messages: List[BaseMessage]) -> List[ChatMessage]:
    out: List[ChatMessage] = []
    for msg in messages:
        if isinstance(msg, SystemMessage):
            role = "system"
        elif isinstance(msg, AIMessage):
            role = "assistant"
        elif isinstance(msg, HumanMessage):
            role = "user"
        else:
            role = "user"
        content = msg.content if isinstance(msg.content, str) else str(msg.content)
        out.append(ChatMessage(role=role, content=content))
    return out


class GatewayLangChainChatModel(BaseChatModel):
    """Privacy-Gateway-enforced replacement for `langchain_openai.ChatOpenAI`."""

    model_name: str
    provider_id: str = "deepinfra"
    temperature: float = 0.0
    max_tokens: int = 2048
    timeout_seconds: float = 60.0
    task_label: str = "sql_generation"
    gateway_client: Optional[Any] = None

    @property
    def _llm_type(self) -> str:
        return "privacy-gateway-chat"

    @property
    def _identifying_params(self) -> Dict[str, Any]:
        return {
            "model_name": self.model_name,
            "provider_id": self.provider_id,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise EgressEnforcementError(
            "Synchronous LangChain generation bypassing async Privacy Gateway is disabled; use ainvoke/agenerate.",
            privacy_code="sync_gateway_bypass_denied",
            provider_id=self.provider_id,
            model_id=self.model_name,
        )

    async def _agenerate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        from app.core.llm.deepinfra_runtime import get_deepinfra_gateway_client, resolve_privacy_context

        explicit_ctx = kwargs.pop("privacy_context", None)
        ctx = resolve_privacy_context(
            explicit_ctx,
            operation=AIOperationType.TEXT_GENERATION_WITH_USAGE.value,
        )
        client = self.gateway_client or get_deepinfra_gateway_client()
        req = TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id=self.provider_id,
                model_id=self.model_name,
                timeout_seconds=min(max(float(self.timeout_seconds), 1.0), 600.0),
                max_retries=1,
                options=ProviderRequestOptions(
                    temperature=self.temperature,
                    max_tokens=self.max_tokens,
                    stop=tuple(stop) if stop else None,
                    enable_thinking=False,
                    reasoning_effort="none",
                    task_label=self.task_label,
                    strip_think_tags=False,
                ),
            ),
            messages=_to_gateway_messages(messages),
        )
        res = await client.generate_with_usage(req)
        gen = ChatGeneration(
            message=AIMessage(
                content=res.content,
                response_metadata={
                    "provider_id": res.metadata.provider_id,
                    "model_id": res.metadata.model_id,
                    "request_id": res.request_id,
                    "provenance_status": res.provenance.status.value,
                },
            )
        )
        return ChatResult(
            generations=[gen],
            llm_output={
                "token_usage": {
                    "prompt_tokens": res.usage.prompt_tokens,
                    "completion_tokens": res.usage.completion_tokens,
                    "total_tokens": res.usage.total_tokens,
                },
                "model_name": res.metadata.model_id,
            },
        )
