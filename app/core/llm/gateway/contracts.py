"""Provider-neutral typed request, options, response, streaming, and egress contracts (Stage 3.1).

SECURITY RULES:
- `repr()` and `str()` on all content-bearing models suppress prompts, messages, raw image
  bytes, embeddings, documents, OCR text, and secrets.
- `ProviderAdapter` implementations accept ONLY immutable `Sanitized*Payload` models constructed
  by `PrivacyGatewayEgressEnforcer` — never raw request objects.
- `extra="forbid"` rejects arbitrary unvalidated dictionaries/objects on request/option schemas.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
import math
from types import MappingProxyType
from typing import Any, FrozenSet, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from app.modules.privacy_gateway.schemas import PrivacyRequestContext, TrustedOutputReceipt

from .context import validate_model_id, validate_provider_id
from .exceptions import ProviderConfigurationError
from .immutability import freeze_json_value, thaw_json_value

ALLOWED_TASK_LABELS: FrozenSet[str] = frozenset(
    {
        "chat",
        "conversation",
        "query_rewrite",
        "summarize",
        "extract",
        "rag_answer",
        "graph_rag",
        "sql_generation",
        "nl_to_sql",
        "rerank",
        "embedding",
        "vision_ocr",
        "classification",
        "routing",
        "synthesis",
        "draft",
        "title_generation",
        "follow_up",
        "evaluation",
        "memory_extract",
        "general",
        "unit_test",
    }
)

MAX_STOP_SEQUENCES = 64
MAX_STOP_SEQUENCE_LENGTH = 512


class AIOperationType(str, Enum):
    """Canonical external AI operations governed by the Universal AI Gateway."""

    TEXT_GENERATION = "text_generation"
    TEXT_GENERATION_WITH_USAGE = "text_generation_with_usage"
    STREAM_GENERATION = "stream_generation"
    EMBEDDING = "embedding"
    RERANKING = "reranking"
    VISION_OCR = "vision_ocr"


class ProvenanceStatus(str, Enum):
    """Lifecycle status of output provenance verification."""

    UNAVAILABLE_PRE_ADAPTER = "unavailable_pre_adapter"
    ISSUED_BY_VERIFIED_ADAPTER = "issued_by_verified_adapter"
    NOT_APPLICABLE_NON_GENERATIVE = "not_applicable_non_generative"
    REJECTED = "rejected"


class ProviderRequestOptions(BaseModel):
    """Explicit, validated, deeply immutable provider/model inference options."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    temperature: Optional[float] = Field(None, ge=0.0, le=2.0)
    max_tokens: Optional[int] = Field(None, ge=1, le=262_144)
    top_p: Optional[float] = Field(None, ge=0.0, le=1.0)
    presence_penalty: Optional[float] = Field(None, ge=-2.0, le=2.0)
    frequency_penalty: Optional[float] = Field(None, ge=-2.0, le=2.0)
    seed: Optional[int] = None
    stop: Optional[Tuple[str, ...]] = Field(default=None, repr=False)
    enable_thinking: Optional[bool] = False
    reasoning_effort: Optional[Literal["none", "low", "medium", "high"]] = "none"
    response_format_type: Optional[Literal["text", "json_object", "json_schema"]] = None
    json_schema: Optional[MappingProxyType] = Field(default=None, repr=False)
    strip_think_tags: bool = True
    task_label: Optional[str] = Field(default=None, repr=False)
    fallback_models: Tuple[str, ...] = ()

    @field_validator("temperature", "top_p", "presence_penalty", "frequency_penalty")
    @classmethod
    def _reject_non_finite_float(cls, value: Optional[float]) -> Optional[float]:
        if value is not None and not math.isfinite(value):
            raise ValueError("Option float values must be finite.")
        return value

    @field_validator("stop", mode="before")
    @classmethod
    def _validate_and_freeze_stop(cls, value: Any) -> Optional[Tuple[str, ...]]:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)):
            raise ValueError("stop must be a list or tuple of strings.")
        if len(value) > MAX_STOP_SEQUENCES:
            raise ValueError(f"stop cannot contain more than {MAX_STOP_SEQUENCES} sequences.")
        items: list[str] = []
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError("Every stop sequence must be a string.")
            if len(entry) > MAX_STOP_SEQUENCE_LENGTH:
                raise ValueError(f"Each stop sequence must be at most {MAX_STOP_SEQUENCE_LENGTH} characters.")
            items.append(entry)
        return tuple(items)

    @field_validator("task_label")
    @classmethod
    def _validate_task_label(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str) or value not in ALLOWED_TASK_LABELS:
            raise ProviderConfigurationError(
                "task_label is not in the explicit allowlist of non-sensitive metadata tokens."
            )
        return value

    @field_validator("fallback_models")
    @classmethod
    def _validate_fallbacks(cls, values: Tuple[str, ...]) -> Tuple[str, ...]:
        return tuple(validate_model_id(v) for v in values)

    @field_validator("json_schema", mode="before")
    @classmethod
    def _freeze_json_schema(cls, value: Any) -> Optional[MappingProxyType]:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise ValueError("json_schema must be a JSON object mapping.")
        return freeze_json_value(value)

    @field_serializer("json_schema")
    def _serialize_json_schema(self, value: Optional[MappingProxyType]) -> Optional[dict[str, Any]]:
        if value is None:
            return None
        return thaw_json_value(value)

    def __repr__(self) -> str:
        return (
            f"ProviderRequestOptions(temperature={self.temperature!r}, max_tokens={self.max_tokens!r}, "
            f"enable_thinking={self.enable_thinking!r}, response_format_type={self.response_format_type!r}, "
            f"has_json_schema={self.json_schema is not None}, stop_count={len(self.stop) if self.stop else 0}, "
            f"task_label={self.task_label!r}, fallback_count={len(self.fallback_models)})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class ProviderTargetConfig(BaseModel):
    """Validated target provider, model, timeout, and retry configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    provider_id: str
    model_id: str
    timeout_seconds: float = Field(60.0, gt=0.0, le=600.0)
    max_retries: int = Field(2, ge=0, le=5)
    options: ProviderRequestOptions = Field(default_factory=ProviderRequestOptions)

    @field_validator("timeout_seconds")
    @classmethod
    def _check_timeout_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("timeout_seconds must be finite.")
        return value

    @field_validator("provider_id")
    @classmethod
    def _check_provider_id(cls, value: str) -> str:
        return validate_provider_id(value)

    @field_validator("model_id")
    @classmethod
    def _check_model_id(cls, value: str) -> str:
        return validate_model_id(value)


class ChatMessage(BaseModel):
    """Provider-neutral chat message suppressing raw content, name, and tool_call_id from repr()/str()."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str = Field(..., repr=False)
    name: Optional[str] = Field(default=None, repr=False)
    tool_call_id: Optional[str] = Field(default=None, repr=False)

    def __repr__(self) -> str:
        return f"ChatMessage(role={self.role!r}, content_length={len(self.content)})"

    def __str__(self) -> str:
        return self.__repr__()


class UsageMetadata(BaseModel):
    """Token/cost usage metadata reported by a provider invocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt_tokens: int = Field(0, ge=0)
    completion_tokens: int = Field(0, ge=0)
    total_tokens: int = Field(0, ge=0)
    cost_estimate_usd: Optional[float] = Field(None, ge=0.0)

    @model_validator(mode="after")
    def _check_total(self) -> "UsageMetadata":
        if self.total_tokens == 0 and (self.prompt_tokens or self.completion_tokens):
            object.__setattr__(self, "total_tokens", self.prompt_tokens + self.completion_tokens)
        return self


class ProviderResponseMetadata(BaseModel):
    """Allowlisted non-sensitive metadata returned by a provider adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: str
    model_id: str
    operation: AIOperationType
    provider_response_id: Optional[str] = None
    finish_reason: Optional[str] = None
    latency_ms: float = Field(0.0, ge=0.0)
    fallback_used: bool = False
    requested_model_id: Optional[str] = None
    attempts: int = Field(1, ge=1)
    retry_count: int = Field(0, ge=0)
    fallback_chain: Tuple[str, ...] = ()
    completed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("provider_id")
    @classmethod
    def _check_provider_id(cls, value: str) -> str:
        return validate_provider_id(value)

    @field_validator("model_id")
    @classmethod
    def _check_model_id(cls, value: str) -> str:
        return validate_model_id(value)

    @field_validator("requested_model_id")
    @classmethod
    def _check_requested_model_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return validate_model_id(value)

    @field_validator("fallback_chain")
    @classmethod
    def _check_fallback_chain(cls, values: Tuple[str, ...]) -> Tuple[str, ...]:
        return tuple(validate_model_id(v) for v in values)


class EgressSanitizationSummary(BaseModel):
    """Safe, PII-free summary of Privacy Gateway egress enforcement."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    operation: AIOperationType
    sanitized_request_sha256: str
    detection_count: int = Field(0, ge=0)
    masked_count: int = Field(0, ge=0)
    redacted_count: int = Field(0, ge=0)
    has_secrets: bool = False
    has_sensitive_data: bool = False
    persistent_mapping_used: bool = False
    persistent_session_ids: Tuple[str, ...] = ()
    egress_latency_ms: float = Field(0.0, ge=0.0)


class OutputProvenanceRecord(BaseModel):
    """Provenance record attached to gateway responses (NOT production-ready pre-Stage 3.2)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ProvenanceStatus
    production_ready: bool = False
    sanitized_request_sha256: str
    response_content_sha256: Optional[str] = None
    provider_id: str
    model_id: str
    provider_response_id: Optional[str] = None
    receipt: Optional[TrustedOutputReceipt] = Field(default=None, repr=False)
    verified_at: Optional[datetime] = None

    def __repr__(self) -> str:
        return (
            f"OutputProvenanceRecord(status={self.status.value!r}, "
            f"production_ready={self.production_ready}, provider_id={self.provider_id!r}, "
            f"model_id={self.model_id!r}, has_receipt={self.receipt is not None})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# =========================================================================
# APPLICATION-FACING REQUEST CONTRACTS (UNSANITIZED INPUT BOUNDARY)
# =========================================================================

class _BaseGatewayRequest(BaseModel):
    """Common mandatory fields across every outbound AI request."""

    model_config = ConfigDict(extra="forbid")

    context: PrivacyRequestContext
    target: ProviderTargetConfig
    require_persistent_mapping: bool = False


class TextGenerationRequest(_BaseGatewayRequest):
    """Standardized request for text generation and generation-with-usage."""

    messages: List[ChatMessage] = Field(..., min_length=1, repr=False)

    def __repr__(self) -> str:
        return (
            f"TextGenerationRequest(provider_id={self.target.provider_id!r}, "
            f"model_id={self.target.model_id!r}, message_count={len(self.messages)}, "
            f"require_persistent_mapping={self.require_persistent_mapping})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class StreamGenerationRequest(_BaseGatewayRequest):
    """Standardized request for streaming text generation."""

    messages: List[ChatMessage] = Field(..., min_length=1, repr=False)

    def __repr__(self) -> str:
        return (
            f"StreamGenerationRequest(provider_id={self.target.provider_id!r}, "
            f"model_id={self.target.model_id!r}, message_count={len(self.messages)}, "
            f"require_persistent_mapping={self.require_persistent_mapping})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class EmbeddingRequest(_BaseGatewayRequest):
    """Standardized request for single or batch text embeddings."""

    texts: List[str] = Field(..., min_length=1, repr=False)
    is_query: bool = False
    expected_dimension: Optional[int] = Field(None, ge=1, le=65_536)
    max_text_length: Optional[int] = Field(None, ge=1, le=100_000)

    def __repr__(self) -> str:
        return (
            f"EmbeddingRequest(provider_id={self.target.provider_id!r}, "
            f"model_id={self.target.model_id!r}, text_count={len(self.texts)}, "
            f"is_query={self.is_query})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class RerankRequest(_BaseGatewayRequest):
    """Standardized request for cross-encoder document reranking."""

    query: str = Field(..., min_length=1, repr=False)
    documents: List[str] = Field(..., min_length=1, repr=False)
    top_n: int = Field(5, ge=1, le=1000)

    def __repr__(self) -> str:
        return (
            f"RerankRequest(provider_id={self.target.provider_id!r}, "
            f"model_id={self.target.model_id!r}, document_count={len(self.documents)}, "
            f"top_n={self.top_n})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class EgressAttestation(BaseModel):
    """Gateway-issued HMAC attestation proving a payload exited `PrivacyGatewayEgressEnforcer`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[2] = 2
    gateway_instance_id: str = Field(..., min_length=1, max_length=128)
    attestation_id: str = Field(..., min_length=1, max_length=128)
    request_id: str = Field(..., min_length=1, max_length=128)
    operation: AIOperationType
    provider_id: str
    model_id: str
    effective_request_sha256: str = Field(..., min_length=64, max_length=64)
    issued_at: datetime
    expires_at: datetime
    signature: str = Field(..., min_length=64, max_length=64, repr=False)

    def __repr__(self) -> str:
        return (
            f"EgressAttestation(v={self.version}, attestation_id={self.attestation_id!r}, "
            f"request_id={self.request_id!r}, operation={self.operation.value!r}, "
            f"sha256={self.effective_request_sha256[:12]})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class VisionOCRRequest(_BaseGatewayRequest):
    """Standardized request for vision/OCR model inference on document images.

    Fail-closed rule: `allow_external_image_transmission=True` is ONLY a caller request flag
    and MUST NOT independently authorize raw image egress. External image transmission ALWAYS
    requires an explicit, unexpired, HMAC-verified `ImageTransmissionAuthorization` from the
    Privacy Gateway policy/approval layer.
    """

    image_bytes: bytes = Field(..., min_length=1, repr=False)
    mime_type: Literal["image/png", "image/jpeg", "image/webp", "image/tiff"] = "image/jpeg"
    instruction: str = Field(
        default="Extract all text from this image exactly as it appears. Do not add commentary.",
        repr=False,
    )
    allow_external_image_transmission: bool = False

    @field_validator("image_bytes", mode="before")
    @classmethod
    def _coerce_immutable_bytes(cls, value: Any) -> bytes:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value)
        raise ValueError("image_bytes must be raw bytes.")

    def __repr__(self) -> str:
        return (
            f"VisionOCRRequest(provider_id={self.target.provider_id!r}, "
            f"model_id={self.target.model_id!r}, mime_type={self.mime_type!r}, "
            f"image_size_bytes={len(self.image_bytes)}, "
            f"allow_external_image_transmission={self.allow_external_image_transmission})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# =========================================================================
# SANITIZED EGRESS PAYLOADS (ONLY TYPE ACCEPTED BY PROVIDER ADAPTERS)
# =========================================================================

class _BaseSanitizedPayload(BaseModel):
    """Immutable sanitized egress envelope emitted strictly by PrivacyGatewayEgressEnforcer."""

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    request_id: str
    tenant_id: str
    user_id: str
    session_id: str
    agent_id: str
    source_module: str
    purpose: str
    operation: AIOperationType
    target: ProviderTargetConfig
    sanitized_request_sha256: str
    egress_summary: EgressSanitizationSummary
    egress_attestation: EgressAttestation = Field(..., repr=False)


class SanitizedTextGenerationPayload(_BaseSanitizedPayload):
    """Sanitized chat messages safe for provider-adapter transmission."""

    messages: Tuple[ChatMessage, ...] = Field(..., repr=False)

    def __repr__(self) -> str:
        return (
            f"SanitizedTextGenerationPayload(request_id={self.request_id!r}, "
            f"provider_id={self.target.provider_id!r}, message_count={len(self.messages)}, "
            f"sha256={self.sanitized_request_sha256[:12]})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class SanitizedStreamGenerationPayload(_BaseSanitizedPayload):
    """Sanitized streaming chat messages safe for provider-adapter transmission."""

    messages: Tuple[ChatMessage, ...] = Field(..., repr=False)

    def __repr__(self) -> str:
        return (
            f"SanitizedStreamGenerationPayload(request_id={self.request_id!r}, "
            f"provider_id={self.target.provider_id!r}, message_count={len(self.messages)}, "
            f"sha256={self.sanitized_request_sha256[:12]})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class SanitizedEmbeddingPayload(_BaseSanitizedPayload):
    """Sanitized embedding texts safe for provider-adapter transmission."""

    texts: Tuple[str, ...] = Field(..., repr=False)
    is_query: bool = False
    expected_dimension: Optional[int] = None
    max_text_length: Optional[int] = None

    def __repr__(self) -> str:
        return (
            f"SanitizedEmbeddingPayload(request_id={self.request_id!r}, "
            f"provider_id={self.target.provider_id!r}, text_count={len(self.texts)}, "
            f"sha256={self.sanitized_request_sha256[:12]})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class SanitizedRerankPayload(_BaseSanitizedPayload):
    """Sanitized query and candidate documents safe for reranker-adapter transmission."""

    query: str = Field(..., repr=False)
    documents: Tuple[str, ...] = Field(..., repr=False)
    top_n: int

    def __repr__(self) -> str:
        return (
            f"SanitizedRerankPayload(request_id={self.request_id!r}, "
            f"provider_id={self.target.provider_id!r}, document_count={len(self.documents)}, "
            f"top_n={self.top_n}, sha256={self.sanitized_request_sha256[:12]})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class SanitizedVisionOCRPayload(_BaseSanitizedPayload):
    """Sanitized OCR instruction and policy-authorized image bytes for vision adapters."""

    image_bytes: bytes = Field(..., repr=False)
    mime_type: Literal["image/png", "image/jpeg", "image/webp", "image/tiff"]
    instruction: str = Field(..., repr=False)
    image_sha256: str = Field(..., min_length=64, max_length=64)
    image_authorization_id: str = Field(..., min_length=1, max_length=128)

    @field_validator("image_bytes", mode="before")
    @classmethod
    def _coerce_immutable_bytes(cls, value: Any) -> bytes:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value)
        raise ValueError("image_bytes must be raw bytes.")

    def __repr__(self) -> str:
        return (
            f"SanitizedVisionOCRPayload(request_id={self.request_id!r}, "
            f"provider_id={self.target.provider_id!r}, mime_type={self.mime_type!r}, "
            f"image_size_bytes={len(self.image_bytes)}, "
            f"image_authorization_id={self.image_authorization_id!r}, "
            f"sha256={self.sanitized_request_sha256[:12]})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# =========================================================================
# ADAPTER & GATEWAY RESPONSE CONTRACTS
# =========================================================================

class AdapterTextResult(BaseModel):
    """Raw provider-adapter output for text generation (pre-gateway provenance wrapping)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    content: str = Field(..., repr=False)
    metadata: ProviderResponseMetadata
    usage: Optional[UsageMetadata] = None
    receipt: Optional[TrustedOutputReceipt] = Field(default=None, repr=False)

    def __repr__(self) -> str:
        return (
            f"AdapterTextResult(provider_id={self.metadata.provider_id!r}, "
            f"model_id={self.metadata.model_id!r}, content_length={len(self.content)})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class AdapterStreamChunk(BaseModel):
    """Single streaming chunk emitted by a provider adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["delta", "usage", "complete"] = "delta"
    text_delta: str = Field(default="", repr=False)
    usage: Optional[UsageMetadata] = None
    metadata: Optional[ProviderResponseMetadata] = None
    finish_reason: Optional[str] = None
    receipt: Optional[TrustedOutputReceipt] = Field(default=None, repr=False)

    def __repr__(self) -> str:
        return (
            f"AdapterStreamChunk(kind={self.kind!r}, delta_length={len(self.text_delta)}, "
            f"finish_reason={self.finish_reason!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class AdapterEmbeddingResult(BaseModel):
    """Raw provider-adapter output for embeddings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    vectors: Tuple[Tuple[float, ...], ...] = Field(..., repr=False)
    dimension: int = Field(..., ge=1)
    metadata: ProviderResponseMetadata
    usage: UsageMetadata = Field(default_factory=UsageMetadata)

    def __repr__(self) -> str:
        return (
            f"AdapterEmbeddingResult(provider_id={self.metadata.provider_id!r}, "
            f"vector_count={len(self.vectors)}, dimension={self.dimension})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class RankedDocument(BaseModel):
    """Single reranked candidate referencing the caller's original document index."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    original_index: int = Field(..., ge=0)
    relevance_score: float


class AdapterRerankResult(BaseModel):
    """Raw provider-adapter output for document reranking."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    results: Tuple[RankedDocument, ...]
    metadata: ProviderResponseMetadata
    usage: UsageMetadata = Field(default_factory=UsageMetadata)


class AdapterVisionOCRResult(BaseModel):
    """Raw provider-adapter output for vision/OCR extraction."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    extracted_text: str = Field(..., repr=False)
    metadata: ProviderResponseMetadata
    usage: UsageMetadata = Field(default_factory=UsageMetadata)
    receipt: Optional[TrustedOutputReceipt] = Field(default=None, repr=False)

    def __repr__(self) -> str:
        return (
            f"AdapterVisionOCRResult(provider_id={self.metadata.provider_id!r}, "
            f"model_id={self.metadata.model_id!r}, text_length={len(self.extracted_text)})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class TextGenerationResponse(BaseModel):
    """Gateway response for standardized text generation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    content: str = Field(..., repr=False)
    metadata: ProviderResponseMetadata
    usage: Optional[UsageMetadata] = None
    receipt: Optional[TrustedOutputReceipt] = Field(default=None, repr=False)
    egress: EgressSanitizationSummary
    provenance: OutputProvenanceRecord

    def __repr__(self) -> str:
        return (
            f"TextGenerationResponse(request_id={self.request_id!r}, "
            f"provider_id={self.metadata.provider_id!r}, model_id={self.metadata.model_id!r}, "
            f"content_length={len(self.content)}, provenance={self.provenance.status.value!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class GenerationWithUsageResponse(TextGenerationResponse):
    """Gateway response guaranteeing non-null token usage metadata."""

    usage: UsageMetadata


class StreamEvent(BaseModel):
    """Gateway streaming event yielding deltas without buffering entire completions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    kind: Literal["delta", "usage", "complete"]
    text_delta: str = Field(default="", repr=False)
    usage: Optional[UsageMetadata] = None
    metadata: Optional[ProviderResponseMetadata] = None
    finish_reason: Optional[str] = None
    egress: Optional[EgressSanitizationSummary] = None
    provenance: Optional[OutputProvenanceRecord] = None

    def __repr__(self) -> str:
        return (
            f"StreamEvent(request_id={self.request_id!r}, kind={self.kind!r}, "
            f"delta_length={len(self.text_delta)}, finish_reason={self.finish_reason!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class EmbeddingResponse(BaseModel):
    """Gateway response for single or batch embedding generation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    vectors: Tuple[Tuple[float, ...], ...] = Field(..., repr=False)
    dimension: int = Field(..., ge=1)
    metadata: ProviderResponseMetadata
    usage: UsageMetadata
    egress: EgressSanitizationSummary
    provenance: OutputProvenanceRecord

    def __repr__(self) -> str:
        return (
            f"EmbeddingResponse(request_id={self.request_id!r}, "
            f"provider_id={self.metadata.provider_id!r}, vector_count={len(self.vectors)}, "
            f"dimension={self.dimension})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class RerankResponse(BaseModel):
    """Gateway response for cross-encoder document reranking (no raw chunk echoes)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    results: Tuple[RankedDocument, ...]
    metadata: ProviderResponseMetadata
    usage: UsageMetadata
    egress: EgressSanitizationSummary
    provenance: OutputProvenanceRecord


class VisionOCRResponse(BaseModel):
    """Gateway response for vision/OCR model inference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    extracted_text: str = Field(..., repr=False)
    metadata: ProviderResponseMetadata
    usage: UsageMetadata
    egress: EgressSanitizationSummary
    provenance: OutputProvenanceRecord

    def __repr__(self) -> str:
        return (
            f"VisionOCRResponse(request_id={self.request_id!r}, "
            f"provider_id={self.metadata.provider_id!r}, text_length={len(self.extracted_text)}, "
            f"provenance={self.provenance.status.value!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()
