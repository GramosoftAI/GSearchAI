"use client";

import React, { useEffect, useState } from "react";
import { Tooltip } from "antd";
import { ShieldCheck, ShieldAlert } from "lucide-react";
import { useRouter } from "next/navigation";
import {
  fetchEffectivePrivacyStatus,
  PRIVACY_PRESET_META,
  type EffectivePrivacyStatus,
} from "../../services/privacyGateway";

interface PrivacyShieldBadgeProps {
  agentId?: string | null;
  refreshTrigger?: number;
  className?: string;
}

export default function PrivacyShieldBadge({
  agentId,
  refreshTrigger = 0,
  className = "",
}: PrivacyShieldBadgeProps) {
  const router = useRouter();
  const [status, setStatus] = useState<EffectivePrivacyStatus | null>(null);

  useEffect(() => {
    let active = true;
    fetchEffectivePrivacyStatus(agentId)
      .then((res) => {
        if (active) setStatus(res);
      })
      .catch(() => {
        if (active) setStatus(null);
      });
    return () => {
      active = false;
    };
  }, [agentId, refreshTrigger]);

  if (!status) {
    return null;
  }

  const preset = status.effective_preset || "strict";
  const meta = PRIVACY_PRESET_META[preset];
  const isMaskingOn = status.pii_masking_enabled;
  const hasAgentOverride = Boolean(status.agent_override && status.agent_override !== "inherit");

  const tooltipTitle = (
    <div className="text-xs leading-relaxed max-w-[260px]">
      <div className="font-bold mb-1">{meta.label}</div>
      <div>{meta.description}</div>
      {hasAgentOverride && (
        <div className="mt-1 opacity-80">Bot-specific override active.</div>
      )}
      {status.is_admin && (
        <div className="mt-1.5 text-emerald-300 font-semibold">
          Click to configure in Global Settings
        </div>
      )}
    </div>
  );

  return (
    <Tooltip title={tooltipTitle}>
      <button
        type="button"
        onClick={() => {
          if (status.is_admin) {
            router.push("/dashboard/admin/settings");
          }
        }}
        className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-[11px] font-bold transition-all h-7 shadow-sm ${
          isMaskingOn
            ? "bg-emerald-500/10 text-emerald-500 border-emerald-500/25 hover:bg-emerald-500/15"
            : "bg-amber-500/10 text-amber-500 border-amber-500/25 hover:bg-amber-500/15"
        } ${status.is_admin ? "cursor-pointer" : "cursor-default"} ${className}`}
      >
        {isMaskingOn ? <ShieldCheck size={13} /> : <ShieldAlert size={13} />}
        <span className="hidden md:inline">{meta.shortLabel}</span>
        <span className="md:hidden">{isMaskingOn ? "PII Safe" : "PII Off"}</span>
      </button>
    </Tooltip>
  );
}
