import { API_BASE_URL, AUTH_COOKIE_KEY } from "../config/config";
import { getCookie } from "../config/cookies";

export type SimplePrivacyPreset = "strict" | "balanced" | "secrets_only";
export type AgentPrivacyPreset = "inherit" | SimplePrivacyPreset;

export interface EffectivePrivacyStatus {
  tenant_id: string;
  is_admin?: boolean;
  gateway_enabled: boolean;
  persistent_mappings_enabled: boolean;
  tenant_preset: SimplePrivacyPreset;
  pii_masking_enabled: boolean;
  tenant_pii_masking_enabled: boolean;
  agent_id: string | null;
  agent_override: AgentPrivacyPreset | null;
  effective_preset: SimplePrivacyPreset;
  mandatory_secret_redaction: boolean;
}

export interface SimplePrivacyConfig extends EffectivePrivacyStatus {
  fail_closed: boolean;
  audit_enabled: boolean;
  default_mapping_ttl_seconds: number;
  max_mapping_ttl_seconds: number;
  mandatory_floor_rules: number;
  agent_overrides: Record<string, SimplePrivacyPreset>;
}

export interface DryRunDetectionItem {
  entity_type: string;
  category: string;
  sensitivity: string;
  is_secret: boolean;
  confidence: number;
  start: number;
  end: number;
  action: "mask" | "redact" | "allow";
  replacement: string | null;
}

export interface DryRunPreviewResult {
  effective_preset: SimplePrivacyPreset;
  pii_masking_enabled: boolean;
  mandatory_secret_redaction: boolean;
  sanitized_text: string;
  blocked: boolean;
  approval_required: boolean;
  block_reason?: string;
  has_secrets: boolean;
  detection_count: number;
  masked_count: number;
  redacted_count: number;
  policy_action_counts: Record<string, number>;
  detections: DryRunDetectionItem[];
}

export interface PrivacyAuditEventItem {
  id: string;
  tenant_id: string;
  request_id: string;
  event_type: string;
  outcome: string;
  policy_id: string | null;
  policy_version: number | null;
  entity_category: string | null;
  entity_type: string | null;
  action: string | null;
  details: Record<string, unknown>;
  occurred_at: string;
}

export const PRIVACY_PRESET_META: Record<
  AgentPrivacyPreset,
  {
    label: string;
    shortLabel: string;
    description: string;
    tagColor: string;
  }
> = {
  inherit: {
    label: "Inherit Workspace Default",
    shortLabel: "Workspace Default",
    description: "Follow the organization-wide Global Settings privacy rule automatically.",
    tagColor: "default",
  },
  strict: {
    label: "Strict Protection (Recommended)",
    shortLabel: "Masking: Strict",
    description:
      "Masks General PII (names, emails, phones, addresses), Indian IDs (Aadhaar, PAN, GSTIN, Passport, IFSC, UPI) & Financial data; always redacts Secrets.",
    tagColor: "green",
  },
  balanced: {
    label: "Compliance Only (Balanced)",
    shortLabel: "Masking: Compliance",
    description:
      "Masks Indian IDs & Financial identifiers while keeping general names readable for fluency; always redacts Secrets.",
    tagColor: "cyan",
  },
  secrets_only: {
    label: "PII Masking Off (Secrets Protected)",
    shortLabel: "PII Off · Secrets Safe",
    description:
      "Sends non-secret PII to the LLM unmasked while keeping mandatory Secret redaction (API keys, JWTs, passwords) active.",
    tagColor: "orange",
  },
};

function buildUrl(path: string): string {
  const base = API_BASE_URL ? API_BASE_URL.replace(/\/+$/, "") : "/api/v1";
  return `${base}${path}`;
}

async function privacyFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getCookie(AUTH_COOKIE_KEY);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(init.headers as Record<string, string> | undefined),
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  const resp = await fetch(buildUrl(path), { ...init, headers });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail =
      typeof body?.detail === "string"
        ? body.detail
        : `Privacy Gateway request failed (${resp.status})`;
    throw new Error(detail);
  }
  return body as T;
}

export function fetchEffectivePrivacyStatus(agentId?: string | null): Promise<EffectivePrivacyStatus> {
  const qs = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : "";
  return privacyFetch<EffectivePrivacyStatus>(`/privacy-gateway/effective-status${qs}`);
}

export function fetchSimplePrivacyConfig(agentId?: string | null): Promise<SimplePrivacyConfig> {
  const qs = agentId ? `?agent_id=${encodeURIComponent(agentId)}` : "";
  return privacyFetch<SimplePrivacyConfig>(`/privacy-gateway/simple-config${qs}`);
}

export function updateSimplePrivacyConfig(payload: {
  scope: "tenant" | "agent";
  preset: AgentPrivacyPreset;
  agent_id?: string | null;
  change_reason?: string;
}): Promise<SimplePrivacyConfig> {
  return privacyFetch<SimplePrivacyConfig>("/privacy-gateway/simple-config", {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export function runPrivacyDryRunPreview(payload: {
  sample_text: string;
  agent_id?: string | null;
  source_module?: string;
}): Promise<DryRunPreviewResult> {
  return privacyFetch<DryRunPreviewResult>("/privacy-gateway/dry-run-preview", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function fetchPrivacyAuditEvents(limit = 25): Promise<PrivacyAuditEventItem[]> {
  const res = await privacyFetch<{ events?: PrivacyAuditEventItem[] }>(
    `/privacy-gateway/audit-events?limit=${limit}`
  );
  return Array.isArray(res.events) ? res.events : [];
}
