"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  Alert,
  Badge,
  Button,
  Col,
  Drawer,
  Empty,
  Input,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Timeline,
  Tooltip,
  Typography,
  message,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  ReloadOutlined,
  SearchOutlined,
  HistoryOutlined,
  InfoCircleOutlined,
} from "@ant-design/icons";
import {
  Activity,
  AlertTriangle,
  Bot,
  Globe,
  Play,
  Power,
  Radio,
  ShieldAlert,
  ShieldCheck,
  Users,
} from "lucide-react";
import useAxios from "@/app/hooks/useAxios";

const { Title, Text } = Typography;
const { TextArea } = Input;

const DEFAULT_UNAVAILABLE_MESSAGE =
  "The website application is temporarily unavailable. The administrator has currently disabled this service. Please try again later.";

interface WebsitePluginUsageStats {
  agent_id: string;
  agent_name: string;
  plugin_name: string;
  service_status: "ACTIVE" | "STOPPED";
  version: number;
  has_custom_config: boolean;
  enable_file_attachments?: boolean;
  total_plugin_users: number;
  active_plugin_users: number;
  active_sessions: number;
  ongoing_requests: number;
  has_ongoing_requests: boolean;
  total_requests: number;
  total_sessions: number;
  agent_assigned_users_count: number;
  last_activity_at?: string | null;
  status_changed_at?: string | null;
  status_reason?: string | null;
}

interface WebsitePluginSummaryItem extends WebsitePluginUsageStats {
  agent_is_active: boolean;
  website_url?: string | null;
  embed_source?: string | null;
  registered_website_url?: string | null;
  stopped_at?: string | null;
  started_at?: string | null;
}

interface WebsitePluginListPayload {
  success: boolean;
  plugins: WebsitePluginSummaryItem[];
  total: number;
  active_count: number;
  stopped_count: number;
}

interface WebsitePluginUsagePayload {
  success: boolean;
  usage: WebsitePluginUsageStats;
  default_unavailable_message: string;
}

interface WebsitePluginActionPayload {
  success: boolean;
  changed: boolean;
  previous_status: string;
  plugin: WebsitePluginUsageStats;
  message: string;
}

interface WebsitePluginAuditLogItem {
  id: string;
  agent_id: string;
  action: "STOP_SERVICE" | "START_SERVICE" | string;
  previous_status: string;
  new_status: string;
  actor_user_id: string;
  actor_email?: string | null;
  reason?: string | null;
  usage_snapshot: {
    total_plugin_users?: number;
    active_plugin_users?: number;
    active_sessions?: number;
    ongoing_requests?: number;
    agent_assigned_users_count?: number;
  };
  version_after: number;
  occurred_at?: string | null;
}

interface WebsitePluginAuditPayload {
  success: boolean;
  logs: WebsitePluginAuditLogItem[];
  total: number;
}

export default function AdminWebsitePluginsPage() {
  const [searchText, setSearchText] = useState("");
  const [statusFilter, setStatusFilter] = useState<"ALL" | "ACTIVE" | "STOPPED">("ALL");

  // Stop confirmation modal state
  const [stopModalOpen, setStopModalOpen] = useState(false);
  const [selectedPlugin, setSelectedPlugin] = useState<WebsitePluginSummaryItem | null>(null);
  const [preShutdownUsage, setPreShutdownUsage] = useState<WebsitePluginUsageStats | null>(null);
  const [unavailablePreviewMsg, setUnavailablePreviewMsg] = useState(DEFAULT_UNAVAILABLE_MESSAGE);
  const [stopReason, setStopReason] = useState("");

  // Audit drawer state
  const [auditDrawerOpen, setAuditDrawerOpen] = useState(false);
  const [auditPlugin, setAuditPlugin] = useState<WebsitePluginSummaryItem | null>(null);
  const [togglingAttachmentId, setTogglingAttachmentId] = useState<string | null>(null);

  const [fetchPlugins, pluginsPayload, loadingPlugins] = useAxios<WebsitePluginListPayload>({
    endpoint: "ADMIN_WEBSITE_PLUGINS",
    hideErrorMsg: false,
  });

  const [fetchUsage, , loadingUsage] = useAxios<WebsitePluginUsagePayload>({
    endpoint: "ADMIN_WEBSITE_PLUGIN_USAGE",
  });

  const [stopPlugin, , stoppingPlugin] = useAxios<WebsitePluginActionPayload>({
    endpoint: "ADMIN_WEBSITE_PLUGIN_STOP",
  });

  const [startPlugin, , startingPlugin] = useAxios<WebsitePluginActionPayload>({
    endpoint: "ADMIN_WEBSITE_PLUGIN_START",
  });

  const [fetchAuditLogs, auditPayload, loadingAuditLogs] = useAxios<WebsitePluginAuditPayload>({
    endpoint: "ADMIN_WEBSITE_PLUGIN_AUDIT_LOGS",
  });

  const [updateAttachments] = useAxios<{
    success: boolean;
    agent_id: string;
    enable_file_attachments: boolean;
    message: string;
  }>({
    endpoint: "ADMIN_WEBSITE_PLUGIN_ATTACHMENTS",
  });

  const loadPlugins = useCallback(() => {
    fetchPlugins({
      hideGlobalLoader: true,
    });
  }, [fetchPlugins]);

  useEffect(() => {
    loadPlugins();
  }, [loadPlugins]);

  const plugins = useMemo<WebsitePluginSummaryItem[]>(() => {
    return Array.isArray(pluginsPayload?.plugins) ? pluginsPayload.plugins : [];
  }, [pluginsPayload]);

  const filteredPlugins = useMemo(() => {
    const q = searchText.trim().toLowerCase();
    return plugins.filter((item) => {
      const matchesStatus =
        statusFilter === "ALL" || item.service_status === statusFilter;
      const matchesQuery =
        !q ||
        item.plugin_name.toLowerCase().includes(q) ||
        item.agent_name.toLowerCase().includes(q) ||
        (item.website_url || "").toLowerCase().includes(q);
      return matchesStatus && matchesQuery;
    });
  }, [plugins, searchText, statusFilter]);

  const summaryStats = useMemo(() => {
    const total = plugins.length;
    const active = plugins.filter((p) => p.service_status === "ACTIVE").length;
    const stopped = plugins.filter((p) => p.service_status === "STOPPED").length;
    const activeSessions = plugins.reduce((sum, p) => sum + (p.active_sessions || 0), 0);
    const activeVisitors = plugins.reduce((sum, p) => sum + (p.active_plugin_users || 0), 0);
    const ongoingRequests = plugins.reduce((sum, p) => sum + (p.ongoing_requests || 0), 0);
    const totalVisitors = plugins.reduce((sum, p) => sum + (p.total_plugin_users || 0), 0);
    return {
      total,
      active,
      stopped,
      activeSessions,
      activeVisitors,
      ongoingRequests,
      totalVisitors,
    };
  }, [plugins]);

  const handleOpenStopDialog = async (record: WebsitePluginSummaryItem) => {
    setSelectedPlugin(record);
    setPreShutdownUsage(record);
    setStopReason("");
    setStopModalOpen(true);

    const res = await fetchUsage({
      path: `/${record.agent_id}/usage`,
      hideGlobalLoader: true,
    });
    if (res?.usage) {
      setPreShutdownUsage(res.usage);
      if (res.default_unavailable_message) {
        setUnavailablePreviewMsg(res.default_unavailable_message);
      }
    }
  };

  const handleConfirmStop = async () => {
    if (!selectedPlugin) return;
    const res = await stopPlugin({
      path: `/${selectedPlugin.agent_id}/stop`,
      data: {
        reason: stopReason.trim() || undefined,
        expected_version: preShutdownUsage?.version ?? selectedPlugin.version,
      },
    });
    if (res?.success) {
      message.success(res.message || "Website plugin service stopped.");
      setStopModalOpen(false);
      setSelectedPlugin(null);
      setPreShutdownUsage(null);
      loadPlugins();
    } else {
      // Refresh list on version conflict or error so UI catches up
      loadPlugins();
    }
  };

  const handleToggleFileAttachments = async (
    record: WebsitePluginSummaryItem,
    checked: boolean
  ) => {
    setTogglingAttachmentId(record.agent_id);
    try {
      const res = await updateAttachments({
        path: `/${record.agent_id}/attachments`,
        data: { enable_file_attachments: checked },
      });
      if (res?.success) {
        message.success(
          res.message ||
            (checked
              ? "File attachments enabled for embedded agent."
              : "File attachments disabled for embedded agent.")
        );
        loadPlugins();
      }
    } finally {
      setTogglingAttachmentId(null);
    }
  };

  const handleStartService = async (record: WebsitePluginSummaryItem) => {
    const res = await startPlugin({
      path: `/${record.agent_id}/start`,
      data: {
        expected_version: record.version,
      },
    });
    if (res?.success) {
      message.success(res.message || "Website plugin service restarted.");
      loadPlugins();
    } else {
      loadPlugins();
    }
  };

  const handleOpenAuditLogs = async (record: WebsitePluginSummaryItem) => {
    setAuditPlugin(record);
    setAuditDrawerOpen(true);
    await fetchAuditLogs({
      path: `/${record.agent_id}/audit-logs`,
      hideGlobalLoader: true,
    });
  };

  const formatTimestamp = (iso?: string | null) => {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString();
    } catch {
      return iso;
    }
  };

  const columns: ColumnsType<WebsitePluginSummaryItem> = [
    {
      title: "Website Plugin & Agent",
      key: "plugin",
      width: 260,
      render: (_, record) => (
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <Globe className="w-4 h-4 text-[#0fb5a1] shrink-0" />
            <Text strong className="text-[var(--app-text)]">
              {record.plugin_name}
            </Text>
          </div>
          <div className="flex flex-wrap items-center gap-1.5 text-xs text-[var(--app-text-muted)]">
            <Bot className="w-3.5 h-3.5 shrink-0" />
            <span>{record.agent_name}</span>
            {record.embed_source === "confirmed_and_live" ? (
              <Tag color="green" className="!m-0 !text-[10px]">
                Confirmed &amp; Live
              </Tag>
            ) : record.embed_source === "live_embed" ? (
              <Tag color="blue" className="!m-0 !text-[10px]">
                Live Website
              </Tag>
            ) : (
              <Tag color="cyan" className="!m-0 !text-[10px]">
                Confirmed Embed
              </Tag>
            )}
            {record.has_custom_config && (
              <Tag color="purple" className="!m-0 !text-[10px]">
                Customized
              </Tag>
            )}
          </div>
          {record.website_url && (
            <div className="text-[11px] text-[var(--app-text-muted)] truncate max-w-[230px]">
              {record.website_url}
            </div>
          )}
        </div>
      ),
    },
    {
      title: "Service Status",
      dataIndex: "service_status",
      key: "status",
      width: 220,
      render: (status: string, record) => {
        const isActive = status === "ACTIVE";
        return (
          <div className="space-y-1">
            <Tag
              color={isActive ? "success" : "error"}
              className="!rounded-full !px-3 !py-0.5 !font-semibold !text-xs inline-flex items-center gap-1.5"
            >
              <span
                className={`inline-block w-2 h-2 rounded-full ${
                  isActive ? "bg-emerald-500" : "bg-rose-500"
                }`}
              />
              {isActive ? "ACTIVE" : "STOPPED"}
            </Tag>
            {record.status_changed_at && (
              <div className="text-[11px] text-[var(--app-text-muted)]">
                Updated {formatTimestamp(record.status_changed_at)}
              </div>
            )}
            {!isActive && record.status_reason && (
              <Tooltip title={record.status_reason}>
                <div className="text-[11px] text-rose-600 dark:text-rose-400 line-clamp-2 max-w-[200px] leading-snug">
                  Notice: {record.status_reason}
                </div>
              </Tooltip>
            )}
          </div>
        );
      },
    },
    {
      title: (
        <span className="inline-flex items-center gap-1">
          Plugin Users
          <Tooltip title="Distinct website visitors who have interacted with this embed widget (separate from assigned agent users).">
            <InfoCircleOutlined className="text-xs text-[var(--app-text-muted)]" />
          </Tooltip>
        </span>
      ),
      key: "plugin_users",
      width: 170,
      render: (_, record) => (
        <div className="space-y-0.5">
          <div className="flex items-center gap-2">
            <Text strong className="text-base text-[var(--app-text)]">
              {record.active_plugin_users}
            </Text>
            <Text className="text-xs text-[var(--app-text-muted)]">active</Text>
          </div>
          <div className="text-xs text-[var(--app-text-muted)]">
            {record.total_plugin_users} total plugin visitor
            {record.total_plugin_users === 1 ? "" : "s"}
          </div>
        </div>
      ),
    },
    {
      title: "Active Sessions & Requests",
      key: "sessions_requests",
      width: 210,
      render: (_, record) => (
        <div className="space-y-1">
          <div className="flex items-center gap-2">
            <Badge
              status={record.active_sessions > 0 ? "processing" : "default"}
              text={
                <span className="text-xs font-medium text-[var(--app-text)]">
                  {record.active_sessions} active session
                  {record.active_sessions === 1 ? "" : "s"}
                </span>
              }
            />
          </div>
          <div className="flex items-center gap-2 text-xs">
            <span
              className={`font-semibold ${
                record.ongoing_requests > 0 ? "text-amber-500" : "text-[var(--app-text-muted)]"
              }`}
            >
              {record.ongoing_requests} ongoing
            </span>
            <span className="text-[var(--app-text-muted)]">
              • {record.total_requests} total reqs
            </span>
          </div>
          <div className="text-[11px] text-[var(--app-text-muted)]">
            Last activity: {formatTimestamp(record.last_activity_at)}
          </div>
        </div>
      ),
    },
    {
      title: (
        <span className="inline-flex items-center gap-1">
          Assigned Agent Users
          <Tooltip title="Registered internal users assigned to or using this agent in the dashboard. Unaffected by stopping website plugins.">
            <InfoCircleOutlined className="text-xs text-[var(--app-text-muted)]" />
          </Tooltip>
        </span>
      ),
      dataIndex: "agent_assigned_users_count",
      key: "assigned_users",
      width: 170,
      render: (count: number) => (
        <div className="space-y-0.5">
          <div className="flex items-center gap-1.5">
            <Users className="w-3.5 h-3.5 text-indigo-500" />
            <Text strong className="text-[var(--app-text)]">
              {count}
            </Text>
            <Text className="text-xs text-[var(--app-text-muted)]">internal</Text>
          </div>
          <div className="text-[11px] text-[var(--app-text-muted)]">
            Independent of widget traffic
          </div>
        </div>
      ),
    },
    {
      title: (
        <span className="inline-flex items-center gap-1">
          Enable File Attachments
          <Tooltip title="Controls whether visitors can attach supported PDF files in this embedded website agent.">
            <InfoCircleOutlined className="text-xs text-[var(--app-text-muted)]" />
          </Tooltip>
        </span>
      ),
      key: "enable_file_attachments",
      width: 190,
      render: (_, record) => {
        const enabled = Boolean(record.enable_file_attachments);
        return (
          <div className="flex items-center gap-2.5">
            <Switch
              checked={enabled}
              loading={togglingAttachmentId === record.agent_id}
              onChange={(checked) => handleToggleFileAttachments(record, checked)}
              aria-label={`Enable file attachments for ${record.plugin_name}`}
            />
            <span
              className={`text-xs font-medium ${
                enabled ? "text-emerald-600" : "text-[var(--app-text-muted)]"
              }`}
            >
              {enabled ? "Enabled" : "Disabled"}
            </span>
          </div>
        );
      },
    },
    {
      title: "Service Control",
      key: "actions",
      fixed: "right",
      width: 210,
      render: (_, record) => {
        const isActive = record.service_status === "ACTIVE";
        return (
          <Space size="small">
            {isActive ? (
              <Button
                danger
                type="primary"
                size="middle"
                icon={<Power className="w-3.5 h-3.5" />}
                onClick={() => handleOpenStopDialog(record)}
                className="!rounded-lg !bg-rose-600 hover:!bg-rose-700 !border-rose-600 !text-white !inline-flex !items-center !gap-1.5 !font-medium"
              >
                Stop Service
              </Button>
            ) : (
              <Popconfirm
                title="Restart Website Plugin Service?"
                description="Visitors will immediately regain access without reconfiguring the agent."
                okText="Start Service"
                cancelText="Cancel"
                onConfirm={() => handleStartService(record)}
              >
                <Button
                  type="primary"
                  size="middle"
                  loading={startingPlugin}
                  icon={<Play className="w-3.5 h-3.5" />}
                  className="!rounded-lg !bg-[#0fb5a1] hover:!bg-[#0ca08e] !border-none !inline-flex !items-center !gap-1.5 !font-medium"
                >
                  Start Service
                </Button>
              </Popconfirm>
            )}
            <Tooltip title="View Start/Stop Audit Logs">
              <Button
                icon={<HistoryOutlined />}
                onClick={() => handleOpenAuditLogs(record)}
                className="!rounded-lg"
              />
            </Tooltip>
          </Space>
        );
      },
    },
  ];

  const auditLogs = useMemo(() => {
    return Array.isArray(auditPayload?.logs) ? auditPayload.logs : [];
  }, [auditPayload]);

  return (
    <div className="p-4 sm:p-6 md:p-8 pb-24 max-w-[1600px] mx-auto space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div className="space-y-1">
          <div className="flex items-center gap-2.5">
            <div className="w-10 h-10 rounded-xl bg-[#0fb5a1]/10 border border-[#0fb5a1]/20 flex items-center justify-center text-[#0fb5a1]">
              <Globe className="w-5 h-5" />
            </div>
            <div>
              <Title level={3} className="!m-0 !text-[var(--app-text)]">
                Website Plugin Service Management
              </Title>
              <Text className="text-sm text-[var(--app-text-muted)]">
                Monitor live website widget usage and instantly stop or restart public website-serving plugins for your tenant.
              </Text>
            </div>
          </div>
        </div>

        <Button
          icon={<ReloadOutlined />}
          onClick={loadPlugins}
          loading={loadingPlugins}
          className="!rounded-xl !h-10 !px-4"
        >
          Refresh Status
        </Button>
      </div>

      {/* KPI Cards */}
      <Row gutter={[16, 16]}>
        <Col xs={24} sm={12} lg={6}>
          <div className="rounded-2xl border border-[var(--app-border)] bg-[var(--app-card)] p-5 shadow-sm">
            <div className="flex items-center justify-between">
              <Text className="text-xs font-semibold uppercase tracking-wider text-[var(--app-text-muted)]">
                Website Plugins
              </Text>
              <Globe className="w-4 h-4 text-[#0fb5a1]" />
            </div>
            <div className="mt-2 flex items-baseline gap-3">
              <span className="text-2xl font-bold text-[var(--app-text)]">
                {summaryStats.total}
              </span>
              <span className="text-xs text-emerald-500 font-medium">
                {summaryStats.active} active
              </span>
              {summaryStats.stopped > 0 && (
                <span className="text-xs text-rose-500 font-medium">
                  • {summaryStats.stopped} stopped
                </span>
              )}
            </div>
          </div>
        </Col>

        <Col xs={24} sm={12} lg={6}>
          <div className="rounded-2xl border border-[var(--app-border)] bg-[var(--app-card)] p-5 shadow-sm">
            <div className="flex items-center justify-between">
              <Text className="text-xs font-semibold uppercase tracking-wider text-[var(--app-text-muted)]">
                Active Plugin Sessions
              </Text>
              <Radio className="w-4 h-4 text-sky-500" />
            </div>
            <div className="mt-2 flex items-baseline gap-2">
              <span className="text-2xl font-bold text-[var(--app-text)]">
                {summaryStats.activeSessions}
              </span>
              <span className="text-xs text-[var(--app-text-muted)]">
                ({summaryStats.activeVisitors} live visitor
                {summaryStats.activeVisitors === 1 ? "" : "s"})
              </span>
            </div>
          </div>
        </Col>

        <Col xs={24} sm={12} lg={6}>
          <div className="rounded-2xl border border-[var(--app-border)] bg-[var(--app-card)] p-5 shadow-sm">
            <div className="flex items-center justify-between">
              <Text className="text-xs font-semibold uppercase tracking-wider text-[var(--app-text-muted)]">
                Ongoing Requests
              </Text>
              <Activity className="w-4 h-4 text-amber-500" />
            </div>
            <div className="mt-2 flex items-baseline gap-2">
              <span className="text-2xl font-bold text-[var(--app-text)]">
                {summaryStats.ongoingRequests}
              </span>
              <span className="text-xs text-[var(--app-text-muted)]">
                in-flight interactions
              </span>
            </div>
          </div>
        </Col>

        <Col xs={24} sm={12} lg={6}>
          <div className="rounded-2xl border border-[var(--app-border)] bg-[var(--app-card)] p-5 shadow-sm">
            <div className="flex items-center justify-between">
              <Text className="text-xs font-semibold uppercase tracking-wider text-[var(--app-text-muted)]">
                Total Plugin Visitors
              </Text>
              <Users className="w-4 h-4 text-indigo-500" />
            </div>
            <div className="mt-2 flex items-baseline gap-2">
              <span className="text-2xl font-bold text-[var(--app-text)]">
                {summaryStats.totalVisitors}
              </span>
              <span className="text-xs text-[var(--app-text-muted)]">
                distinct website users
              </span>
            </div>
          </div>
        </Col>
      </Row>

      {/* Filter Toolbar & Table */}
      <div className="rounded-2xl border border-[var(--app-border)] bg-[var(--app-card)] p-5 shadow-sm space-y-4">
        <div className="flex flex-col sm:flex-row gap-3 sm:items-center sm:justify-between">
          <Input
            allowClear
            prefix={<SearchOutlined className="text-[var(--app-text-muted)]" />}
            placeholder="Search by website plugin name, agent name, or website URL..."
            value={searchText}
            onChange={(e) => setSearchText(e.target.value)}
            className="sm:max-w-md !rounded-xl"
          />

          <Select
            value={statusFilter}
            onChange={(val) => setStatusFilter(val)}
            className="w-full sm:w-48"
            options={[
              { label: "All Statuses", value: "ALL" },
              { label: "Active Only", value: "ACTIVE" },
              { label: "Stopped Only", value: "STOPPED" },
            ]}
          />
        </div>

        <Table<WebsitePluginSummaryItem>
          rowKey="agent_id"
          columns={columns}
          dataSource={filteredPlugins}
          loading={loadingPlugins}
          scroll={{ x: 1050 }}
          pagination={{ pageSize: 10, showSizeChanger: true }}
          locale={{
            emptyText: (
              <Empty
                description={
                  <div className="space-y-2 py-2">
                    <div className="font-medium text-[var(--app-text)]">
                      No website-embedded agents found yet
                    </div>
                    <div className="text-xs text-[var(--app-text-muted)] max-w-md mx-auto">
                      Only agents confirmed for embedding on Integrations or actively embedded via the website script appear here.
                    </div>
                  </div>
                }
              >
                <Link href="/dashboard/integrations">
                  <Button type="primary" className="!bg-[#0fb5a1] !border-none !rounded-xl">
                    Go to Integrations to Confirm &amp; Copy Embed Code
                  </Button>
                </Link>
              </Empty>
            ),
          }}
        />
      </div>

      {/* Pre-Shutdown Confirmation Modal */}
      <Modal
        open={stopModalOpen}
        onCancel={() => {
          setStopModalOpen(false);
          setSelectedPlugin(null);
        }}
        title={
          <div className="flex items-center gap-2 text-rose-600">
            <ShieldAlert className="w-5 h-5" />
            <span>Confirm Website Plugin Shutdown</span>
          </div>
        }
        footer={[
          <Button
            key="cancel"
            onClick={() => setStopModalOpen(false)}
            disabled={stoppingPlugin}
          >
            Cancel
          </Button>,
          <Button
            key="confirm"
            danger
            type="primary"
            loading={stoppingPlugin}
            disabled={loadingUsage}
            onClick={handleConfirmStop}
          >
            Confirm Stop Service
          </Button>,
        ]}
        width={560}
      >
        <Spin spinning={loadingUsage}>
          <div className="space-y-4 pt-2">
            {preShutdownUsage && (
              <>
                <div className="rounded-xl border border-[var(--app-border)] bg-[var(--app-surface-muted)] p-3.5">
                  <div className="text-xs uppercase tracking-wider text-[var(--app-text-muted)] font-semibold">
                    Target Website Plugin
                  </div>
                  <div className="mt-1 flex items-center justify-between gap-2">
                    <Text strong className="text-base text-[var(--app-text)]">
                      {preShutdownUsage.plugin_name}
                    </Text>
                    <Tag color="blue">{preShutdownUsage.agent_name}</Tag>
                  </div>
                </div>

                {/* Live Website Usage Breakdown */}
                <div className="grid grid-cols-2 gap-3">
                  <div className="rounded-xl border border-[var(--app-border)] p-3">
                    <div className="text-xs text-[var(--app-text-muted)]">
                      Active Plugin Users
                    </div>
                    <div className="text-xl font-bold text-[var(--app-text)]">
                      {preShutdownUsage.active_plugin_users}
                    </div>
                    <div className="text-[11px] text-[var(--app-text-muted)]">
                      of {preShutdownUsage.total_plugin_users} total plugin users
                    </div>
                  </div>

                  <div className="rounded-xl border border-[var(--app-border)] p-3">
                    <div className="text-xs text-[var(--app-text-muted)]">
                      Active Sessions & Requests
                    </div>
                    <div className="text-xl font-bold text-[var(--app-text)]">
                      {preShutdownUsage.active_sessions} sessions
                    </div>
                    <div className="text-[11px] text-[var(--app-text-muted)]">
                      {preShutdownUsage.ongoing_requests} ongoing request
                      {preShutdownUsage.ongoing_requests === 1 ? "" : "s"}
                    </div>
                  </div>
                </div>

                {preShutdownUsage.ongoing_requests > 0 ? (
                  <Alert
                    type="warning"
                    showIcon
                    icon={<AlertTriangle className="w-4 h-4 mt-0.5" />}
                    message={`${preShutdownUsage.ongoing_requests} ongoing interaction(s) currently in progress`}
                    description="In-flight requests will complete safely without errors, while all new website plugin requests will be blocked immediately."
                  />
                ) : preShutdownUsage.active_sessions > 0 ? (
                  <Alert
                    type="warning"
                    showIcon
                    message={`${preShutdownUsage.active_sessions} active website session(s) connected`}
                    description="New messages from connected visitors and new website visitors will immediately see the unavailable notice."
                  />
                ) : (
                  <Alert
                    type="info"
                    showIcon
                    message="No active website sessions or ongoing requests right now."
                    description="The service will stop immediately while preserving all agent configs, knowledge bases, and internal chats."
                  />
                )}

                <div className="rounded-xl border border-[var(--app-border)] bg-[var(--app-surface-muted)] px-3.5 py-2.5 flex items-center justify-between text-xs">
                  <span className="text-[var(--app-text-muted)]">
                    Assigned Internal Agent Users (unaffected):
                  </span>
                  <Tag className="!m-0 font-semibold">
                    {preShutdownUsage.agent_assigned_users_count} user
                    {preShutdownUsage.agent_assigned_users_count === 1 ? "" : "s"}
                  </Tag>
                </div>

                <div>
                  <label className="block text-xs font-semibold text-[var(--app-text-muted)] mb-1.5">
                    Visitor Notice Message / Shutdown Reason (optional)
                  </label>
                  <TextArea
                    rows={2}
                    maxLength={500}
                    placeholder="e.g., Contact Gramosoft for additional services, or scheduled maintenance notice..."
                    value={stopReason}
                    onChange={(e) => setStopReason(e.target.value)}
                  />
                  <div className="text-[11px] text-[var(--app-text-muted)] mt-1">
                    Leave blank to show the default unavailability notice, or enter a custom message to display directly in the website widget.
                  </div>
                </div>

                <div className="rounded-xl border border-rose-200 dark:border-rose-900/40 bg-rose-50/60 dark:bg-rose-950/20 p-3 text-xs space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-rose-700 dark:text-rose-300">
                      Live Preview — Message shown to website visitors:
                    </span>
                    <Tag color={stopReason.trim() ? "orange" : "default"} className="!m-0 !text-[10px]">
                      {stopReason.trim() ? "Custom Message" : "Default Message"}
                    </Tag>
                  </div>
                  <div className="text-rose-950 dark:text-rose-100 bg-white/80 dark:bg-slate-900/60 rounded-lg border border-rose-200/70 dark:border-rose-800/40 px-3 py-2 leading-relaxed">
                    {stopReason.trim() || unavailablePreviewMsg}
                  </div>
                </div>
              </>
            )}
          </div>
        </Spin>
      </Modal>

      {/* Audit Log Drawer */}
      <Drawer
        title={
          <div className="flex items-center gap-2">
            <ShieldCheck className="w-5 h-5 text-[#0fb5a1]" />
            <span>
              Service Audit History
              {auditPlugin ? ` — ${auditPlugin.plugin_name}` : ""}
            </span>
          </div>
        }
        open={auditDrawerOpen}
        onClose={() => setAuditDrawerOpen(false)}
        width={480}
      >
        <Spin spinning={loadingAuditLogs}>
          {auditLogs.length === 0 ? (
            <div className="text-center py-10 text-sm text-[var(--app-text-muted)]">
              No administrator start/stop actions recorded for this website plugin yet.
            </div>
          ) : (
            <Timeline
              items={auditLogs.map((log) => {
                const isStop = log.action === "STOP_SERVICE";
                return {
                  color: isStop ? "red" : "green",
                  children: (
                    <div className="space-y-1 pb-2">
                      <div className="flex items-center justify-between gap-2">
                        <Tag color={isStop ? "error" : "success"}>
                          {isStop ? "STOPPED" : "STARTED"}
                        </Tag>
                        <span className="text-[11px] text-[var(--app-text-muted)]">
                          {formatTimestamp(log.occurred_at)}
                        </span>
                      </div>
                      <div className="text-xs font-medium text-[var(--app-text)]">
                        {log.previous_status} → {log.new_status} (v{log.version_after})
                      </div>
                      {log.actor_email && (
                        <div className="text-xs text-[var(--app-text-muted)]">
                          Admin: {log.actor_email}
                        </div>
                      )}
                      {log.reason && (
                        <div className="text-xs text-[var(--app-text)] bg-[var(--app-surface-muted)] rounded px-2 py-1">
                          Reason: {log.reason}
                        </div>
                      )}
                      <div className="text-[11px] text-[var(--app-text-muted)]">
                        Snapshot: {log.usage_snapshot?.active_plugin_users ?? 0} active visitors •{" "}
                        {log.usage_snapshot?.active_sessions ?? 0} active sessions •{" "}
                        {log.usage_snapshot?.ongoing_requests ?? 0} ongoing reqs
                      </div>
                    </div>
                  ),
                };
              })}
            />
          )}
        </Spin>
      </Drawer>
    </div>
  );
}
