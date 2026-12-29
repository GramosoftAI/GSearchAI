"use client";

import React, { useCallback, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Flex,
  Input,
  Row,
  Select,
  Spin,
  Switch,
  Table,
  Tabs,
  Tag,
  Typography,
} from "antd";
import {
  CheckCircleOutlined,
  ExperimentOutlined,
  LockOutlined,
  ReloadOutlined,
  RobotOutlined,
  SafetyCertificateOutlined,
} from "@ant-design/icons";
import { ShieldCheck, ShieldOff } from "lucide-react";
import { toast } from "react-hot-toast";
import useAxios from "../../../hooks/useAxios";
import {
  fetchPrivacyAuditEvents,
  fetchSimplePrivacyConfig,
  PRIVACY_PRESET_META,
  runPrivacyDryRunPreview,
  updateSimplePrivacyConfig,
  type AgentPrivacyPreset,
  type DryRunDetectionItem,
  type DryRunPreviewResult,
  type PrivacyAuditEventItem,
  type SimplePrivacyConfig,
  type SimplePrivacyPreset,
} from "../../../services/privacyGateway";

const { Title, Text } = Typography;
const { TextArea } = Input;

const SAMPLE_TEST_TEXT =
  "My name is Arun Kumar, PAN ABCPE1234F, Aadhaar 2345 6789 0123, phone +91 9876543210, email arun.kumar@example.com, and dummy API key sk-proj-TestKey1234567890ABCDEF.";

const WORKSPACE_PRESETS: SimplePrivacyPreset[] = ["strict", "balanced", "secrets_only"];

export default function AdminSettingsPage() {
  const [config, setConfig] = useState<SimplePrivacyConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const [selectedAgentId, setSelectedAgentId] = useState<string | null>(null);
  const [agentPresetValue, setAgentPresetValue] = useState<AgentPrivacyPreset>("inherit");

  const [previewInput, setPreviewInput] = useState(SAMPLE_TEST_TEXT);
  const [previewAgentId, setPreviewAgentId] = useState<string | undefined>(undefined);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewResult, setPreviewResult] = useState<DryRunPreviewResult | null>(null);

  const [auditEvents, setAuditEvents] = useState<PrivacyAuditEventItem[]>([]);
  const [auditLoading, setAuditLoading] = useState(false);

  const [getAgents, agentsRes] = useAxios<any>({ endpoint: "GETAGENTLIST" });
  const agents: Array<{ id: string; name: string }> = agentsRes?.data?.agents ?? [];

  const loadConfig = useCallback(async (agentId?: string | null) => {
    setLoading(true);
    try {
      const data = await fetchSimplePrivacyConfig(agentId);
      setConfig(data);
      if (agentId) {
        setAgentPresetValue(data.agent_override || "inherit");
      }
    } catch (err: any) {
      toast.error(err?.message || "Failed to load Privacy Gateway settings");
    } finally {
      setLoading(false);
    }
  }, []);

  const loadAudit = useCallback(async () => {
    setAuditLoading(true);
    try {
      const rows = await fetchPrivacyAuditEvents(30);
      setAuditEvents(rows);
    } catch {
      setAuditEvents([]);
    } finally {
      setAuditLoading(false);
    }
  }, []);

  useEffect(() => {
    loadConfig();
    loadAudit();
    getAgents();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleToggleWorkspaceMasking = async (enabled: boolean) => {
    const nextPreset: SimplePrivacyPreset = enabled ? "strict" : "secrets_only";
    await handleSaveTenantPreset(nextPreset);
  };

  const handleSaveTenantPreset = async (preset: SimplePrivacyPreset) => {
    setSaving(true);
    try {
      const updated = await updateSimplePrivacyConfig({
        scope: "tenant",
        preset,
        change_reason: "admin_settings_toggle",
      });
      setConfig(updated);
      toast.success(
        preset === "secrets_only"
          ? "Workspace PII masking turned OFF (secrets remain redacted)."
          : `Workspace privacy preset updated to ${PRIVACY_PRESET_META[preset].label}.`
      );
      loadAudit();
    } catch (err: any) {
      toast.error(err?.message || "Could not update workspace privacy preset");
    } finally {
      setSaving(false);
    }
  };

  const handleSelectOverrideAgent = async (agentId: string) => {
    setSelectedAgentId(agentId);
    const existing = config?.agent_overrides?.[agentId];
    setAgentPresetValue(existing || "inherit");
  };

  const handleSaveAgentOverride = async (preset: AgentPrivacyPreset) => {
    if (!selectedAgentId) return;
    setSaving(true);
    try {
      const updated = await updateSimplePrivacyConfig({
        scope: "agent",
        agent_id: selectedAgentId,
        preset,
        change_reason: "admin_settings_agent_override",
      });
      setConfig(updated);
      setAgentPresetValue(preset);
      toast.success(`Bot privacy policy updated (${PRIVACY_PRESET_META[preset].shortLabel}).`);
      loadAudit();
    } catch (err: any) {
      toast.error(err?.message || "Failed to save bot privacy override");
    } finally {
      setSaving(false);
    }
  };

  const handleRunDryPreview = async () => {
    if (!previewInput.trim()) {
      toast.error("Enter sample text to preview masking.");
      return;
    }
    setPreviewLoading(true);
    try {
      const res = await runPrivacyDryRunPreview({
        sample_text: previewInput,
        agent_id: previewAgentId || null,
      });
      setPreviewResult(res);
    } catch (err: any) {
      toast.error(err?.message || "Dry-run preview failed");
    } finally {
      setPreviewLoading(false);
    }
  };

  const workspacePiiEnabled = config ? config.tenant_pii_masking_enabled : true;

  return (
    <div className="max-w-6xl mx-auto px-4 md:px-8 py-6 space-y-6">
      <Flex justify="space-between" align="center" wrap="wrap" gap={12}>
        <div>
          <Flex align="center" gap={10}>
            <div className="w-10 h-10 rounded-xl bg-[#0fb5a1]/10 text-[#0fb5a1] flex items-center justify-center">
              <SafetyCertificateOutlined style={{ fontSize: 20 }} />
            </div>
            <div>
              <Title level={3} className="!m-0 !text-[var(--app-text)] !font-black tracking-tight">
                Global Settings · LLM Privacy Gateway
              </Title>
              <Text className="text-[var(--app-text-soft)] text-sm">
                Control workspace-wide PII masking, per-bot overrides, and test sanitization before sending data to external LLMs.
              </Text>
            </div>
          </Flex>
        </div>
        <Button
          icon={<ReloadOutlined />}
          onClick={() => {
            loadConfig(selectedAgentId);
            loadAudit();
          }}
          loading={loading}
          className="!rounded-xl"
        >
          Refresh
        </Button>
      </Flex>

      {loading && !config ? (
        <Card className="!rounded-2xl bg-[var(--app-surface)] border-[var(--app-border)]">
          <div className="py-12 flex justify-center">
            <Spin size="large" />
          </div>
        </Card>
      ) : (
        <Tabs
          defaultActiveKey="controls"
          items={[
            {
              key: "controls",
              label: (
                <span className="font-semibold">
                  <SafetyCertificateOutlined className="mr-1.5" />
                  Masking Controls &amp; Live Verification
                </span>
              ),
              children: (
                <div className="space-y-6">
                  {/* Master Switch Card */}
                  <Card className="!rounded-2xl bg-[var(--app-surface)] border-[var(--app-border)] shadow-sm">
                    <Flex justify="space-between" align="center" wrap="wrap" gap={16}>
                      <Flex align="center" gap={14}>
                        <div
                          className={`w-12 h-12 rounded-2xl flex items-center justify-center ${
                            workspacePiiEnabled
                              ? "bg-emerald-500/15 text-emerald-500"
                              : "bg-amber-500/15 text-amber-500"
                          }`}
                        >
                          {workspacePiiEnabled ? <ShieldCheck size={24} /> : <ShieldOff size={24} />}
                        </div>
                        <div>
                          <Flex align="center" gap={8}>
                            <Text strong className="text-base text-[var(--app-text)]">
                              Workspace LLM PII Masking
                            </Text>
                            <Tag color={workspacePiiEnabled ? "green" : "orange"} className="!font-bold">
                              {workspacePiiEnabled ? "ENABLED" : "PII OFF (SECRETS PROTECTED)"}
                            </Tag>
                          </Flex>
                          <Text className="text-xs text-[var(--app-text-soft)] block mt-0.5">
                            Automatically masks sensitive personal &amp; financial data before prompts leave your server.
                          </Text>
                        </div>
                      </Flex>

                      <Flex align="center" gap={12}>
                        <Text className="text-xs font-bold uppercase tracking-wider text-[var(--app-text-soft)]">
                          {workspacePiiEnabled ? "On" : "Off"}
                        </Text>
                        <Switch
                          checked={workspacePiiEnabled}
                          loading={saving}
                          onChange={handleToggleWorkspaceMasking}
                        />
                      </Flex>
                    </Flex>

                    <Alert
                      className="!mt-4 !rounded-xl"
                      type="info"
                      showIcon
                      icon={<LockOutlined />}
                      message="Mandatory Secret Protection Always Active"
                      description="Even if you turn PII masking OFF for readability, API keys, passwords, JWT tokens, and private keys are ALWAYS irreversibly redacted ([REDACTED_SECRET]) by global security rules."
                    />
                  </Card>

                  {/* 3 Preset Cards */}
                  <div>
                    <Text className="text-xs font-black uppercase tracking-widest text-[var(--app-text-soft)] block mb-3">
                      Protection Mode Preset
                    </Text>
                    <Row gutter={[16, 16]}>
                      {WORKSPACE_PRESETS.map((presetKey) => {
                        const meta = PRIVACY_PRESET_META[presetKey];
                        const isSelected = config?.tenant_preset === presetKey;
                        return (
                          <Col xs={24} md={8} key={presetKey}>
                            <Card
                              hoverable
                              onClick={() => !saving && handleSaveTenantPreset(presetKey)}
                              className={`h-full !rounded-2xl transition-all cursor-pointer ${
                                isSelected
                                  ? "!border-2 !border-[#0fb5a1] bg-[#0fb5a1]/5 shadow-md"
                                  : "bg-[var(--app-surface)] border border-[var(--app-border)]"
                              }`}
                            >
                              <Flex justify="space-between" align="start" gap={8}>
                                <Text strong className="text-sm text-[var(--app-text)]">
                                  {meta.label}
                                </Text>
                                {isSelected && (
                                  <CheckCircleOutlined style={{ color: "#0fb5a1", fontSize: 18 }} />
                                )}
                              </Flex>
                              <Text className="text-xs text-[var(--app-text-soft)] block mt-2 leading-relaxed">
                                {meta.description}
                              </Text>
                            </Card>
                          </Col>
                        );
                      })}
                    </Row>
                  </div>

                  {/* Per-Bot Override Section */}
                  <Card className="!rounded-2xl bg-[var(--app-surface)] border-[var(--app-border)] shadow-sm">
                    <Flex align="center" gap={8} className="mb-3">
                      <RobotOutlined className="text-[#0fb5a1] text-base" />
                      <Text strong className="text-sm text-[var(--app-text)]">
                        Per-Bot Masking Override (Optional)
                      </Text>
                    </Flex>
                    <Text className="text-xs text-[var(--app-text-soft)] block mb-4">
                      Keep most bots on Workspace Default, or customize specific bots (for example, keep HR Bot Strict and Public Docs Bot PII Off).
                    </Text>

                    <Row gutter={[12, 12]} align="middle">
                      <Col xs={24} md={10}>
                        <Select
                          showSearch
                          optionFilterProp="label"
                          placeholder="Select a Bot to customize..."
                          className="w-full"
                          value={selectedAgentId || undefined}
                          onChange={handleSelectOverrideAgent}
                          options={agents.map((a) => ({
                            value: a.id,
                            label: `${a.name}${
                              config?.agent_overrides?.[a.id]
                                ? ` (${PRIVACY_PRESET_META[config.agent_overrides[a.id]].shortLabel})`
                                : ""
                            }`,
                          }))}
                        />
                      </Col>
                      <Col xs={24} md={10}>
                        <Select
                          disabled={!selectedAgentId || saving}
                          className="w-full"
                          value={agentPresetValue}
                          onChange={(val) => handleSaveAgentOverride(val as AgentPrivacyPreset)}
                          options={(["inherit", "strict", "balanced", "secrets_only"] as AgentPrivacyPreset[]).map(
                            (key) => ({
                              value: key,
                              label: PRIVACY_PRESET_META[key].label,
                            })
                          )}
                        />
                      </Col>
                      <Col xs={24} md={4}>
                        {selectedAgentId && (
                          <Tag color={PRIVACY_PRESET_META[agentPresetValue].tagColor} className="!font-bold">
                            {PRIVACY_PRESET_META[agentPresetValue].shortLabel}
                          </Tag>
                        )}
                      </Col>
                    </Row>
                  </Card>

                  {/* Live Test & Verify Sandbox */}
                  <Card className="!rounded-2xl bg-[var(--app-surface)] border-[var(--app-border)] shadow-sm">
                    <Flex justify="space-between" align="center" wrap="wrap" gap={12} className="mb-3">
                      <Flex align="center" gap={8}>
                        <ExperimentOutlined className="text-[#0fb5a1] text-base" />
                        <Text strong className="text-sm text-[var(--app-text)]">
                          Live Masking Verification Sandbox (Zero LLM Cost)
                        </Text>
                      </Flex>
                      <Button
                        size="small"
                        onClick={() => setPreviewInput(SAMPLE_TEST_TEXT)}
                        className="!rounded-lg"
                      >
                        Load Sample PII &amp; Secret
                      </Button>
                    </Flex>
                    <Text className="text-xs text-[var(--app-text-soft)] block mb-4">
                      Test your current ON/OFF configuration immediately. This runs locally through the exact Privacy Gateway rules used for live DeepInfra calls without sending anything externally.
                    </Text>

                    <Row gutter={[16, 16]}>
                      <Col xs={24} lg={12}>
                        <Text className="text-[11px] font-bold uppercase tracking-wider text-[var(--app-text-soft)] block mb-1.5">
                          1. Sample User Prompt
                        </Text>
                        <TextArea
                          rows={5}
                          value={previewInput}
                          onChange={(e) => setPreviewInput(e.target.value)}
                          placeholder="Paste synthetic test text with names, PAN, Aadhaar, email, or dummy API keys..."
                          className="!rounded-xl"
                        />
                        <Flex gap={8} align="center" className="mt-3" wrap="wrap">
                          <Select
                            allowClear
                            placeholder="Test as Workspace Default"
                            value={previewAgentId}
                            onChange={(val) => setPreviewAgentId(val)}
                            style={{ minWidth: 220 }}
                            options={agents.map((a) => ({ value: a.id, label: `Bot: ${a.name}` }))}
                          />
                          <Button
                            type="primary"
                            icon={<ExperimentOutlined />}
                            loading={previewLoading}
                            onClick={handleRunDryPreview}
                            className="!rounded-xl !bg-[#0fb5a1] !border-none !font-bold"
                          >
                            Verify Masking Output
                          </Button>
                        </Flex>
                      </Col>

                      <Col xs={24} lg={12}>
                        <Flex justify="space-between" align="center" className="mb-1.5">
                          <Text className="text-[11px] font-bold uppercase tracking-wider text-[var(--app-text-soft)]">
                            2. Exact Text Sent to External LLM
                          </Text>
                          {previewResult && (
                            <Flex gap={6}>
                              <Tag color={previewResult.pii_masking_enabled ? "green" : "orange"}>
                                {PRIVACY_PRESET_META[previewResult.effective_preset].shortLabel}
                              </Tag>
                              <Tag color="blue">Masked: {previewResult.masked_count}</Tag>
                              <Tag color="red">Redacted: {previewResult.redacted_count}</Tag>
                            </Flex>
                          )}
                        </Flex>
                        <div className="min-h-[126px] p-3 rounded-xl border border-[var(--app-border)] bg-[var(--app-surface-muted)] font-mono text-xs whitespace-pre-wrap break-words text-[var(--app-text)]">
                          {previewResult ? (
                            previewResult.blocked ? (
                              <Text type="danger">{previewResult.block_reason || "Blocked by policy"}</Text>
                            ) : (
                              previewResult.sanitized_text
                            )
                          ) : (
                            <span className="opacity-60">
                              Click &quot;Verify Masking Output&quot; to inspect the exact sanitized payload that would reach the external LLM.
                            </span>
                          )}
                        </div>
                      </Col>
                    </Row>

                    {previewResult && previewResult.detections.length > 0 && (
                      <Table<DryRunDetectionItem>
                        size="small"
                        className="mt-4"
                        pagination={false}
                        rowKey={(r, i) => `${r.entity_type}-${r.start}-${i}`}
                        dataSource={previewResult.detections}
                        columns={[
                          {
                            title: "Entity Type",
                            dataIndex: "entity_type",
                            render: (v: string) => <Tag className="!font-mono">{v}</Tag>,
                          },
                          { title: "Category", dataIndex: "category" },
                          {
                            title: "Decision",
                            dataIndex: "action",
                            render: (act: string) => (
                              <Tag
                                color={act === "redact" ? "red" : act === "mask" ? "green" : "default"}
                                className="!uppercase !font-bold"
                              >
                                {act}
                              </Tag>
                            ),
                          },
                          {
                            title: "Sent to LLM As",
                            dataIndex: "replacement",
                            render: (rep: string | null) =>
                              rep ? <code className="text-xs">{rep}</code> : <span className="text-xs opacity-60">Original allowed</span>,
                          },
                          {
                            title: "Confidence",
                            dataIndex: "confidence",
                            render: (c: number) => `${Math.round(c * 100)}%`,
                          },
                        ]}
                      />
                    )}
                  </Card>
                </div>
              ),
            },
            {
              key: "audit",
              label: <span className="font-semibold">Audit Log ({auditEvents.length})</span>,
              children: (
                <Card className="!rounded-2xl bg-[var(--app-surface)] border-[var(--app-border)]">
                  <Table<PrivacyAuditEventItem>
                    size="small"
                    loading={auditLoading}
                    rowKey="id"
                    dataSource={auditEvents}
                    pagination={{ pageSize: 10 }}
                    columns={[
                      {
                        title: "Time (UTC)",
                        dataIndex: "occurred_at",
                        width: 190,
                        render: (v: string) => <span className="font-mono text-xs">{v?.slice(0, 19).replace("T", " ")}</span>,
                      },
                      {
                        title: "Event",
                        dataIndex: "event_type",
                        render: (v: string) => <Tag color="blue">{v}</Tag>,
                      },
                      {
                        title: "Action",
                        dataIndex: "action",
                        render: (v: string | null) => (v ? <Tag>{v}</Tag> : "-"),
                      },
                      {
                        title: "Outcome",
                        dataIndex: "outcome",
                        render: (v: string) => (
                          <Tag color={v === "success" ? "green" : "red"}>{v}</Tag>
                        ),
                      },
                      {
                        title: "Request ID",
                        dataIndex: "request_id",
                        render: (v: string) => <span className="font-mono text-xs">{v}</span>,
                      },
                    ]}
                  />
                </Card>
              ),
            },
          ]}
        />
      )}
    </div>
  );
}
