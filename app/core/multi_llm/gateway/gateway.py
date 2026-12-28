import logging
from typing import Optional

from ..config.schema import LLMConfigModel, TaskConfig
from ..router.router import LLMRouter
from ..types import LLMRequest, LLMResponse, TaskType

log = logging.getLogger(__name__)

class LLMGateway:
    def __init__(self, config: LLMConfigModel, router: LLMRouter):
        self.config = config
        self.router = router

    def get_task_config(self, task_type: TaskType) -> Optional[TaskConfig]:
        """Retrieve the TaskConfig for a given task type."""
        return self.config.tasks.get(task_type.value)

    async def chat(self, task_type: TaskType, request: LLMRequest) -> LLMResponse:
        """Executes a chat request via the centralized Privacy Gateway (fails closed without context)."""
        from app.core.llm.deepinfra_runtime import get_deepinfra_gateway_client, resolve_privacy_context
        from app.core.llm.gateway import (
            AIOperationType,
            ChatMessage,
            ProviderRequestOptions,
            ProviderTargetConfig,
            TextGenerationRequest,
        )

        ctx = resolve_privacy_context(operation=AIOperationType.TEXT_GENERATION_WITH_USAGE.value)
        task_config = self.get_task_config(task_type)
        temperature = request.temperature
        if task_config and request.temperature == 0.2:
            temperature = task_config.temperature
        target_model = request.model or (task_config.model if task_config and getattr(task_config, "model", None) else "deepseek-ai/DeepSeek-V3")
        gw_req = TextGenerationRequest(
            context=ctx,
            target=ProviderTargetConfig(
                provider_id="deepinfra",
                model_id=target_model,
                options=ProviderRequestOptions(
                    temperature=temperature,
                    max_tokens=request.max_tokens,
                    enable_thinking=False,
                    reasoning_effort="none",
                    response_format_type="json_object" if (task_config and task_config.json_mode) or request.json_schema else None,
                    task_label="chat",
                ),
            ),
            messages=[ChatMessage(role=m.role, content=m.content) for m in request.messages],
        )
        res = await get_deepinfra_gateway_client().generate_with_usage(gw_req)
        return LLMResponse(
            text=res.content,
            provider=res.metadata.provider_id,
            model=res.metadata.model_id,
            latency_ms=int(res.metadata.latency_ms or 0),
            tokens_prompt=res.usage.prompt_tokens,
            tokens_completion=res.usage.completion_tokens,
            total_tokens=res.usage.total_tokens,
            finish_reason=res.metadata.finish_reason or "stop",
            cached=False,
        )
