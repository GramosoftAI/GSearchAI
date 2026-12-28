"""Public exports for the Universal AI Provider Abstraction & Egress Contract (Stage 3.1).

NOTE:
- No receipt-signing capability is exported from this package. Receipt issuance remains
  an internal provider-adapter capability reserved for Stages 3.2+.
- Internal dispatch capabilities (`_GATEWAY_DISPATCH_CAPABILITY`) and image authorization
  signing helpers (`sign_image_transmission_authorization`) are intentionally NOT exported here.
"""

from .adapter import ProviderAdapter
from .client import UniversalAIGatewayClient
from .context import (
    FORBIDDEN_PROVIDER_IDS,
    REQUIRED_CONTEXT_FIELDS,
    validate_egress_context,
    validate_model_id,
    validate_provider_id,
)
from .contracts import (
    ALLOWED_TASK_LABELS,
    AIOperationType,
    AdapterEmbeddingResult,
    AdapterRerankResult,
    AdapterStreamChunk,
    AdapterTextResult,
    AdapterVisionOCRResult,
    ChatMessage,
    EgressAttestation,
    EgressSanitizationSummary,
    EmbeddingRequest,
    EmbeddingResponse,
    GenerationWithUsageResponse,
    OutputProvenanceRecord,
    ProvenanceStatus,
    ProviderRequestOptions,
    ProviderResponseMetadata,
    ProviderTargetConfig,
    RankedDocument,
    RerankRequest,
    RerankResponse,
    SanitizedEmbeddingPayload,
    SanitizedRerankPayload,
    SanitizedStreamGenerationPayload,
    SanitizedTextGenerationPayload,
    SanitizedVisionOCRPayload,
    StreamEvent,
    StreamGenerationRequest,
    TextGenerationRequest,
    TextGenerationResponse,
    UsageMetadata,
    VisionOCRRequest,
    VisionOCRResponse,
)
from .egress import PrivacyGatewayEgressEnforcer
from .exceptions import (
    AIGatewayError,
    EgressContextValidationError,
    EgressEnforcementError,
    ProviderConfigurationError,
    ProviderExecutionError,
    ProviderIdentityMismatchError,
    ProviderNotRegisteredError,
    ProviderOperationNotSupportedError,
    ProvenanceValidationError,
)
from .image_auth import (
    IMAGE_POLICY_DECISION_SOURCE,
    IMAGE_TRANSMISSION_ACTION,
    ImageTransmissionAuthorization,
    ImageTransmissionAuthorizationRequest,
    ImageTransmissionAuthorizer,
)
from .immutability import (
    compute_effective_request_digest,
    compute_payload_digest,
    freeze_json_value,
    thaw_json_value,
)
from .provenance import (
    PROVENANCE_PRODUCTION_READY,
    build_verified_adapter_provenance,
    validate_receipt_bindings,
)
from .registry import ProviderRegistry
from .document_gate import DocumentEgressGate
from .openai_compat_adapter import (
    OPENAI_COMPAT_PROVIDER_ID,
    CompatChatCompletionResponse,
    GatewayOpenAICompatClient,
    OpenAICompatibleProviderAdapter,
)
from .langchain_adapter import GatewayLangChainChatModel
from .telemetry import ALLOWED_GATEWAY_LOG_FIELDS, log_gateway_event, sanitize_log_fields

__all__ = [
    "AIGatewayError",
    "AIOperationType",
    "ALLOWED_GATEWAY_LOG_FIELDS",
    "ALLOWED_TASK_LABELS",
    "AdapterEmbeddingResult",
    "AdapterRerankResult",
    "AdapterStreamChunk",
    "AdapterTextResult",
    "AdapterVisionOCRResult",
    "ChatMessage",
    "CompatChatCompletionResponse",
    "DocumentEgressGate",
    "EgressAttestation",
    "EgressContextValidationError",
    "EgressEnforcementError",
    "EgressSanitizationSummary",
    "EmbeddingRequest",
    "EmbeddingResponse",
    "FORBIDDEN_PROVIDER_IDS",
    "GatewayLangChainChatModel",
    "GatewayOpenAICompatClient",
    "GenerationWithUsageResponse",
    "IMAGE_POLICY_DECISION_SOURCE",
    "IMAGE_TRANSMISSION_ACTION",
    "ImageTransmissionAuthorization",
    "ImageTransmissionAuthorizationRequest",
    "ImageTransmissionAuthorizer",
    "OPENAI_COMPAT_PROVIDER_ID",
    "OpenAICompatibleProviderAdapter",
    "OutputProvenanceRecord",
    "PROVENANCE_PRODUCTION_READY",
    "PrivacyGatewayEgressEnforcer",
    "ProvenanceStatus",
    "ProvenanceValidationError",
    "ProviderAdapter",
    "ProviderConfigurationError",
    "ProviderExecutionError",
    "ProviderIdentityMismatchError",
    "ProviderNotRegisteredError",
    "ProviderOperationNotSupportedError",
    "ProviderRegistry",
    "ProviderRequestOptions",
    "ProviderResponseMetadata",
    "ProviderTargetConfig",
    "REQUIRED_CONTEXT_FIELDS",
    "RankedDocument",
    "RerankRequest",
    "RerankResponse",
    "SanitizedEmbeddingPayload",
    "SanitizedRerankPayload",
    "SanitizedStreamGenerationPayload",
    "SanitizedTextGenerationPayload",
    "SanitizedVisionOCRPayload",
    "StreamEvent",
    "StreamGenerationRequest",
    "TextGenerationRequest",
    "TextGenerationResponse",
    "UniversalAIGatewayClient",
    "UsageMetadata",
    "VisionOCRRequest",
    "VisionOCRResponse",
    "build_verified_adapter_provenance",
    "compute_effective_request_digest",
    "compute_payload_digest",
    "freeze_json_value",
    "log_gateway_event",
    "sanitize_log_fields",
    "thaw_json_value",
    "validate_egress_context",
    "validate_model_id",
    "validate_provider_id",
    "validate_receipt_bindings",
]
