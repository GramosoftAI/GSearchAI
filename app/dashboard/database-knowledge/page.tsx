"use client";

import React, { useState, useEffect, useCallback, useRef } from "react";
import { usePathname, useRouter } from "next/navigation";
import { useSession } from "next-auth/react";
import {
  Typography,
  Button,
  Card,
  Row,
  Col,
  Input,
  InputNumber,
  Select,
  Modal,
  Popover,
  Tag,
  Space,
  Table,
  Badge,
  Spin,
  Tabs,
  Collapse,
  Tooltip,
  Divider,
  Alert,
  Drawer,
  Statistic,
  Progress,
  Dropdown,
  Empty,
  Popconfirm,
  Radio,
  Segmented,
  Checkbox,
  Switch,
  Pagination,
} from "antd";
import {
  DatabaseOutlined,
  PlusOutlined,
  SyncOutlined,
  LoadingOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
  ThunderboltOutlined,
  SearchOutlined,
  EyeOutlined,
  ApartmentOutlined,
  TableOutlined,
  EditOutlined,
  CloseOutlined,
  CodeOutlined,
  FieldTimeOutlined,
  SafetyCertificateOutlined,
  InfoCircleOutlined,
  QuestionCircleOutlined,
  ArrowRightOutlined,
  DeleteOutlined,
  DownloadOutlined,
  CopyOutlined,
  FileTextOutlined,
  BookOutlined,
  DownOutlined,
  FilterOutlined,
  FullscreenOutlined,
  FullscreenExitOutlined,
  KeyOutlined,
  LinkOutlined,
  SaveOutlined,
  FunctionOutlined,
  BarChartOutlined,
  MenuOutlined,
  MessageOutlined,
  CheckOutlined,
} from "@ant-design/icons";
import { BsDatabaseFillGear } from "react-icons/bs";
import { marked } from "marked";
import { toast } from "react-hot-toast";
import { getCookie } from "../../config/cookies";
import PrivacyShieldBadge from "../../components/privacy/PrivacyShieldBadge";
import { API_BASE_URL, AUTH_COOKIE_KEY } from "../../config/config";
import { DatabaseStreamClient, DatabaseStreamEvent } from "../../services/databaseStreamClient";
import { DatabasePipelineProgress } from "../../components/DatabasePipelineProgress";
import { DatabaseChartView } from "../../components/DatabaseChartView";
import {
  ChartType,
  MaskingMappingTrace,
  MaskingStageTrace,
  MaskingTrace,
  VisualizationResponse,
} from "../../types/visualization";
import { SchemaERDiagramViewer } from "../../components/SchemaERDiagramViewer";
import {
  SemanticMetricsPanel,
  ApprovedJoinsPanel,
  UnmatchedTermsPanel,
  SemanticMetricItem,
  ApprovedJoinItem,
  UnmatchedTermItem,
} from "../../components/ColumnMappingExtras";
import { ValueMappingModal } from "../../components/ValueMappingModal";

const { Title, Text, Paragraph } = Typography;
const { TextArea } = Input;

interface DBKnowledgebase {
  id: string;
  agent_id?: string | null;
  name: string;
  description: string;
  database_type: string;
  status: string;
  schema_version?: string;
  last_introspected_at?: string;
  created_at: string;
  updated_at: string;
}

interface AgentSummary {
  id: string;
  name: string;
  is_active?: boolean;
}

interface StructuredProfileItem {
  schema_name: string;
  table_name: string;
  primary_key: string;
  business_key?: string;
  status_column?: string;
  subject_column?: string;
  description_columns?: string[];
  resolution_columns?: string[];
  updated_at_column?: string;
  created_at_column?: string;
  pii_blocked_columns?: string[];
  filter_allowlist_columns?: string[];
  attachment_path_columns?: string[];
  status_mapping_version?: string;
  status_mapping?: Record<string, any>;
}

interface SyncCheckpointSummary {
  id: string;
  schema_name: string;
  table_name: string;
  watermark_ts?: string | null;
  watermark_pk?: string | null;
  overlap_window_seconds?: number;
  last_successful_sync_at?: string | null;
  last_reconciliation_at?: string | null;
  sync_lag_seconds?: number | null;
  active_status?: string;
  consecutive_failures?: number;
  last_error?: string | null;
}

interface SyncRunSummary {
  id: string;
  mode: string;
  status: string;
  rows_scanned: number;
  rows_inserted: number;
  rows_updated: number;
  rows_reembedded: number;
  rows_skipped_unchanged: number;
  rows_marked_deleted: number;
  started_at?: string | null;
  completed_at?: string | null;
  error_detail?: string | null;
}

interface SyncStatusResponse {
  success: boolean;
  kb_id: string;
  checkpoints: SyncCheckpointSummary[];
  recent_runs: SyncRunSummary[];
}

interface SourceTableEntry {
  schema_name: string;
  table_name: string;
  table_type: string;
  column_count: number;
  primary_key_columns: string[];
  columns: Array<{ name: string; data_type: string; is_primary_key: boolean }>;
}

interface DuckDBTableSummary {
  id: string;
  tenant_id: string;
  agent_id: string;
  db_knowledgebase_id: string;
  schema_name: string;
  table_name: string;
  duckdb_table_name: string;
  primary_key_columns: string[];
  column_schema: Array<{
    name: string;
    source_type?: string;
    duckdb_type?: string;
    type?: string;
    nullable?: boolean;
    is_primary_key?: boolean;
  }>;
  row_count: number;
  sync_enabled: boolean;
  sync_status: string;
  last_loaded_at?: string | null;
  last_synced_at?: string | null;
  last_sync_inserted: number;
  last_sync_updated: number;
  last_sync_deleted: number;
  last_error?: string | null;
}

interface DuckDBPreviewPayload {
  id: string;
  agent_id: string;
  schema_name: string;
  table_name: string;
  primary_key_columns: string[];
  column_schema: Array<{
    name: string;
    source_type?: string;
    duckdb_type?: string;
    type?: string;
    nullable?: boolean;
    is_primary_key?: boolean;
  }>;
  columns: Array<{ name: string; type: string; nullable: boolean }>;
  total_rows: number;
  sample_rows: Record<string, any>[];
  limit: number;
  offset: number;
  sync_enabled: boolean;
  sync_status: string;
  last_loaded_at?: string | null;
  last_synced_at?: string | null;
  last_sync_inserted: number;
  last_sync_updated: number;
  last_sync_deleted: number;
  last_error?: string | null;
}

interface TableColumn {
  name: string;
  data_type: string;
  is_primary_key: boolean;
  is_foreign_key?: boolean;
  is_nullable: boolean;
  comment?: string;
}

interface TableSchemaInfo {
  table_name: string;
  table_type: string;
  comment?: string;
  columns: TableColumn[];
  primary_key?: { constrained_columns: string[] };
  foreign_keys?: Array<{
    constrained_columns: string[];
    referred_table: string;
    referred_columns: string[];
  }>;
}

interface SchemaSummary {
  table_count: number;
  column_count: number;
  foreign_key_count: number;
  relationship_count: number;
}

interface SchemaResponse {
  database_name: string;
  database_type: string;
  fingerprint: string;
  introspected_at: string;
  summary: SchemaSummary;
  schemas: Record<string, { schema_name: string; tables: Record<string, TableSchemaInfo> }>;
}

interface PipelineTrace {
  query_id: string;
  database_knowledgebase_id: string;
  schema_version: string;
  user_query: string;
  success: boolean;
  total_latency_ms: number;
  error?: string;
  retrieval: {
    retrieved_tables: string[];
    table_scores: Record<string, number>;
    omitted_tables: string[];
    retrieved_columns: Record<string, string[]>;
    selected_relationships: string[];
    latency_ms: number;
  };
  planning: {
    intent: string;
    tables: string[];
    joins: string[];
    filters: string[];
    aggregations: string[];
    group_by: string[];
    order_by: string[];
    limit?: number;
    latency_ms: number;
  };
  sql_generation: {
    candidate_sql: string;
    parameters: Record<string, any>;
    ast_valid: boolean;
    ast_errors: string[];
    ast_warnings: string[];
    repair_attempts: number;
    latency_ms: number;
  };
  execution: {
    executed: boolean;
    row_count: number;
    truncated: boolean;
    execution_time_ms: number;
    column_count: number;
    error?: string;
  };
  synthesis: {
    answer_type: string;
    deterministic: boolean;
    grounding_status: string;
    verification_status: string;
    repair_attempts: number;
    latency_ms: number;
  };
  masking?: MaskingTrace;
}

interface GroundedAnswer {
  query_id: string;
  database_knowledgebase_id: string;
  schema_version: string;
  answer_text: string;
  answer_type: string;
  grounding_status: string;
  verification_status: string;
  source_columns: string[];
  row_count: number;
  truncated: boolean;
  warnings: string[];
  generation_metadata: Record<string, any>;
  rows: Record<string, any>[];
  columns: string[];
  pipeline_trace?: PipelineTrace;
  visualization?: VisualizationResponse | null;
  execution_time_ms?: number | null;
}

interface DBChatSession {
  id: string;
  db_knowledgebase_id?: string;
  title: string;
  message_count?: number;
  last_message_at?: string;
  created_at?: string;
  updated_at?: string;
}

interface DBChatTurn {
  id: string;
  session_id?: string | null;
  position?: number;
  question: string;
  answer: GroundedAnswer;
  visualization?: VisualizationResponse | null;
  streamEvents?: DatabaseStreamEvent[];
  created_at?: string;
  time?: string;
}

function getTurnAuthHeaders(): Record<string, string> {
  const token = getCookie(AUTH_COOKIE_KEY);
  return {
    "Content-Type": "application/json",
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
  };
}

function parseMarkdownTable(text: string): { columns: string[]; rows: Record<string, any>[] } {
  if (!text) return { columns: [], rows: [] };
  const lines = text
    .trim()
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l.startsWith("|") && l.endsWith("|"));

  if (lines.length < 3) return { columns: [], rows: [] };

  const rawHeaders = lines[0]
    .slice(1, -1)
    .split("|")
    .map((h) => h.trim());

  const isDivider = lines[1]
    .slice(1, -1)
    .split("|")
    .every((cell) => /^[:\s-]+$/.test(cell.trim()));

  if (!isDivider || rawHeaders.length === 0) return { columns: [], rows: [] };

  const columns = rawHeaders;
  const rows: Record<string, any>[] = [];

  for (let i = 2; i < lines.length; i++) {
    const rawCells = lines[i].slice(1, -1).split("|").map((c) => c.trim());
    const rowObj: Record<string, any> = {};
    columns.forEach((col, idx) => {
      const val = idx < rawCells.length ? rawCells[idx] : "";
      const colLower = col.toLowerCase().replace(/\s+/g, "_");
      rowObj[`${colLower}_${idx}`] = val;
      if (rowObj[col] === undefined) {
        rowObj[col] = val;
      }
    });
    rows.push(rowObj);
  }

  return { columns, rows };
}

function formatColumnTitle(raw: string, count: number): string {
  let title = raw
    .replace(/_id_id$/, "_id")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
  if (count > 1) {
    title = `${title} (#${count})`;
  }
  return title;
}

function formatRelativeTime(iso?: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const diffMs = Date.now() - date.getTime();
  const diffMins = Math.floor(diffMs / 60000);
  if (diffMins < 1) return "Just now";
  if (diffMins < 60) return `${diffMins}m ago`;
  const diffHours = Math.floor(diffMins / 60);
  if (diffHours < 24) return `${diffHours}h ago`;
  const diffDays = Math.floor(diffHours / 24);
  if (diffDays === 1) return "Yesterday";
  if (diffDays < 7) return `${diffDays}d ago`;
  return date.toLocaleDateString([], { month: "short", day: "numeric" });
}

function getSessionDateBucket(iso?: string | null): "Today" | "Yesterday" | "Previous 7 Days" | "Older" {
  if (!iso) return "Today";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "Older";
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfYesterday = startOfToday - 86400000;
  const startOf7Days = startOfToday - 7 * 86400000;
  const ts = date.getTime();
  if (ts >= startOfToday) return "Today";
  if (ts >= startOfYesterday) return "Yesterday";
  if (ts >= startOf7Days) return "Previous 7 Days";
  return "Older";
}

function createTurnId(): string {
  return `turn_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
}

function mergeMaskingStageIntoTrace(
  trace: PipelineTrace | undefined,
  stageTrace?: MaskingStageTrace | null
): PipelineTrace | undefined {
  if (!trace || !stageTrace) return trace;
  const existing: MaskingTrace = trace.masking || {
    enabled: false,
    configured_rules: [],
    masked_columns: [],
    masked_value_count: 0,
    mappings: [],
    stages: [],
  };

  const mergedStages = [
    ...(existing.stages || []).filter((s) => s.stage !== stageTrace.stage),
    stageTrace,
  ];
  const mergedColumns = Array.from(
    new Set([...(existing.masked_columns || []), ...(stageTrace.masked_columns || [])])
  );
  const mappingKey = (m: MaskingMappingTrace) =>
    `${m.column}::${m.placeholder}::${m.original_value}`;
  const seenMappings = new Set<string>();
  const mergedMappings: MaskingMappingTrace[] = [];
  for (const m of [...(existing.mappings || []), ...(stageTrace.mappings || [])]) {
    const k = mappingKey(m);
    if (!seenMappings.has(k)) {
      seenMappings.add(k);
      mergedMappings.push(m);
    }
  }

  return {
    ...trace,
    masking: {
      ...existing,
      enabled: Boolean(existing.enabled || stageTrace.applied),
      masked_columns: mergedColumns,
      mappings: mergedMappings,
      masked_value_count: Math.max(existing.masked_value_count || 0, mergedMappings.length),
      stages: mergedStages,
    },
  };
}

interface DatabaseTurnItemProps {
  turn: DBChatTurn;
  userInitials: string;
  selectedKb: DBKnowledgebase | null;
  isVisualizationLoading?: boolean;
  onInspectTrace: (turn: DBChatTurn) => void;
  onOpenDetailModal: (data: { title: string; content: string }) => void;
  onUpdateVisualization: (turnId: string, viz: VisualizationResponse | null) => void;
  onReRunQuery?: (question: string) => void;
}

const DatabaseTurnItem: React.FC<DatabaseTurnItemProps> = ({
  turn,
  userInitials,
  selectedKb,
  isVisualizationLoading = false,
  onInspectTrace,
  onOpenDetailModal,
  onUpdateVisualization,
  onReRunQuery,
}) => {
  const answer = turn.answer;
  const visualization = turn.visualization ?? answer.visualization ?? null;

  const [answerViewMode, setAnswerViewMode] = useState<"formatted" | "chart" | "raw">("raw");
  const [tableFilter, setTableFilter] = useState("");
  const [copiedAnswer, setCopiedAnswer] = useState(false);
  const [copiedQuestion, setCopiedQuestion] = useState(false);
  const [showProcessedPipeline, setShowProcessedPipeline] = useState(false);
  const [expandedCellKeys, setExpandedCellKeys] = useState<Record<string, boolean>>({});
  const [chartSwitching, setChartSwitching] = useState(false);
  const [pendingChartType, setPendingChartType] = useState<ChartType | null>(null);
  const [chartSwitchError, setChartSwitchError] = useState<string | null>(null);

  const effectiveRows = React.useMemo(() => {
    if (answer.rows && answer.rows.length > 0) {
      return answer.rows;
    }
    if (answer.answer_text) {
      return parseMarkdownTable(answer.answer_text).rows;
    }
    return [];
  }, [answer]);

  const effectiveColumns = React.useMemo(() => {
    if (answer.columns && answer.columns.length > 0) {
      return answer.columns;
    }
    if (effectiveRows.length > 0) {
      const parsed = parseMarkdownTable(answer.answer_text || "");
      if (parsed.columns.length > 0) return parsed.columns;
      return Object.keys(effectiveRows[0]);
    }
    return [];
  }, [answer, effectiveRows]);

  const disambiguatedColumns = React.useMemo(() => {
    const rawCols =
      effectiveColumns.length > 0
        ? effectiveColumns
        : effectiveRows.length > 0
        ? Object.keys(effectiveRows[0])
        : [];
    if (rawCols.length === 0) return [];

    const counts: Record<string, number> = {};
    return rawCols.map((col, idx) => {
      counts[col] = (counts[col] || 0) + 1;
      const displayTitle = formatColumnTitle(col, counts[col]);
      const colLower = col.toLowerCase();
      let colWidth = 150;
      let align: "left" | "center" | "right" = "left";

      if (colLower === "id" || colLower.endsWith("_id")) {
        colWidth = 75;
        align = "center";
      } else if (colLower.includes("status") || colLower.includes("rating") || colLower.includes("gender")) {
        colWidth = 110;
        align = "center";
      } else if (colLower.includes("date") || colLower.includes("time") || colLower.includes("dob")) {
        colWidth = 120;
        align = "center";
      } else if (
        colLower.includes("salary") ||
        colLower.includes("amount") ||
        colLower.includes("expense") ||
        colLower.includes("cost") ||
        colLower.includes("budget") ||
        colLower.includes("total")
      ) {
        colWidth = 125;
        align = "right";
      } else if (colLower.includes("email")) {
        colWidth = 190;
      } else if (colLower.includes("phone") || colLower.includes("mobile")) {
        colWidth = 135;
      } else if (
        colLower.includes("address") ||
        colLower.includes("location") ||
        colLower.includes("description") ||
        colLower.includes("notes") ||
        colLower.includes("comment") ||
        colLower.includes("reason")
      ) {
        colWidth = 450;
      } else if (
        colLower.includes("name") ||
        colLower.includes("title") ||
        colLower.includes("department") ||
        colLower.includes("city")
      ) {
        colWidth = 160;
      }

      const fallbackKey = `${colLower.replace(/\s+/g, "_")}_${idx}`;
      const directKey = col;
      const isLongTextCol =
        colLower.includes("description") ||
        colLower.includes("notes") ||
        colLower.includes("comment") ||
        colLower.includes("reason") ||
        colLower.includes("address") ||
        colLower.includes("body");

      return {
        title: displayTitle,
        key: `${col}_${idx}`,
        width: colWidth,
        align,
        ellipsis: !isLongTextCol,
        sorter: (a: any, b: any) => {
          const valA = a[fallbackKey] !== undefined ? a[fallbackKey] : a[directKey] !== undefined ? a[directKey] : "";
          const valB = b[fallbackKey] !== undefined ? b[fallbackKey] : b[directKey] !== undefined ? b[directKey] : "";
          if (typeof valA === "number" && typeof valB === "number") return valA - valB;
          return String(valA ?? "").localeCompare(String(valB ?? ""));
        },
        render: (_: any, record: any) => {
          const val =
            record[fallbackKey] !== undefined ? record[fallbackKey] : record[directKey] !== undefined ? record[directKey] : null;
          if (val === null || val === undefined || val === "" || val === "-") {
            return <span className="text-gray-400 italic text-xs">NULL</span>;
          }
          const strVal = String(val);
          const lower = strVal.toLowerCase();
          if (
            lower === "approved" ||
            lower === "active" ||
            lower === "completed" ||
            lower === "verified" ||
            lower === "present"
          ) {
            return (
              <Tag color="green" style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>
                {strVal.toUpperCase()}
              </Tag>
            );
          }
          if (
            lower === "rejected" ||
            lower === "failed" ||
            lower === "inactive" ||
            lower === "cancelled" ||
            lower === "absent" ||
            lower === "expired"
          ) {
            return (
              <Tag color="red" style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>
                {strVal.toUpperCase()}
              </Tag>
            );
          }
          if (
            lower === "pending" ||
            lower === "in_progress" ||
            lower === "configured" ||
            lower === "half_day" ||
            lower === "new"
          ) {
            return (
              <Tag color="orange" style={{ borderRadius: 4, margin: 0, fontSize: 11 }}>
                {strVal.toUpperCase()}
              </Tag>
            );
          }
          if (lower.includes("@") && lower.includes(".")) {
            return (
              <Tooltip title={strVal}>
                <a href={`mailto:${strVal}`} className="text-teal-400 hover:underline truncate block font-mono text-xs">
                  {strVal}
                </a>
              </Tooltip>
            );
          }

          const cellKey = `${record.key ?? idx}_${col}`;
          const isExpanded = !!expandedCellKeys[cellKey];
          const isLongContent = strVal.length > 45 || strVal.includes("\n");

          if (isLongTextCol || isLongContent) {
            return (
              <div className="text-xs font-sans leading-relaxed text-[var(--app-text)] py-1 group/cell">
                <div
                  className="custom-scrollbar"
                  style={{
                    display: isExpanded ? "block" : "-webkit-box",
                    WebkitLineClamp: isExpanded ? "unset" : isLongTextCol ? 3 : 2,
                    WebkitBoxOrient: "vertical",
                    overflowY: isExpanded ? "auto" : "hidden",
                    textOverflow: isExpanded ? "unset" : "ellipsis",
                    whiteSpace: isExpanded ? "pre-wrap" : "normal",
                    wordBreak: "break-word",
                    lineHeight: "1.55",
                    maxHeight: isExpanded ? "260px" : isLongTextCol ? "4.6em" : "3.2em",
                  }}
                >
                  {strVal}
                </div>
                {isLongContent && (
                  <div className="flex items-center gap-2 mt-1.5 pt-1 border-t border-[var(--app-border)]/40">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        setExpandedCellKeys((prev) => ({ ...prev, [cellKey]: !prev[cellKey] }));
                      }}
                      className="text-[11px] font-medium text-teal-600 dark:text-teal-400 hover:underline flex items-center gap-1 cursor-pointer"
                    >
                      {isExpanded ? "Show Less" : "Expand"}
                    </button>
                    <span className="text-[10px] text-gray-400">•</span>
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        onOpenDetailModal({
                          title: `${displayTitle}: ${record.subject || record.title || record.name || ""}`,
                          content: strVal,
                        });
                      }}
                      className="text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:underline flex items-center gap-1 cursor-pointer"
                    >
                      <EyeOutlined style={{ fontSize: 10 }} />
                      Full Modal
                    </button>
                  </div>
                )}
              </div>
            );
          }

          return (
            <span
              className="text-xs font-sans truncate block cursor-pointer hover:text-teal-500"
              onClick={() => {
                if (strVal.length > 25) {
                  onOpenDetailModal({
                    title: `${displayTitle}: ${record.subject || record.title || record.name || ""}`,
                    content: strVal,
                  });
                }
              }}
              title={strVal.length > 25 ? "Click to view full text" : undefined}
            >
              {strVal}
            </span>
          );
        },
      };
    });
  }, [effectiveColumns, effectiveRows, expandedCellKeys, onOpenDetailModal]);

  const filteredEvidenceRows = React.useMemo(() => {
    if (effectiveRows.length === 0) return [];
    if (!tableFilter.trim()) return effectiveRows;
    const q = tableFilter.toLowerCase();
    return effectiveRows.filter((row: any) =>
      Object.values(row).some((val) => String(val || "").toLowerCase().includes(q))
    );
  }, [effectiveRows, tableFilter]);

  const { parsedCleanHtml, parsedProvHtml, parsedRawProv } = React.useMemo(() => {
    if (!answer.answer_text) return { parsedCleanHtml: "", parsedProvHtml: "", parsedRawProv: "" };
    const markedObj = marked as any;
    const render = (t: string) => {
      try {
        return typeof markedObj === "function" ? markedObj(t) : markedObj.parse(t);
      } catch {
        return t;
      }
    };
    let txt = answer.answer_text;
    const provMarkerRegex = /(?:###?\s*📋?\s*Data Source & Provenance|📋\s*Data Source & Provenance)/i;
    const match = txt.match(provMarkerRegex);
    let prov = "";
    if (match && match.index !== undefined) {
      prov = txt.slice(match.index).trim();
      txt = txt.slice(0, match.index).trim();
    }
    return {
      parsedCleanHtml: render(txt),
      parsedProvHtml: render(prov),
      parsedRawProv: prov,
    };
  }, [answer.answer_text]);

  const { provenanceHtml, rawProvenanceText, summaryMarkdownHtml } = React.useMemo(() => {
    if (!answer.answer_text) {
      return { provenanceHtml: "", rawProvenanceText: "", summaryMarkdownHtml: "" };
    }
    const markedObj = marked as any;
    const renderMd = (txt: string) => {
      if (!txt.trim()) return "";
      try {
        return typeof markedObj === "function" ? markedObj(txt) : markedObj.parse(txt);
      } catch {
        return txt;
      }
    };

    const text = answer.answer_text;
    const lines = text.split("\n");
    let tableStart = -1;
    let tableEnd = -1;

    for (let i = 0; i < lines.length; i++) {
      const trimmed = lines[i].trim();
      if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
        if (tableStart === -1) tableStart = i;
        tableEnd = i;
      }
    }

    let intro = tableStart === -1 ? text.trim() : lines.slice(0, tableStart).join("\n").trim();
    let summary = tableStart === -1 ? "" : lines.slice(tableEnd + 1).join("\n").trim();

    let provText = "";
    const provMarkerRegex = /(?:###?\s*📋?\s*Data Source & Provenance|📋\s*Data Source & Provenance)/i;
    const matchIntro = intro.match(provMarkerRegex);
    const matchSummary = summary.match(provMarkerRegex);

    if (matchIntro && matchIntro.index !== undefined) {
      provText = intro.slice(matchIntro.index).trim();
      intro = intro.slice(0, matchIntro.index).trim();
    } else if (matchSummary && matchSummary.index !== undefined) {
      provText = summary.slice(matchSummary.index).trim();
      summary = summary.slice(0, matchSummary.index).trim();
    }

    return {
      provenanceHtml: renderMd(provText),
      rawProvenanceText: provText,
      summaryMarkdownHtml: renderMd(summary),
    };
  }, [answer.answer_text]);

  const isTabularAnswer = React.useMemo(() => {
    const text = (answer.answer_text || "").trim();
    return effectiveRows.length > 0 || (text.startsWith("|") && text.includes("---"));
  }, [answer.answer_text, effectiveRows]);

  const hasChartView = Boolean(
    visualization && (visualization.status === "ready" || visualization.visualization_kind === "KPI")
  );
  const effectiveAnswerViewMode: "formatted" | "chart" | "raw" =
    answerViewMode === "chart" && !hasChartView
      ? effectiveRows.length > 0
        ? "formatted"
        : "raw"
      : answerViewMode;

  const executionTimeMs =
    answer.pipeline_trace?.execution?.execution_time_ms ??
    answer.execution_time_ms ??
    answer.generation_metadata?.execution_time_ms ??
    answer.generation_metadata?.latency_ms ??
    null;

  const hasStreamEvents = Boolean(turn.streamEvents && turn.streamEvents.length > 0);
  const hasProvenance = Boolean(
    parsedRawProv ||
      rawProvenanceText ||
      selectedKb ||
      (answer.source_columns && answer.source_columns.length > 0) ||
      answer.generation_metadata?.sql
  );

  const handleExportCSV = () => {
    if (effectiveRows.length === 0) {
      toast.error("No tabular records available to export.");
      return;
    }

    const cols = effectiveColumns.length > 0 ? effectiveColumns : Object.keys(effectiveRows[0]);
    const headerRow = cols.map((c) => `"${c.replace(/"/g, '""')}"`).join(",");
    const dataRows = effectiveRows.map((r: any) =>
      cols
        .map((c: string, idx: number) => {
          const colLower = c.toLowerCase().replace(/\s+/g, "_");
          const fallbackKey = `${colLower}_${idx}`;
          const val = r[c] !== undefined ? r[c] : r[fallbackKey] !== undefined ? r[fallbackKey] : "";
          if (val === null || val === undefined) return '""';
          return `"${String(val).replace(/"/g, '""')}"`;
        })
        .join(",")
    );

    const csvContent = "\uFEFF" + [headerRow, ...dataRows].join("\n");
    const blob = new Blob([csvContent], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `query_result_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "_")}.csv`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    toast.success(`Exported ${effectiveRows.length} records as CSV.`);
  };

  const handleCopyAnswer = () => {
    navigator.clipboard.writeText(answer.answer_text || "");
    setCopiedAnswer(true);
    toast.success("Answer copied to clipboard!");
    setTimeout(() => setCopiedAnswer(false), 2000);
  };

  const handleCopyQuestion = () => {
    navigator.clipboard.writeText(turn.question || "");
    setCopiedQuestion(true);
    toast.success("Question copied to clipboard!");
    setTimeout(() => setCopiedQuestion(false), 2000);
  };

  const handleSwitchChartType = async (chartType: ChartType) => {
    if (chartSwitching || !selectedKb || !visualization?.visualization_result_id) {
      return;
    }

    setChartSwitching(true);
    setPendingChartType(chartType);
    setChartSwitchError(null);

    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/visualization/switch`, {
        method: "POST",
        headers: getTurnAuthHeaders(),
        body: JSON.stringify({
          resultId: visualization.visualization_result_id,
          chartType,
        }),
      });

      const data = await res.json().catch(() => null);
      if (!res.ok) {
        const errMsg =
          data?.detail ||
          (res.status === 404
            ? "Chart switching session expired. Re-run the query to switch chart types."
            : res.status === 503
            ? "Chart cache is temporarily unavailable. Please try again later."
            : "Failed to switch chart type.");
        setChartSwitchError(errMsg);
        if (res.status === 404) {
          onUpdateVisualization(turn.id, visualization ? { ...visualization, visualization_result_id: null } : null);
        }
        toast.error(errMsg);
        return;
      }

      onUpdateVisualization(turn.id, data as VisualizationResponse);
    } catch {
      const msg = "Network error while switching chart type.";
      setChartSwitchError(msg);
      toast.error(msg);
    } finally {
      setChartSwitching(false);
      setPendingChartType(null);
    }
  };

  const renderSourcePopover = (extraClassName = "") => {
    if (!hasProvenance) return null;
    const provContentHtml = provenanceHtml || parsedProvHtml;
    const hasMarkdownProv = Boolean(rawProvenanceText || parsedRawProv);

    return (
      <Popover
        trigger="click"
        placement="bottomLeft"
        overlayClassName="source-provenance-popover"
        content={
          <div style={{ maxWidth: 460, maxHeight: 360, overflowY: "auto" }} className="p-1">
            <div className="flex items-center justify-between pb-2 mb-2 border-b border-gray-200 dark:border-gray-700">
              <span className="font-semibold text-xs text-teal-600 dark:text-teal-400 flex items-center gap-1.5">
                <DatabaseOutlined /> Data Source &amp; Provenance
              </span>
            </div>
            {hasMarkdownProv ? (
              <div
                className="grounded-markdown-container text-xs text-[var(--app-text)] font-sans leading-relaxed"
                dangerouslySetInnerHTML={{ __html: provContentHtml }}
              />
            ) : (
              <div className="text-xs text-[var(--app-text)] space-y-2">
                {selectedKb && (
                  <div>
                    <span className="font-semibold">Database:</span> {selectedKb.name} ({selectedKb.database_type})
                  </div>
                )}
                {answer.source_columns && answer.source_columns.length > 0 && (
                  <div>
                    <span className="font-semibold">Columns:</span> {answer.source_columns.join(", ")}
                  </div>
                )}
                {answer.generation_metadata?.sql && (
                  <div>
                    <span className="font-semibold">SQL:</span>
                    <pre className="mt-1 p-2 rounded bg-slate-100 dark:bg-slate-800 text-[11px] overflow-x-auto whitespace-pre-wrap">
                      {String(answer.generation_metadata.sql)}
                    </pre>
                  </div>
                )}
              </div>
            )}
          </div>
        }
      >
        <button
          type="button"
          className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full border text-xs font-medium cursor-pointer transition-all shadow-sm align-middle ${extraClassName}`}
          style={{
            backgroundColor: "var(--app-surface, #ffffff)",
            borderColor: "var(--app-border, #cbd5e1)",
            color: "var(--app-text, #334155)",
          }}
          title="Click to view Data Source & Provenance"
        >
          <span
            style={{
              width: 14,
              height: 14,
              borderRadius: "50%",
              backgroundColor: "#0d9488",
              color: "#ffffff",
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              fontSize: 8,
              fontWeight: 700,
            }}
          >
            <DatabaseOutlined style={{ fontSize: 7 }} />
          </span>
          <span>Source</span>
          <DownOutlined style={{ fontSize: 9, opacity: 0.7 }} />
        </button>
      </Popover>
    );
  };

  return (
    <div className="flex flex-col gap-4">
      {/* User Message Bubble (Always visible for every turn) */}
      <div className="flex items-start justify-end gap-2.5 group/usermsg">
        <div className="flex flex-col items-end gap-1 max-w-2xl min-w-0">
          <div className="flex items-center gap-2 px-1">
            {turn.time && <span className="text-[11px] text-slate-400">{turn.time}</span>}
          </div>
          <div className="bg-teal-600 text-white px-4 py-2.5 rounded-2xl rounded-tr-sm text-sm font-medium shadow-sm break-words whitespace-pre-wrap">
            {turn.question}
          </div>
          <div className="flex items-center gap-1 opacity-0 group-hover/usermsg:opacity-100 transition-opacity px-1">
            <Tooltip title={copiedQuestion ? "Copied!" : "Copy question"}>
              <button
                type="button"
                onClick={handleCopyQuestion}
                className="text-[11px] text-slate-400 hover:text-slate-700 px-1.5 py-0.5 rounded hover:bg-slate-100 cursor-pointer flex items-center gap-1"
              >
                <CopyOutlined style={{ fontSize: 11 }} />
                <span>{copiedQuestion ? "Copied" : "Copy"}</span>
              </button>
            </Tooltip>
            {onReRunQuery && (
              <Tooltip title="Re-run this question">
                <button
                  type="button"
                  onClick={() => onReRunQuery(turn.question)}
                  className="text-[11px] text-slate-400 hover:text-teal-700 px-1.5 py-0.5 rounded hover:bg-teal-50 cursor-pointer flex items-center gap-1"
                >
                  <SyncOutlined style={{ fontSize: 11 }} />
                  <span>Re-run</span>
                </button>
              </Tooltip>
            )}
          </div>
        </div>
        <div
          className="w-8 h-8 rounded-full bg-gradient-to-br from-[#0fb5a1] to-[#0a8576] text-white font-bold text-xs flex items-center justify-center shrink-0 mt-4 shadow-sm"
          title={userInitials}
        >
          {userInitials}
        </div>
      </div>

      {/* Collapsible Pipeline Steps (only when live stream events exist for this turn and user toggled ✓ Processed) */}
      {hasStreamEvents && showProcessedPipeline && (
        <div className="pl-10">
          <DatabasePipelineProgress
            forceShow={true}
            events={turn.streamEvents!}
            isStreaming={false}
            onCancel={() => {}}
          />
        </div>
      )}

      {/* Assistant Result Card */}
      <div className="flex items-start gap-2.5">
        <div className="w-8 h-8 rounded-full bg-teal-50 border border-teal-200 text-teal-700 font-bold text-xs flex items-center justify-center shrink-0 mt-4">
          G
        </div>
        <div className="flex-1 min-w-0 flex flex-col gap-1">
          {(turn.time || executionTimeMs !== null) && (
            <div className="px-1 flex items-center gap-1.5 text-[11px] text-slate-400">
              {turn.time && <span>{turn.time}</span>}
              {turn.time && executionTimeMs !== null && <span>•</span>}
              {executionTimeMs !== null && <span>Answered in {(Number(executionTimeMs) / 1000).toFixed(2)}s</span>}
            </div>
          )}

          <Card
            style={{
              background: "var(--app-surface)",
              borderColor: "var(--app-border)",
              borderRadius: 16,
              boxShadow: "0 4px 20px rgba(0, 0, 0, 0.05)",
            }}
            styles={{ body: { padding: 20 } }}
          >
            {/* Executive Header: Status Badges & Action Toolbar */}
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-[var(--app-border)] pb-3.5">
              <div className="flex flex-wrap items-center gap-2">
                <Tag
                  color={(answer.grounding_status || "VERIFIED").includes("VERIFIED") ? "green" : "cyan"}
                  icon={<CheckCircleOutlined />}
                  style={{ padding: "3px 8px", borderRadius: 10, fontWeight: 600 }}
                >
                  {(answer.grounding_status || "VERIFIED").replace("GroundingStatus.", "").replace("_", " ")}
                </Tag>
                {(answer.row_count !== undefined || effectiveRows.length > 0) && (
                  <Tag color="geekblue" style={{ padding: "3px 8px", borderRadius: 10 }}>
                    {answer.row_count ?? effectiveRows.length}{" "}
                    {(answer.row_count ?? effectiveRows.length) === 1 ? "Record" : "Records"}
                  </Tag>
                )}
                {executionTimeMs !== null && executionTimeMs !== undefined && (
                  <Tag color="default" style={{ padding: "3px 8px", borderRadius: 10 }}>
                    ⚡ {Number(executionTimeMs).toFixed(1)} ms
                  </Tag>
                )}
              </div>

              <div className="shrink-0 flex items-center gap-2 flex-wrap">
                {hasStreamEvents && (
                  <Tooltip title="Click to show or hide pipeline steps">
                    <Button
                      size="small"
                      onClick={() => setShowProcessedPipeline((prev) => !prev)}
                      style={{
                        borderRadius: 6,
                        fontWeight: 600,
                        color: showProcessedPipeline ? "#ffffff" : "#0f766e",
                        borderColor: "#0d9488",
                        backgroundColor: showProcessedPipeline ? "#0d9488" : "#f0fdfa",
                      }}
                    >
                      ✓ Processed
                    </Button>
                  </Tooltip>
                )}
                <Tooltip title="Copy full response text to clipboard">
                  <Button icon={<CopyOutlined />} onClick={handleCopyAnswer} size="small">
                    {copiedAnswer ? "Copied!" : "Copy Answer"}
                  </Button>
                </Tooltip>
                {effectiveRows.length > 0 && (
                  <Tooltip title="Export records as CSV spreadsheet">
                    <Button icon={<DownloadOutlined />} onClick={handleExportCSV} size="small">
                      Export CSV
                    </Button>
                  </Tooltip>
                )}
                <Button icon={<EyeOutlined />} onClick={() => onInspectTrace(turn)} size="small">
                  Inspect Trace
                </Button>
              </div>
            </div>

            {/* Query Execution Notices */}
            {answer.warnings && answer.warnings.length > 0 && (
              <div className="mt-4">
                <Alert
                  type="warning"
                  showIcon
                  title="Query Execution Notices"
                  description={
                    <ul className="list-disc pl-4 text-xs mt-1">
                      {answer.warnings.map((w, i) => (
                        <li key={i}>{w}</li>
                      ))}
                    </ul>
                  }
                />
              </div>
            )}

            {/* Main Content Area */}
            {(isTabularAnswer && effectiveRows.length > 0) || hasChartView || isVisualizationLoading ? (
              <div className="mt-4">
                <div className="flex flex-col md:flex-row md:items-center justify-between gap-3 mb-3">
                  <div className="flex items-center gap-2">
                    <Text strong style={{ fontSize: 15, color: "var(--app-text)" }}>
                      Relational Result Set ({answer.row_count ?? effectiveRows.length}{" "}
                      {(answer.row_count ?? effectiveRows.length) === 1 ? "Record" : "Records"})
                    </Text>
                    {answer.truncated && <Tag color="orange">Truncated to Safe Limit</Tag>}
                  </div>

                  <div className="flex flex-wrap items-center gap-3">
                    {effectiveAnswerViewMode === "formatted" && effectiveRows.length > 0 && (
                      <Input
                        size="small"
                        prefix={<SearchOutlined style={{ color: "#8c8c8c" }} />}
                        placeholder="Filter records..."
                        value={tableFilter}
                        onChange={(e) => setTableFilter(e.target.value)}
                        allowClear
                        style={{ width: 220 }}
                      />
                    )}
                    <Radio.Group
                      size="small"
                      value={effectiveAnswerViewMode}
                      onChange={(e) => setAnswerViewMode(e.target.value)}
                    >
                      {effectiveRows.length > 0 && <Radio.Button value="formatted">Table View</Radio.Button>}
                      {hasChartView ? (
                        <Radio.Button value="chart">
                          <span className="inline-flex items-center gap-1">
                            <BarChartOutlined /> Chart View
                          </span>
                        </Radio.Button>
                      ) : isVisualizationLoading ? (
                        <Radio.Button value="chart" disabled title="Preparing chart visualization...">
                          <span className="inline-flex items-center gap-1.5 text-teal-600">
                            <LoadingOutlined spin /> Chart View
                          </span>
                        </Radio.Button>
                      ) : null}
                      <Radio.Button value="raw">
                        <span className="inline-flex items-center">Raw Markdown</span>
                      </Radio.Button>
                    </Radio.Group>
                  </div>
                </div>

                {effectiveAnswerViewMode === "formatted" ? (
                  <div className="space-y-4">
                    <div className="w-full overflow-hidden rounded-xl border border-[var(--app-border)] bg-[var(--app-surface)]">
                      <Table
                        className="database-evidence-table"
                        size="small"
                        bordered
                        dataSource={filteredEvidenceRows.map((r, i) => ({ ...r, key: i }))}
                        columns={disambiguatedColumns}
                        pagination={{
                          defaultPageSize: 10,
                          pageSizeOptions: ["10", "25", "50", "100"],
                          showSizeChanger: true,
                          showTotal: (total, range) => `Showing ${range[0]}-${range[1]} of ${total} records`,
                        }}
                        scroll={{ x: "max-content", y: 460 }}
                        style={{ background: "var(--app-surface)" }}
                      />
                    </div>
                    {summaryMarkdownHtml && (
                      <div className="p-4 rounded-xl bg-[var(--app-surface-muted)] border border-[var(--app-border)] text-sm text-[var(--app-text)] mt-3">
                        <div
                          className="grounded-markdown-container"
                          dangerouslySetInnerHTML={{ __html: summaryMarkdownHtml }}
                        />
                      </div>
                    )}
                    {hasProvenance && <div className="mt-2">{renderSourcePopover()}</div>}
                  </div>
                ) : effectiveAnswerViewMode === "chart" ? (
                  <div>
                    <DatabaseChartView
                      visualization={visualization}
                      switching={chartSwitching}
                      pendingChartType={pendingChartType}
                      switchError={chartSwitchError}
                      onDismissSwitchError={() => setChartSwitchError(null)}
                      onSwitchChartType={handleSwitchChartType}
                    />
                    {hasProvenance && <div className="mt-3">{renderSourcePopover()}</div>}
                  </div>
                ) : (
                  <div>
                    <div
                      className="text-sm text-slate-700 whitespace-pre-wrap leading-relaxed"
                      dangerouslySetInnerHTML={{
                        __html: (answer.answer_text || "")
                          .replace(/###\s*📋\s*Data Source & Provenance[\s\S]*$/i, "")
                          .trim()
                          .replace(/&/g, "&amp;")
                          .replace(/</g, "&lt;")
                          .replace(/>/g, "&gt;")
                          .replace(/^### (.*)$/gm, '<strong class="block text-slate-900 mt-3 mb-1">$1</strong>')
                          .replace(/\*\*(.*?)\*\*/g, '<strong class="text-slate-900">$1</strong>')
                          .replace(
                            /`([^`]+)`/g,
                            '<code class="px-1.5 py-0.5 rounded bg-slate-100 text-teal-800 text-xs">$1</code>'
                          ),
                      }}
                    />
                    {hasProvenance && <div className="mt-3">{renderSourcePopover()}</div>}
                  </div>
                )}
              </div>
            ) : (
              <div className="mt-4 p-5 rounded-xl bg-[var(--app-surface-muted)] border border-[var(--app-border)] overflow-x-auto max-w-full custom-scrollbar">
                <div
                  className="grounded-markdown-container max-w-full inline"
                  dangerouslySetInnerHTML={{ __html: parsedCleanHtml }}
                />
                {renderSourcePopover("ml-2")}
              </div>
            )}
          </Card>
        </div>
      </div>
    </div>
  );
};

interface DatabaseChatSidebarProps {
  groupedChatSessions: Array<{
    bucket: "Today" | "Yesterday" | "Previous 7 Days" | "Older";
    items: DBChatSession[];
  }>;
  totalSessionsCount: number;
  activeChatSessionId: string | null;
  editingSessionId: string | null;
  editingSessionTitle: string;
  renamingSessionId: string | null;
  onStartNewChat: () => void;
  onLoadSession: (sessionId: string) => void;
  onStartRename: (session: DBChatSession) => void;
  onChangeEditingTitle: (title: string) => void;
  onSubmitRename: (sessionId: string, title: string) => void;
  onCancelRename: () => void;
  onDeleteSession: (e: React.MouseEvent, sessionId: string) => void;
}

const DatabaseChatSidebar: React.FC<DatabaseChatSidebarProps> = ({
  groupedChatSessions,
  totalSessionsCount,
  activeChatSessionId,
  editingSessionId,
  editingSessionTitle,
  renamingSessionId,
  onStartNewChat,
  onLoadSession,
  onStartRename,
  onChangeEditingTitle,
  onSubmitRename,
  onCancelRename,
  onDeleteSession,
}) => (
  <div className="w-full h-full flex flex-col bg-white overflow-hidden p-3.5">
    <button
      type="button"
      onClick={onStartNewChat}
      style={{
        width: "100%",
        padding: "10px 14px",
        borderRadius: 10,
        border: "1px solid #0d9488",
        background: "#ecfdf5",
        color: "#0f766e",
        fontSize: 13,
        fontWeight: 600,
        cursor: "pointer",
        textAlign: "left",
        marginBottom: 14,
        display: "flex",
        alignItems: "center",
        gap: 8,
      }}
      className="hover:bg-teal-100 transition-colors shrink-0"
    >
      <EditOutlined />
      <span>+ New Query</span>
    </button>

    <div className="px-2 py-1.5 flex items-center justify-between shrink-0">
      <span className="text-[10px] font-extrabold uppercase tracking-widest text-slate-400">
        Chats
      </span>
      <span className="text-[10px] font-bold px-1.5 py-0.5 rounded bg-slate-100 text-slate-500">
        {totalSessionsCount} {totalSessionsCount === 1 ? "session" : "sessions"}
      </span>
    </div>

    <div className="flex-1 overflow-y-auto flex flex-col gap-3 pr-1 custom-scrollbar">
      {totalSessionsCount === 0 ? (
        <div className="py-10 text-center">
          <div className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
            No saved chats yet
          </div>
          <div className="text-[11px] text-slate-400 mt-1">
            Ask a question to start a session.
          </div>
        </div>
      ) : (
        groupedChatSessions.map(({ bucket, items }) => (
          <div key={bucket} className="flex flex-col gap-1">
            <div className="px-2 pt-1 pb-0.5 text-[10px] font-bold uppercase tracking-wider text-slate-400">
              {bucket}
            </div>
            {items.map((sess) => {
              const isActive = activeChatSessionId === sess.id;
              const isEditing = editingSessionId === sess.id;
              const relTime = formatRelativeTime(
                sess.last_message_at || sess.updated_at || sess.created_at
              );
              const msgCount = sess.message_count ?? 0;

              return (
                <div
                  key={sess.id}
                  onClick={() => {
                    if (!isEditing) {
                      onLoadSession(sess.id);
                    }
                  }}
                  style={{
                    padding: "8px 10px",
                    borderRadius: 10,
                    border: isActive ? "1px solid #99f6e4" : "1px solid transparent",
                    background: isActive ? "#f0fdfa" : "transparent",
                    cursor: isEditing ? "default" : "pointer",
                  }}
                  className="hover:bg-slate-50 transition-colors group flex items-center justify-between gap-2"
                >
                  <div className="flex items-start gap-2 min-w-0 flex-1">
                    <MessageOutlined
                      style={{
                        fontSize: 13,
                        marginTop: 3,
                        color: isActive ? "#0d9488" : "#94a3b8",
                        flexShrink: 0,
                      }}
                    />
                    <div className="min-w-0 flex-1">
                      {isEditing ? (
                        <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
                          <Input
                            size="small"
                            autoFocus
                            value={editingSessionTitle}
                            onChange={(e) => onChangeEditingTitle(e.target.value)}
                            onPressEnter={() => onSubmitRename(sess.id, editingSessionTitle)}
                            onKeyDown={(e) => {
                              if (e.key === "Escape") {
                                onCancelRename();
                              }
                            }}
                            onBlur={() => onSubmitRename(sess.id, editingSessionTitle)}
                            style={{ fontSize: 12 }}
                          />
                        </div>
                      ) : (
                        <>
                          <div
                            className={`text-xs truncate ${
                              isActive ? "font-bold text-teal-900" : "font-medium text-slate-700"
                            }`}
                            title={sess.title}
                          >
                            {sess.title || "New Query"}
                          </div>
                          <div className="flex items-center gap-1.5 text-[10px] text-slate-400 mt-0.5">
                            <span>
                              {msgCount} {msgCount === 1 ? "turn" : "turns"}
                            </span>
                            {relTime && (
                              <>
                                <span>•</span>
                                <span>{relTime}</span>
                              </>
                            )}
                          </div>
                        </>
                      )}
                    </div>
                  </div>

                  {!isEditing && (
                    <div className="flex items-center gap-0.5 shrink-0 opacity-0 group-hover:opacity-100 transition-opacity">
                      <Tooltip title="Rename session">
                        <button
                          type="button"
                          disabled={renamingSessionId === sess.id}
                          onClick={(e) => {
                            e.stopPropagation();
                            onStartRename(sess);
                          }}
                          className="p-1 rounded text-slate-400 hover:text-teal-600 hover:bg-teal-50 cursor-pointer border-0 bg-transparent"
                        >
                          <EditOutlined style={{ fontSize: 11 }} />
                        </button>
                      </Tooltip>
                      <Tooltip title="Delete session">
                        <button
                          type="button"
                          onClick={(e) => onDeleteSession(e, sess.id)}
                          className="p-1 rounded text-slate-400 hover:text-red-500 hover:bg-red-50 cursor-pointer border-0 bg-transparent"
                        >
                          <DeleteOutlined style={{ fontSize: 11 }} />
                        </button>
                      </Tooltip>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        ))
      )}
    </div>
  </div>
);

interface OperationalMetrics {
  counts: {
    total_queries: number;
    successful_queries: number;
    failed_queries: number;
    security_rejections: number;
    execution_failures: number;
    timeouts: number;
    grounding_failures: number;
    fallback_count: number;
    llm_usage: number;
    llm_repairs: number;
    result_truncations: number;
  };
  rates: {
    query_success_rate: number;
    query_failure_rate: number;
    security_rejection_rate: number;
    execution_success_rate: number;
    grounding_success_rate: number;
    fallback_rate: number;
    llm_usage_rate: number;
    llm_repair_rate: number;
    result_truncation_rate: number;
    timeout_rate: number;
  };
  latencies_ms: {
    total: { p50: number; p95: number; p99: number; avg: number };
    database_execution: { p50: number; p95: number; p99: number; avg: number };
    llm: { p50: number; p95: number; p99: number; avg: number };
  };
}

interface DBHealthStatus {
  status: string;
  database_connectivity: boolean;
  database_ping_ms: number;
  read_only_enforced: boolean;
  schema_version: string;
  schema_freshness_status: string;
  metrics_summary: any;
  error?: string;
}

interface AuditLogEntry {
  id: string;
  query_id: string;
  request_id?: string;
  schema_version?: string;
  request_timestamp: string;
  sanitized_user_query: string;
  final_status: string;
  total_latency_ms: number;
  retrieval_latency_ms: number;
  planning_latency_ms: number;
  sql_generation_latency_ms: number;
  validation_latency_ms: number;
  database_execution_latency_ms: number;
  result_normalization_latency_ms: number;
  answer_synthesis_latency_ms: number;
  grounding_verification_latency_ms: number;
  row_count: number;
  truncated: boolean;
  column_count: number;
  answer_type: string;
  llm_used: boolean;
  repair_attempts: number;
  ast_valid: boolean;
  grounding_status: string;
  verification_status: string;
  fallback_used: boolean;
  error_type?: string;
  sanitized_error?: string;
  audit_metadata?: any;
}

interface PipelineProgressState {
  is_active: boolean;
  progress_percent: number;
  current_stage?: string;
  current_stage_label?: string;
  status: string;
  error?: string | null;
}

export default function DatabaseKnowledgePage() {
  const [kbList, setKbList] = useState<DBKnowledgebase[]>([]);
  const [loading, setLoading] = useState(false);
  const pathname = usePathname();
  const router = useRouter();
  const { data: session } = useSession();
  const [userName, setUserName] = useState("User");

  useEffect(() => {
    const storedName = typeof window !== "undefined" ? localStorage.getItem("userName") : null;
    if (storedName) {
      setUserName(storedName);
    } else if (session?.user?.name) {
      setUserName(session.user.name);
    }
  }, [session]);
  const [selectedKb, setSelectedKb] = useState<DBKnowledgebase | null>(null);
  const [workspaceOpen, setWorkspaceOpen] = useState<boolean>(() => Boolean(pathname?.endsWith("/chat")));
  const [recentQueries, setRecentQueries] = useState<string[]>([]);
  const [chatTurns, setChatTurns] = useState<DBChatTurn[]>([]);
  const [activePendingQuery, setActivePendingQuery] = useState<string | null>(null);
  const [activeTraceTurn, setActiveTraceTurn] = useState<DBChatTurn | null>(null);
  const [chatSessions, setChatSessions] = useState<DBChatSession[]>([]);
  const [activeChatSessionId, setActiveChatSessionId] = useState<string | null>(null);
  const [sessionLoading, setSessionLoading] = useState(false);
  const [desktopSidebarOpen, setDesktopSidebarOpen] = useState(true);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [editingSessionId, setEditingSessionId] = useState<string | null>(null);
  const [editingSessionTitle, setEditingSessionTitle] = useState("");
  const [renamingSessionId, setRenamingSessionId] = useState<string | null>(null);

  // Query Agent State (declared above session lifecycle callbacks)
  const [userQuery, setUserQuery] = useState("");
  const [queryLoading, setQueryLoading] = useState(false);
  const [isChartEnabled, setIsChartEnabled] = useState<boolean>(true);
  const [rowLimitMode, setRowLimitMode] = useState<"custom" | "ALL">("custom");
  const [rowLimitValue, setRowLimitValue] = useState<string>("50");
  const [visualizationLoading, setVisualizationLoading] = useState<boolean>(false);
  const [detailModalData, setDetailModalData] = useState<{ title: string; content: string } | null>(null);
  const [observabilityOpen, setObservabilityOpen] = useState(false);
  const [streamEvents, setStreamEvents] = useState<DatabaseStreamEvent[]>([]);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [isCancelled, setIsCancelled] = useState<boolean>(false);
  const [disambiguationData, setDisambiguationData] = useState<{
    message: string;
    options: any[];
    entity_type?: string;
    candidate_tables?: any[];
    all_tables?: string[];
    table_aliases?: Record<string, string[]>;
    matched_term?: string;
    disambiguation_context?: { original_term?: string; table?: string; column?: string };
  } | null>(null);
  const [selectedTablesForExecution, setSelectedTablesForExecution] = useState<string[]>([]);
  const [activeSelectedTables, setActiveSelectedTables] = useState<string[]>([]);
  const [activeExecutionStrategy, setActiveExecutionStrategy] = useState<"separate" | "union" | undefined>(undefined);
  const [activeResolvedEntities, setActiveResolvedEntities] = useState<any[]>([]);
  const [multiTableStrategy, setMultiTableStrategy] = useState<"separate" | "union">("separate");
  const [tableSearchFilter, setTableSearchFilter] = useState<string>("");
  const [allDbTablesList, setAllDbTablesList] = useState<string[]>([]);

  interface RephraseOption {
    id: number;
    title: string;
    tag: string;
    rephrased_query: string;
    description: string;
  }
  const [rephraseOptions, setRephraseOptions] = useState<RephraseOption[]>([]);
  const [rephraseLoading, setRephraseLoading] = useState<boolean>(false);
  const [selectedOptionId, setSelectedOptionId] = useState<number | null>(null);
  const [editableRephrasedQuery, setEditableRephrasedQuery] = useState<string>("");
  const [rephrasePanelOpen, setRephrasePanelOpen] = useState<boolean>(false);
  const [isRephraseEnabled, setIsRephraseEnabled] = useState<boolean>(false);
  const [inspectedTrace, setInspectedTrace] = useState<any>(null);

  const activeChatSessionIdRef = useRef<string | null>(null);
  const abortControllerRef = useRef<AbortController | null>(null);
  const activeRunTurnIdRef = useRef<string | null>(null);
  const pendingVizRef = useRef<VisualizationResponse | null>(null);
  const activeStreamEventsRef = useRef<DatabaseStreamEvent[]>([]);
  const pendingSessionSaveRef = useRef<Promise<void> | null>(null);
  const workspaceEpochRef = useRef<number>(0);
  const bottomRef = useRef<HTMLDivElement>(null);
  const chatScrollContainerRef = useRef<HTMLDivElement | null>(null);
  const isAtBottomRef = useRef<boolean>(true);

  const userInitials = React.useMemo(() => {
    const trimmed = (userName || "User").trim();
    if (!trimmed) return "U";
    return trimmed
      .split(/\s+/)
      .map((n) => n[0])
      .join("")
      .toUpperCase()
      .slice(0, 2);
  }, [userName]);

  const handleChatScroll = () => {
    if (!chatScrollContainerRef.current) return;
    const { scrollTop, scrollHeight, clientHeight } = chatScrollContainerRef.current;
    isAtBottomRef.current = scrollHeight - scrollTop - clientHeight <= 120;
  };

  useEffect(() => {
    activeChatSessionIdRef.current = activeChatSessionId;
  }, [activeChatSessionId]);

  const fetchChatSessions = useCallback(async (kbId: string) => {
    try {
      const token = getCookie(AUTH_COOKIE_KEY);
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/chat-sessions?limit=50&offset=0`, {
        headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}) },
      });
      if (!res.ok) return;
      const data = await res.json();
      if (data?.success && Array.isArray(data.sessions)) {
        setChatSessions(data.sessions);
      }
    } catch {
      // Ignore transient chat history fetch errors
    }
  }, []);

  const resetActiveChatWorkspace = useCallback(() => {
    workspaceEpochRef.current += 1;
    pendingSessionSaveRef.current = null;
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    activeRunTurnIdRef.current = null;
    pendingVizRef.current = null;
    activeStreamEventsRef.current = [];
    setActiveChatSessionId(null);
    activeChatSessionIdRef.current = null;
    setChatTurns([]);
    setRecentQueries([]);
    setUserQuery("");
    setActivePendingQuery(null);
    setQueryLoading(false);
    setVisualizationLoading(false);
    setStreamEvents([]);
    setStreamError(null);
    setIsCancelled(false);
    setDisambiguationData(null);
    setActiveTraceTurn(null);
    setInspectedTrace(null);
    setObservabilityOpen(false);
    setRephrasePanelOpen(false);
    setRephraseOptions([]);
    setSelectedTablesForExecution([]);
    setActiveSelectedTables([]);
    setActiveExecutionStrategy(undefined);
    setActiveResolvedEntities([]);
    setTableSearchFilter("");
    setEditingSessionId(null);
    setEditingSessionTitle("");
    isAtBottomRef.current = true;
  }, []);

  useEffect(() => {
    resetActiveChatWorkspace();
    if (selectedKb?.id) {
      fetchChatSessions(selectedKb.id);
    } else {
      setChatSessions([]);
    }
  }, [selectedKb?.id, fetchChatSessions, resetActiveChatWorkspace]);

  const handleStartNewChat = () => {
    resetActiveChatWorkspace();
    setMobileSidebarOpen(false);
  };

  const handleLoadChatSession = async (sessionId: string) => {
    if (!selectedKb?.id) return;
    workspaceEpochRef.current += 1;
    pendingSessionSaveRef.current = null;
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    activeRunTurnIdRef.current = null;
    pendingVizRef.current = null;
    activeStreamEventsRef.current = [];
    setQueryLoading(false);
    setVisualizationLoading(false);
    setStreamEvents([]);
    setStreamError(null);
    setIsCancelled(false);
    setDisambiguationData(null);
    setActivePendingQuery(null);
    setActiveTraceTurn(null);
    setRephrasePanelOpen(false);
    setMobileSidebarOpen(false);
    isAtBottomRef.current = true;
    setSessionLoading(true);

    try {
      const token = getCookie(AUTH_COOKIE_KEY);
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/chat-sessions/${sessionId}`,
        { headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}) } }
      );
      if (!res.ok) {
        toast.error("Failed to load chat session");
        return;
      }
      const data = await res.json();
      const rawTurns = Array.isArray(data?.turns)
        ? data.turns
        : Array.isArray(data?.messages)
        ? data.messages
        : [];
      setActiveChatSessionId(sessionId);
      activeChatSessionIdRef.current = sessionId;
      setUserQuery("");

      const mappedTurns: DBChatTurn[] = rawTurns.map((m: any, idx: number) => {
        let parsedRows = Array.isArray(m.rows) ? m.rows : [];
        let parsedCols = Array.isArray(m.columns) ? m.columns : [];
        if (parsedRows.length === 0 && m.answer_text) {
          const parsed = parseMarkdownTable(m.answer_text);
          if (parsed.rows.length > 0) {
            parsedRows = parsed.rows;
            parsedCols = parsed.columns;
          }
        }
        const genMeta =
          m.generation_metadata && typeof m.generation_metadata === "object"
            ? { ...m.generation_metadata }
            : {};
        if (m.sql_query && !genMeta.sql) {
          genMeta.sql = m.sql_query;
        }
        const execTimeMs =
          m.execution_time_ms ??
          m.pipeline_trace?.execution?.execution_time_ms ??
          genMeta.execution_time_ms ??
          genMeta.latency_ms ??
          null;

        return {
          id: m.id || `${sessionId}-${idx}`,
          session_id: m.session_id || sessionId,
          position: m.position ?? idx,
          question: m.question || "",
          answer: {
            query_id: m.pipeline_trace?.query_id || m.id || "",
            database_knowledgebase_id: selectedKb.id,
            schema_version: m.pipeline_trace?.schema_version || "",
            answer_text: m.answer_text || "",
            answer_type: m.pipeline_trace?.synthesis?.answer_type || "NARRATIVE",
            grounding_status: m.grounding_status || m.pipeline_trace?.synthesis?.grounding_status || "VERIFIED",
            verification_status:
              m.verification_status || m.pipeline_trace?.synthesis?.verification_status || "PASSED",
            source_columns: parsedCols,
            row_count: m.row_count ?? parsedRows.length,
            truncated: Boolean(m.pipeline_trace?.execution?.truncated),
            warnings: Array.isArray(m.warnings) ? m.warnings : [],
            generation_metadata: genMeta,
            rows: parsedRows,
            columns: parsedCols,
            pipeline_trace: m.pipeline_trace || undefined,
            visualization: m.visualization || null,
            execution_time_ms: execTimeMs,
          },
          visualization: m.visualization || null,
          created_at: m.created_at,
          time: m.created_at
            ? new Date(m.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
            : undefined,
        };
      });

      setChatTurns(mappedTurns);
      setRecentQueries(mappedTurns.map((t) => t.question).filter(Boolean).reverse());
    } catch {
      toast.error("Failed to load chat session");
    } finally {
      setSessionLoading(false);
    }
  };

  const handleRenameChatSession = async (sessionId: string, rawTitle: string) => {
    const trimmed = rawTitle.trim();
    const existing = chatSessions.find((s) => s.id === sessionId);
    setEditingSessionId(null);
    setEditingSessionTitle("");
    if (!selectedKb?.id || !trimmed || (existing && existing.title === trimmed)) {
      return;
    }

    setRenamingSessionId(sessionId);
    try {
      const token = getCookie(AUTH_COOKIE_KEY);
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/chat-sessions/${sessionId}`,
        {
          method: "PATCH",
          headers: {
            "Content-Type": "application/json",
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
          },
          body: JSON.stringify({ title: trimmed }),
        }
      );
      if (!res.ok) {
        toast.error("Failed to rename chat session");
        return;
      }
      const data = await res.json().catch(() => null);
      const updatedSession = data?.session;
      setChatSessions((prev) =>
        prev.map((s) => (s.id === sessionId ? { ...s, ...(updatedSession || {}), title: trimmed } : s))
      );
      toast.success("Session renamed");
    } catch {
      toast.error("Failed to rename chat session");
    } finally {
      setRenamingSessionId(null);
    }
  };

  const handleDeleteChatSession = async (e: React.MouseEvent, sessionId: string) => {
    e.stopPropagation();
    if (!selectedKb?.id) return;
    try {
      const token = getCookie(AUTH_COOKIE_KEY);
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/chat-sessions/${sessionId}`,
        {
          method: "DELETE",
          headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}) },
        }
      );
      if (!res.ok) {
        toast.error("Failed to delete chat session");
        return;
      }
      setChatSessions((prev) => prev.filter((s) => s.id !== sessionId));
      if (activeChatSessionId === sessionId) {
        if (abortControllerRef.current) {
          abortControllerRef.current.abort();
          abortControllerRef.current = null;
        }
        setActiveChatSessionId(null);
        activeChatSessionIdRef.current = null;
        setChatTurns([]);
        setRecentQueries([]);
        setActivePendingQuery(null);
        setQueryLoading(false);
        setVisualizationLoading(false);
        setStreamEvents([]);
        setStreamError(null);
        setIsCancelled(false);
        setDisambiguationData(null);
        setActiveTraceTurn(null);
      }
      toast.success("Session deleted");
    } catch {
      toast.error("Failed to delete chat session");
    }
  };

  useEffect(() => {
    setWorkspaceOpen(Boolean(pathname?.endsWith("/chat")));
  }, [pathname]);
  const [pipelineProgressMap, setPipelineProgressMap] = useState<Record<string, PipelineProgressState>>({});

  const pollPipelineStatus = async (kbId: string) => {
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/pipeline-status`, {
        headers: getAuthHeaders(),
      });
      if (res.ok) {
        const data = await res.json();
        setPipelineProgressMap((prev) => ({
          ...prev,
          [kbId]: {
            is_active: data.is_active,
            progress_percent: data.progress_percent || 0,
            current_stage: data.current_stage,
            current_stage_label: data.current_stage_label,
            status: data.status,
            error: data.error,
          },
        }));

        if (data.is_active) {
          setTimeout(() => pollPipelineStatus(kbId), 3000);
        } else if (data.status === "succeeded" || data.status === "succeeded_with_warnings") {
          await fetchKnowledgebases();
        }
      }
    } catch (e) {
      console.error("Failed to poll pipeline status:", e);
    }
  };

  // Connection Modal state
  const [modalOpen, setModalOpen] = useState(false);
  const [testLoading, setTestLoading] = useState(false);
  const [saveLoading, setSaveLoading] = useState(false);
  const [testResult, setTestResult] = useState<{ success: boolean; latency_ms?: number; message?: string } | null>(null);

  // Form State
  const [formDbType, setFormDbType] = useState<"postgresql" | "mariadb" | "mysql" | "sqlserver">("postgresql");
  const [formName, setFormName] = useState("Database Agent Name");
  const [formAgentId, setFormAgentId] = useState<string | undefined>(undefined);
  const [agentsList, setAgentsList] = useState<AgentSummary[]>([]);
  const [agentBindSaving, setAgentBindSaving] = useState(false);

  const handleDbTypeChange = (newType: "postgresql" | "mariadb" | "mysql" | "sqlserver") => {
    setFormDbType(newType);
    if (newType === "mariadb" || newType === "mysql") {
      if (formPort === 5432 || formPort === 5433 || formPort === 1433) {
        setFormPort(3306);
      }
    } else if (newType === "sqlserver") {
      if (formPort === 5432 || formPort === 5433 || formPort === 3306 || formPort === 3307) {
        setFormPort(1433);
      }
    } else if (newType === "postgresql") {
      if (formPort === 3306 || formPort === 3307 || formPort === 1433) {
        setFormPort(5432);
      }
    }
  };
  const [formDesc, setFormDesc] = useState("Provide a brief note explaining what data or business domains this database contains.");
  const [formHost, setFormHost] = useState("localhost or db.yourcompany.com or 192.168.1.50");
  const [formPort, setFormPort] = useState(5432);
  const [formDbName, setFormDbName] = useState("e.g. analytics_db, production_db");
  const [formUser, setFormUser] = useState("e.g. db_user, read_only_user.");
  const [formPassword, setFormPassword] = useState("Enter database user password");
  const [formSsl, setFormSsl] = useState("disable");
  const [formTimeout, setFormTimeout] = useState<number>(30);

  // Schema Explorer state
  const [schemaModalOpen, setSchemaModalOpen] = useState(false);
  const [schemaLoading, setSchemaLoading] = useState(false);
  const [schemaData, setSchemaData] = useState<SchemaResponse | null>(null);
  const [schemaSearchQuery, setSchemaSearchQuery] = useState("");
  const [schemaViewMode, setSchemaViewMode] = useState<"list" | "diagram" | "metrics" | "joins" | "unmatched">("diagram");
  const [schemaFullscreen, setSchemaFullscreen] = useState(false);
  const [schemaEditMode, setSchemaEditMode] = useState(false);
  const isDiagramHeaderHidden = (schemaFullscreen || schemaEditMode) && schemaViewMode === "diagram";

  // Section 1: Column Mapping, Profiling, Named Metrics, Approved Joins, Unmatched Terms
  const [columnMappings, setColumnMappings] = useState<Record<string, any[]>>({});
  const [columnMappingSummary, setColumnMappingSummary] = useState<{
    total_columns: number;
    verified_count: number;
    ai_draft_count: number;
    needs_review_count: number;
  }>({ total_columns: 0, verified_count: 0, ai_draft_count: 0, needs_review_count: 0 });
  const [profilingLoading, setProfilingLoading] = useState(false);
  const [draftingTable, setDraftingTable] = useState<string | null>(null);
  const [savingTable, setSavingTable] = useState<string | null>(null);
  const [phraseTestInput, setPhraseTestInput] = useState<Record<string, string>>({});
  const [phraseTestResult, setPhraseTestResult] = useState<Record<string, any>>({});
  const [phraseTestingKey, setPhraseTestingKey] = useState<string | null>(null);
  const [semanticMetrics, setSemanticMetrics] = useState<SemanticMetricItem[]>([]);
  const [semanticMetricsLoading, setSemanticMetricsLoading] = useState(false);
  const [suggestMetricsLoading, setSuggestMetricsLoading] = useState(false);
  const [approvedJoins, setApprovedJoins] = useState<ApprovedJoinItem[]>([]);
  const [joinsLoading, setJoinsLoading] = useState(false);
  const [unmatchedTerms, setUnmatchedTerms] = useState<UnmatchedTermItem[]>([]);
  const [unmatchedLoading, setUnmatchedLoading] = useState(false);
  const [valueModalTarget, setValueModalTarget] = useState<{
    tableName: string;
    columnName: string;
    businessName?: string | null;
  } | null>(null);

  function getAuthHeaders() {
    const token = getCookie("AUTH_TOKEN");
    return {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
    };
  }

  // Table view custom names & expansion state
  const [expandedTableKeys, setExpandedTableKeys] = useState<string[]>([]);
  const [tableCustomNames, setTableCustomNames] = useState<Record<string, string[]>>({});
  const [newTableTagInput, setNewTableTagInput] = useState<Record<string, string>>({});
  const [columnCustomNames, setColumnCustomNames] = useState<Record<string, Record<string, string[]>>>({});
  const [newColumnTagInput, setNewColumnTagInput] = useState<Record<string, string>>({});
  const [aliasNotesModalOpen, setAliasNotesModalOpen] = useState(false);
  const [aliasNotesSearch, setAliasNotesSearch] = useState("");

  // Compute grouped alternative names summary for preview & export
  const getAliasSummaryList = () => {
    // Gather all table names from schemaData or tableCustomNames or columnCustomNames
    const allTableNamesSet = new Set<string>();
    Object.keys(tableCustomNames || {}).forEach((t) => allTableNamesSet.add(t));
    Object.keys(columnCustomNames || {}).forEach((t) => allTableNamesSet.add(t));
    if (schemaData?.schemas) {
      Object.values(schemaData.schemas).forEach((s: any) => {
        if (s?.tables) Object.keys(s.tables).forEach((t) => allTableNamesSet.add(t));
      });
    }

    const items: Array<{
      tableName: string;
      tableAliases: string[];
      columnAliases: Array<{ columnName: string; aliases: string[] }>;
    }> = [];

    allTableNamesSet.forEach((tableName) => {
      const tAliases = (tableCustomNames[tableName] || []).filter(Boolean);
      const colsMap = columnCustomNames[tableName] || {};
      const colAliasesList: Array<{ columnName: string; aliases: string[] }> = [];

      Object.entries(colsMap).forEach(([colName, aList]) => {
        const cleanAliases = (aList || []).filter(Boolean);
        if (cleanAliases.length > 0) {
          colAliasesList.push({ columnName: colName, aliases: cleanAliases });
        }
      });

      // Include if table has alternative names OR any columns have alternative names
      if (tAliases.length > 0 || colAliasesList.length > 0) {
        items.push({
          tableName,
          tableAliases: tAliases,
          columnAliases: colAliasesList,
        });
      }
    });

    items.sort((a, b) => a.tableName.localeCompare(b.tableName));
    return items;
  };

  const handleDownloadAliasNotes = (format: "json" | "txt" = "txt") => {
    const list = getAliasSummaryList();
    if (list.length === 0) {
      toast.error("No alternative names have been added yet to download.");
      return;
    }

    const kbTitle = selectedKb?.name || "Database";
    const timestamp = new Date().toISOString().replace(/[:.]/g, "-");

    if (format === "json") {
      const dataStr = "data:text/json;charset=utf-8," + encodeURIComponent(JSON.stringify(list, null, 2));
      const downloadAnchor = document.createElement("a");
      downloadAnchor.setAttribute("href", dataStr);
      downloadAnchor.setAttribute("download", `${kbTitle}_alternative_names_${timestamp}.json`);
      document.body.appendChild(downloadAnchor);
      downloadAnchor.click();
      downloadAnchor.remove();
      toast.success("Downloaded alternative names JSON successfully!");
      return;
    }

    // Formatted Text / Instructions format
    let doc = `====================================================================\n`;
    doc += `       ALTERNATIVE NAMES DICTIONARY & NOTES PREVIEW                 \n`;
    doc += ` Knowledgebase: ${kbTitle}\n`;
    doc += ` Generated On : ${new Date().toLocaleString()}\n`;
    doc += ` Total Configured Tables: ${list.length}\n`;
    doc += `====================================================================\n\n`;
    doc += `GUIDE & INSTRUCTIONS:\n`;
    doc += `  • When end-users or queries ask about an alternative table or column name,\n`;
    doc += `    GSearchAI maps it accurately to the corresponding original database entity.\n\n`;
    doc += `--------------------------------------------------------------------\n`;

    list.forEach((item, idx) => {
      doc += `\n[${idx + 1}] TABLE: ${item.tableName}`;
      if (item.tableAliases.length > 0) {
        doc += `  --> Alternative Name(s): ${item.tableAliases.join(", ")}\n`;
      } else {
        doc += `  (No alternative table name set, original table name used)\n`;
      }

      if (item.columnAliases.length > 0) {
        doc += `    Under this table, the following alternative column names are defined:\n`;
        item.columnAliases.forEach((c) => {
          doc += `      • Column: "${c.columnName}" --> Alternative Word(s): ${c.aliases.join(", ")}\n`;
        });
      } else {
        doc += `    (No alternative column names defined for this table)\n`;
      }
      doc += `--------------------------------------------------------------------\n`;
    });

    const dataBlob = new Blob([doc], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(dataBlob);
    const downloadAnchor = document.createElement("a");
    downloadAnchor.setAttribute("href", url);
    downloadAnchor.setAttribute("download", `${kbTitle}_alternative_names_${timestamp}.txt`);
    document.body.appendChild(downloadAnchor);
    downloadAnchor.click();
    downloadAnchor.remove();
    URL.revokeObjectURL(url);
    toast.success("Downloaded alternative names notes successfully!");
  };

  // Load table aliases from PostgreSQL DB API with localStorage fallback
  useEffect(() => {
    if (typeof window !== "undefined" && selectedKb?.id) {
      try {
        const saved = localStorage.getItem(`k2b_table_names_${selectedKb.id}`);
        if (saved) {
          setTableCustomNames(JSON.parse(saved));
        }
      } catch (err) {
        console.error("Failed to load saved table names:", err);
      }

      // Fetch persistent table aliases from backend PostgreSQL API
      fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/table-aliases`, {
        headers: getAuthHeaders(),
      })
        .then((res) => (res.ok ? res.json() : null))
        .then((json) => {
          if (json && json.table_aliases) {
            setTableCustomNames(json.table_aliases);
            localStorage.setItem(`k2b_table_names_${selectedKb.id}`, JSON.stringify(json.table_aliases));
          }
        })
        .catch((err) => console.warn("Failed to load table aliases from server:", err));

      // Fetch persistent column aliases from backend PostgreSQL API with localStorage cache
      try {
        const savedCol = localStorage.getItem(`k2b_col_names_${selectedKb.id}`);
        if (savedCol) setColumnCustomNames(JSON.parse(savedCol));
      } catch (e) { }

      fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-aliases`, {
        headers: getAuthHeaders(),
      })
        .then((res) => (res.ok ? res.json() : null))
        .then((json) => {
          if (json && json.column_aliases) {
            setColumnCustomNames(json.column_aliases);
            localStorage.setItem(`k2b_col_names_${selectedKb.id}`, JSON.stringify(json.column_aliases));
          }
        })
        .catch((err) => console.warn("Failed to load column aliases from server:", err));
    }
    if (selectedKb?.id) {
      fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/schema`, {
        headers: getAuthHeaders(),
      })
        .then((res) => (res.ok ? res.json() : null))
        .then((json) => {
          if (json) {
            const raw = json.schema_data || json;
            const tbls: string[] = [];
            if (raw.schemas) {
              Object.values(raw.schemas).forEach((s: any) => {
                if (s && s.tables) {
                  tbls.push(...Object.keys(s.tables));
                }
              });
            } else if (raw.tables) {
              tbls.push(...Object.keys(raw.tables));
            }
            if (tbls.length > 0) {
              setAllDbTablesList(Array.from(new Set(tbls)).sort());
            }
          }
        })
        .catch((e) => console.warn("Failed to load schema for search:", e));
    }
  }, [selectedKb?.id]);

  // Handle Escape key to cleanly exit fullscreen or edit mode schema modal
  useEffect(() => {
    if ((!schemaFullscreen && !schemaEditMode) || !schemaModalOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        setSchemaFullscreen(false);
        setSchemaEditMode(false);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [schemaFullscreen, schemaEditMode, schemaModalOpen]);

  const handleAddTableName = (tableName: string, nameToAdd?: string) => {
    const text = (nameToAdd || newTableTagInput[tableName] || "").trim();
    if (!text) return;

    setTableCustomNames((prev) => {
      const existingList = prev[tableName] || [];
      if (existingList.includes(text)) {
        toast.error(`"${text}" already exists for table "${tableName}".`);
        return prev;
      }
      const updatedList = [...existingList, text];
      const nextState = {
        ...prev,
        [tableName]: updatedList,
      };
      if (selectedKb?.id) {
        localStorage.setItem(`k2b_table_names_${selectedKb.id}`, JSON.stringify(nextState));
        // Auto-persist to backend so aliases are active immediately without requiring Save button
        fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/table-aliases`, {
          method: "POST",
          headers: getAuthHeaders(),
          body: JSON.stringify({
            table_name: tableName,
            aliases: updatedList,
          }),
        })
          .then((res) => {
            if (res.ok) {
              toast.success(`Saved alternative name "${text}" for "${tableName}" in AI Knowledgebase!`);
            }
          })
          .catch((err) => console.warn("Failed to auto-sync alias to server:", err));
      }
      return nextState;
    });
    setNewTableTagInput((prev) => ({ ...prev, [tableName]: "" }));
  };

  const handleRemoveTableSingleName = async (tableName: string, nameToRemove: string) => {
    const existingList = tableCustomNames[tableName] || [];
    const updatedList = existingList.filter((n) => n !== nameToRemove);
    const nextState = {
      ...tableCustomNames,
      [tableName]: updatedList,
    };
    setTableCustomNames(nextState);
    if (selectedKb?.id) {
      localStorage.setItem(`k2b_table_names_${selectedKb.id}`, JSON.stringify(nextState));
      try {
        await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/table-aliases`, {
          method: "POST",
          headers: getAuthHeaders(),
          body: JSON.stringify({
            table_name: tableName,
            aliases: updatedList,
          }),
        });
      } catch (err) {
        console.warn("Failed to sync alias deletion to server:", err);
      }
    }
    toast.success(`Removed "${nameToRemove}" from "${tableName}"`);
  };

  const handleSaveTableName = async (tableName: string) => {
    const pendingText = (newTableTagInput[tableName] || "").trim();
    let currentNames = tableCustomNames[tableName] || [];
    if (pendingText && !currentNames.includes(pendingText)) {
      currentNames = [...currentNames, pendingText];
      setNewTableTagInput((prev) => ({ ...prev, [tableName]: "" }));
    }
    const nextState = {
      ...tableCustomNames,
      [tableName]: currentNames,
    };
    setTableCustomNames(nextState);
    if (selectedKb?.id) {
      localStorage.setItem(`k2b_table_names_${selectedKb.id}`, JSON.stringify(nextState));
      try {
        const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/table-aliases`, {
          method: "POST",
          headers: getAuthHeaders(),
          body: JSON.stringify({
            table_name: tableName,
            aliases: currentNames,
          }),
        });
        if (res.ok) {
          toast.success(`Saved alternative names for "${tableName}" in AI Knowledgebase!`);
          return;
        }
      } catch (err) {
        console.warn("Failed to save table aliases to server:", err);
      }
    }
    toast.success(`Saved names for table "${tableName}" successfully!`);
  };

  const handleClearTableNames = async (tableName: string) => {
    const nextState = {
      ...tableCustomNames,
      [tableName]: [],
    };
    setTableCustomNames(nextState);
    setNewTableTagInput((prev) => ({ ...prev, [tableName]: "" }));
    if (selectedKb?.id) {
      localStorage.setItem(`k2b_table_names_${selectedKb.id}`, JSON.stringify(nextState));
      try {
        await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/table-aliases/${encodeURIComponent(tableName)}`, {
          method: "DELETE",
          headers: getAuthHeaders(),
        });
      } catch (err) {
        console.warn("Failed to delete table alias from server:", err);
      }
    }
    toast.success(`Removed names for table "${tableName}"`);
  };

  const handleAddColumnName = (tableName: string, columnName: string, nameToAdd?: string) => {
    const tagKey = `${tableName}.${columnName}`;
    const text = (nameToAdd || newColumnTagInput[tagKey] || "").trim();
    if (!text) return;

    // Validate NO DUPLICATE aliases across ANY column in the database
    const textLower = text.toLowerCase();
    for (const [tbl, cols] of Object.entries(columnCustomNames)) {
      for (const [col, aliases] of Object.entries(cols || {})) {
        if (aliases.some((a) => a.toLowerCase() === textLower)) {
          if (tbl === tableName && col === columnName) {
            toast.error(`"${text}" already exists for ${tableName}.${columnName}.`);
          } else {
            toast.error(`"${text}" is already assigned to "${tbl}.${col}". Duplicates are not allowed across columns!`);
          }
          return;
        }
      }
    }

    setColumnCustomNames((prev) => {
      const tblCols = prev[tableName] || {};
      const existingList = tblCols[columnName] || [];
      const updatedList = [...existingList, text];
      const nextState = {
        ...prev,
        [tableName]: {
          ...tblCols,
          [columnName]: updatedList,
        },
      };

      if (selectedKb?.id) {
        localStorage.setItem(`k2b_col_names_${selectedKb.id}`, JSON.stringify(nextState));
        fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-aliases`, {
          method: "POST",
          headers: getAuthHeaders(),
          body: JSON.stringify({
            table_name: tableName,
            column_name: columnName,
            aliases: updatedList,
          }),
        })
          .then(async (res) => {
            if (res.ok) {
              toast.success(`Saved column alias "${text}" for ${tableName}.${columnName}!`);
            } else {
              const errJson = await res.json().catch(() => ({}));
              toast.error(errJson.detail || "Failed to save column alias.");
            }
          })
          .catch((err) => console.warn("Failed to save column alias:", err));
      }

      return nextState;
    });

    const existingSyns = (columnCustomNames[tableName] && columnCustomNames[tableName][columnName]) || [];
    updateLocalColumnField(tableName, columnName, { synonyms: [...existingSyns, text] });
    setNewColumnTagInput((prev) => ({ ...prev, [tagKey]: "" }));
  };

  const handleRemoveColumnSingleName = async (tableName: string, columnName: string, nameToRemove: string) => {
    const tagKey = `${tableName}.${columnName}`;
    const tblCols = columnCustomNames[tableName] || {};
    const existingList = tblCols[columnName] || [];
    const updatedList = existingList.filter((n) => n !== nameToRemove);

    const nextState = {
      ...columnCustomNames,
      [tableName]: {
        ...tblCols,
        [columnName]: updatedList,
      },
    };
    setColumnCustomNames(nextState);
    updateLocalColumnField(tableName, columnName, { synonyms: updatedList });

    if (selectedKb?.id) {
      localStorage.setItem(`k2b_col_names_${selectedKb.id}`, JSON.stringify(nextState));
      try {
        await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-aliases`, {
          method: "POST",
          headers: getAuthHeaders(),
          body: JSON.stringify({
            table_name: tableName,
            column_name: columnName,
            aliases: updatedList,
          }),
        });
        toast.success(`Removed "${nameToRemove}" from ${tableName}.${columnName}`);
      } catch (err) {
        console.warn("Failed to sync column alias removal:", err);
      }
    }
  };

  // ============= SECTION 1: COLUMN MAPPING, PROFILING, METRICS & JOINS HANDLERS =============

  const fetchColumnMappings = async (kbId: string) => {
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/column-mappings`, {
        headers: getAuthHeaders(),
      });
      if (!res.ok) return;
      const json = await res.json();
      if (json.tables) {
        setColumnMappings(json.tables);
        if (json.summary) setColumnMappingSummary(json.summary);
        const aliasSync: Record<string, Record<string, string[]>> = {};
        Object.entries(json.tables as Record<string, any[]>).forEach(([tbl, cols]) => {
          aliasSync[tbl] = {};
          cols.forEach((c: any) => {
            if (Array.isArray(c.synonyms) && c.synonyms.length > 0) {
              aliasSync[tbl][c.column_name] = c.synonyms;
            }
          });
        });
        setColumnCustomNames((prev) => ({ ...prev, ...aliasSync }));
      }
    } catch (err) {
      console.warn("Failed to fetch column mappings:", err);
    }
  };

  const [savingColumnKey, setSavingColumnKey] = useState<string | null>(null);
  const [maskingColumnKey, setMaskingColumnKey] = useState<string | null>(null);

  const handleToggleColumnMasking = async (
    tableName: string,
    columnName: string,
    nextMasked: boolean
  ) => {
    if (!selectedKb?.id) return;
    const colKey = `${tableName}.${columnName}`;
    setMaskingColumnKey(colKey);
    updateLocalColumnField(tableName, columnName, { is_masked: nextMasked });
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-masking`,
        {
          method: "PUT",
          headers: getAuthHeaders(),
          body: JSON.stringify({
            table_name: tableName,
            column_name: columnName,
            is_masked: nextMasked,
          }),
        }
      );
      const json = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(json.detail || "Failed to update column masking.");
      }
      toast.success(
        nextMasked
          ? `Masked "${columnName}" from LLM`
          : `Unmasked "${columnName}" for LLM`
      );
    } catch (err: any) {
      updateLocalColumnField(tableName, columnName, { is_masked: !nextMasked });
      toast.error(err.message || "Failed to update column masking.");
    } finally {
      setMaskingColumnKey(null);
    }
  };

  const updateLocalColumnField = (
    tableName: string,
    columnName: string,
    patch: Record<string, any>
  ) => {
    setColumnMappings((prev) => {
      const existingList = prev[tableName] || [];
      const idx = existingList.findIndex((c: any) => c.column_name === columnName);
      let nextList: any[];
      if (idx >= 0) {
        nextList = existingList.map((c: any, i: number) => (i === idx ? { ...c, ...patch } : c));
      } else {
        nextList = [...existingList, { table_name: tableName, column_name: columnName, synonyms: [], status: "needs_review", ...patch }];
      }
      return { ...prev, [tableName]: nextList };
    });
  };

  const handleSaveSingleColumnBusinessName = async (
    tableName: string,
    columnName: string,
    businessName: string,
    fallbackComment?: string | null
  ) => {
    if (!selectedKb?.id) return;
    const colKey = `${tableName}.${columnName}`;
    setSavingColumnKey(colKey);
    try {
      const existingList = columnMappings[tableName] || [];
      const existing = existingList.find((c: any) => c.column_name === columnName) || {};
      const existingSyns: string[] =
        existing.synonyms ||
        (columnCustomNames[tableName] && columnCustomNames[tableName][columnName]) ||
        [];
      const trimmed = businessName.trim();
      const updatedAliases = trimmed
        ? Array.from(new Set([...existingSyns, trimmed]))
        : existingSyns;

      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-aliases`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({
          table_name: tableName,
          column_name: columnName,
          aliases: updatedAliases,
        }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "Save failed");

      updateLocalColumnField(tableName, columnName, {
        business_name: trimmed || null,
        synonyms: updatedAliases,
        status: trimmed ? "verified" : "needs_review",
      });
      setColumnCustomNames((prev) => {
        const nextState = {
          ...prev,
          [tableName]: {
            ...(prev[tableName] || {}),
            [columnName]: updatedAliases,
          },
        };
        localStorage.setItem(`k2b_col_names_${selectedKb.id}`, JSON.stringify(nextState));
        return nextState;
      });
      toast.success(`Saved business name for ${tableName}.${columnName}`);
    } catch (err: any) {
      toast.error(err.message || "Failed to save column business name.");
    } finally {
      setSavingColumnKey(null);
    }
  };

  const handleProfileTables = async (tableName?: string) => {
    if (!selectedKb?.id) return;
    setProfilingLoading(true);
    try {
      const url = tableName
        ? `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-mappings/profile?table_name=${encodeURIComponent(tableName)}`
        : `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-mappings/profile`;
      const res = await fetch(url, { method: "POST", headers: getAuthHeaders() });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "Profiling failed");
      toast.success(`Profiled ${json.columns_profiled || 0} columns across ${json.tables_profiled || 0} table(s)!`);
      await fetchColumnMappings(selectedKb.id);
      await fetchApprovedJoins(selectedKb.id);
    } catch (err: any) {
      toast.error(err.message || "Failed to profile tables.");
    } finally {
      setProfilingLoading(false);
    }
  };

  const [removingAiDrafts, setRemovingAiDrafts] = useState<string | null>(null);

  const handleDraftWithAI = async (tableName?: string) => {
    if (!selectedKb?.id) return;
    setDraftingTable(tableName || "__ALL__");
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-mappings/draft`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({ table_name: tableName || null, overwrite_verified: false }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "AI drafting failed");
      if (json.tables) {
        // Track AI-added words in localStorage so Remove AI Drafts preserves manual entries
        try {
          const storageKey = `k2b_ai_drafts_${selectedKb.id}`;
          const existingAi = JSON.parse(localStorage.getItem(storageKey) || "{}");
          Object.entries(json.tables as Record<string, any[]>).forEach(([tbl, cols]) => {
            const tblAi = { ...(existingAi[tbl] || {}) };
            cols.forEach((c: any) => {
              if (Array.isArray(c.ai_added) && c.ai_added.length > 0) {
                const prevWords: string[] = Array.isArray(tblAi[c.column_name]) ? tblAi[c.column_name] : [];
                tblAi[c.column_name] = Array.from(new Set([...prevWords, ...c.ai_added]));
              }
            });
            if (Object.keys(tblAi).length > 0) existingAi[tbl] = tblAi;
          });
          localStorage.setItem(storageKey, JSON.stringify(existingAi));
        } catch (e) { }

        setColumnMappings((prev) => ({ ...prev, ...json.tables }));
        setColumnCustomNames((prev) => {
          const nextState = { ...prev };
          Object.entries(json.tables as Record<string, any[]>).forEach(([tbl, cols]) => {
            const tblMap = { ...(nextState[tbl] || {}) };
            cols.forEach((c: any) => {
              if (Array.isArray(c.synonyms) && c.synonyms.length > 0) {
                tblMap[c.column_name] = c.synonyms;
              }
            });
            nextState[tbl] = tblMap;
          });
          localStorage.setItem(`k2b_col_names_${selectedKb.id}`, JSON.stringify(nextState));
          return nextState;
        });
      }
      if (json.summary && !tableName) {
        setColumnMappingSummary(json.summary);
      } else {
        await fetchColumnMappings(selectedKb.id);
      }
      toast.success(`Drafted descriptions & synonyms for ${json.drafted_count || 0} column(s)!`);
    } catch (err: any) {
      toast.error(err.message || "Failed to draft column descriptions.");
    } finally {
      setDraftingTable(null);
    }
  };

  const handleRemoveAiDrafts = async (tableName?: string) => {
    if (!selectedKb?.id) return;
    setRemovingAiDrafts(tableName || "__ALL__");
    try {
      const storageKey = `k2b_ai_drafts_${selectedKb.id}`;
      let aiAliasesPayload: Record<string, Record<string, string[]>> | null = null;
      try {
        const storedAi = JSON.parse(localStorage.getItem(storageKey) || "{}");
        if (storedAi && typeof storedAi === "object" && Object.keys(storedAi).length > 0) {
          if (tableName) {
            if (storedAi[tableName] && Object.keys(storedAi[tableName]).length > 0) {
              aiAliasesPayload = { [tableName]: storedAi[tableName] };
            }
          } else {
            aiAliasesPayload = storedAi;
          }
        }
      } catch (e) { }

      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-mappings/draft`, {
        method: "DELETE",
        headers: getAuthHeaders(),
        body: JSON.stringify({
          table_name: tableName || null,
          ai_aliases: aiAliasesPayload,
        }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "Failed to remove AI drafts");

      const remainingAliases: Record<string, Record<string, string[]>> = json.column_aliases || {};
      setColumnCustomNames(remainingAliases);
      localStorage.setItem(`k2b_col_names_${selectedKb.id}`, JSON.stringify(remainingAliases));

      // Clear tracked AI drafts for the removed scope
      try {
        if (tableName) {
          const storedAi = JSON.parse(localStorage.getItem(storageKey) || "{}");
          delete storedAi[tableName];
          localStorage.setItem(storageKey, JSON.stringify(storedAi));
        } else {
          localStorage.removeItem(storageKey);
        }
      } catch (e) { }

      await fetchColumnMappings(selectedKb.id);
      if (!aiAliasesPayload) {
        // Also clear local columnMappings synonyms for cleared tables if fetch returned empty
        setColumnMappings((prev) => {
          const next = { ...prev };
          Object.keys(next).forEach((tbl) => {
            if (tableName && tbl !== tableName) return;
            const remTbl = remainingAliases[tbl] || {};
            next[tbl] = (next[tbl] || []).map((c: any) => {
              const syns = remTbl[c.column_name] || [];
              return {
                ...c,
                business_name: syns[0] || null,
                synonyms: syns,
                status: syns.length > 0 ? "verified" : "needs_review",
              };
            });
          });
          return next;
        });
      }
      toast.success(`Removed ${json.removed_count || 0} AI-drafted alternative name(s)!`);
    } catch (err: any) {
      toast.error(err.message || "Failed to remove AI-drafted names.");
    } finally {
      setRemovingAiDrafts(null);
    }
  };

  const handleSaveTableColumnMappings = async (tableName: string, colsFallback: any[]) => {
    if (!selectedKb?.id) return;
    setSavingTable(tableName);
    try {
      const mappedCols = columnMappings[tableName] || [];
      const byCol: Record<string, any> = {};
      mappedCols.forEach((c: any) => {
        byCol[c.column_name] = c;
      });
      const items = colsFallback.map((c: any) => {
        const colName = c.name || c.column_name;
        const m = byCol[colName] || {};
        const syns = m.synonyms || (columnCustomNames[tableName] && columnCustomNames[tableName][colName]) || [];
        return {
          table_name: tableName,
          column_name: colName,
          business_name: m.business_name ?? null,
          description: m.description ?? c.comment ?? null,
          synonyms: syns,
          status: m.status || (m.business_name ? "verified" : "needs_review"),
          is_masked: Boolean(m.is_masked),
        };
      });
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-mappings`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({ items }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "Save failed");
      await fetchColumnMappings(selectedKb.id);
      toast.success(`Saved & indexed column mappings for "${tableName}"!`);
    } catch (err: any) {
      toast.error(err.message || "Failed to save column mappings.");
    } finally {
      setSavingTable(null);
    }
  };

  const handleVerifyTableColumns = async (tableName: string, columnNames?: string[]) => {
    if (!selectedKb?.id) return;
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-mappings/verify`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({ table_name: tableName, column_names: columnNames || null }),
      });
      if (!res.ok) throw new Error("Verification failed");
      await fetchColumnMappings(selectedKb.id);
      toast.success(columnNames ? `Marked ${columnNames.join(", ")} as Verified` : `All columns in "${tableName}" marked Verified!`);
    } catch (err: any) {
      toast.error(err.message || "Failed to verify columns.");
    }
  };

  const handleTestPhrase = async (key: string, tableName?: string) => {
    if (!selectedKb?.id) return;
    const phrase = (phraseTestInput[key] || "").trim();
    if (!phrase) return;
    setPhraseTestingKey(key);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/column-mappings/resolve-phrase`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({ phrase, table_name: tableName || null, limit: 5 }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "Phrase test failed");
      setPhraseTestResult((prev) => ({ ...prev, [key]: json }));
    } catch (err: any) {
      toast.error(err.message || "Failed to resolve phrase.");
    } finally {
      setPhraseTestingKey(null);
    }
  };

  const fetchSemanticMetrics = async (kbId: string) => {
    setSemanticMetricsLoading(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/metrics`, { headers: getAuthHeaders() });
      if (res.ok) {
        const json = await res.json();
        setSemanticMetrics(json.metrics || []);
      }
    } finally {
      setSemanticMetricsLoading(false);
    }
  };

  const handleSaveMetric = async (metric: SemanticMetricItem) => {
    if (!selectedKb?.id) return;
    const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/metrics`, {
      method: "POST",
      headers: getAuthHeaders(),
      body: JSON.stringify(metric),
    });
    const json = await res.json();
    if (!res.ok) {
      toast.error(json.detail || "Failed to save metric.");
      return;
    }
    setSemanticMetrics(json.metrics || []);
    toast.success(`Saved metric "${metric.name}"!`);
  };

  const handleSuggestMetrics = async () => {
    if (!selectedKb?.id) return;
    setSuggestMetricsLoading(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/metrics/suggest`, {
        method: "POST",
        headers: getAuthHeaders(),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "Suggestion failed");
      setSemanticMetrics(json.metrics || []);
      toast.success(`Suggested ${json.suggested_count || 0} metric(s)!`);
    } catch (err: any) {
      toast.error(err.message || "Failed to suggest metrics.");
    } finally {
      setSuggestMetricsLoading(false);
    }
  };

  const handleDeleteMetric = async (metricId: string) => {
    if (!selectedKb?.id) return;
    const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/metrics/${metricId}`, {
      method: "DELETE",
      headers: getAuthHeaders(),
    });
    if (res.ok) {
      const json = await res.json();
      setSemanticMetrics(json.metrics || []);
      toast.success("Metric removed.");
    }
  };

  const fetchApprovedJoins = async (kbId: string) => {
    setJoinsLoading(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/joins`, { headers: getAuthHeaders() });
      if (res.ok) {
        const json = await res.json();
        setApprovedJoins(json.joins || []);
      }
    } finally {
      setJoinsLoading(false);
    }
  };

  const handleSaveJoin = async (join: ApprovedJoinItem) => {
    if (!selectedKb?.id) return;
    const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/joins`, {
      method: "POST",
      headers: getAuthHeaders(),
      body: JSON.stringify(join),
    });
    const json = await res.json();
    if (!res.ok) {
      toast.error(json.detail || "Failed to save join.");
      return;
    }
    setApprovedJoins(json.joins || []);
    toast.success(`Join ${join.source_table}.${join.source_column} = ${join.target_table}.${join.target_column} (${join.status})`);
  };

  const handleDeleteJoin = async (joinId: string) => {
    if (!selectedKb?.id) return;
    const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/joins/${joinId}`, {
      method: "DELETE",
      headers: getAuthHeaders(),
    });
    if (res.ok) {
      const json = await res.json();
      setApprovedJoins(json.joins || []);
      toast.success("Join removed.");
    }
  };

  const fetchUnmatchedTerms = async (kbId: string) => {
    setUnmatchedLoading(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/unmatched-terms`, { headers: getAuthHeaders() });
      if (res.ok) {
        const json = await res.json();
        setUnmatchedTerms(json.terms || []);
      }
    } finally {
      setUnmatchedLoading(false);
    }
  };

  const handleResolveUnmatchedTerm = async (
    termId: string,
    tableName?: string,
    columnName?: string,
    action: "map" | "ignore" = "map"
  ) => {
    if (!selectedKb?.id) return;
    const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/unmatched-terms/${termId}/resolve`, {
      method: "POST",
      headers: getAuthHeaders(),
      body: JSON.stringify({ table_name: tableName || null, column_name: columnName || null, action }),
    });
    const json = await res.json();
    if (res.ok) {
      setUnmatchedTerms(json.terms || []);
      if (action === "map") {
        await fetchColumnMappings(selectedKb.id);
        toast.success(`Mapped term as synonym to ${tableName}.${columnName}!`);
      } else {
        toast.success("Ignored term.");
      }
    }
  };

  const handleToggleChart = (checked: boolean) => {
    setIsChartEnabled(checked);
    if (!checked) {
      toast("Generate Charts turned OFF — queries will return table & text only.");
    } else {
      toast.success("Generate Charts turned ON — charts will be generated for queries.");
    }
  };

  const handleToggleRephrase = (checked: boolean, targetTables?: string[]) => {
    setIsRephraseEnabled(checked);
    if (checked) {
      toast.success("Activate Rephrasing !!");
      const q = userQuery.trim() || editableRephrasedQuery.trim();
      const tables = targetTables || (selectedTablesForExecution.length > 0 ? selectedTablesForExecution : undefined);
      if (q) {
        handleFetchRephrasings(tables);
      } else {
        setRephrasePanelOpen(true);
      }
    } else {
      toast("Rephrasing deactivated. Direct query execution enabled.", { icon: "⚡" });
      setRephrasePanelOpen(false);
      setRephraseOptions([]);
    }
  };

  const handleFetchRephrasings = async (overrideTables?: string[]) => {
    const q = userQuery.trim() || editableRephrasedQuery.trim() || activePendingQuery || "";
    if (!q) {
      toast.error("Please enter a question to generate rephrasings.");
      return;
    }
    if (!selectedKb) {
      toast.error("Please select a database knowledgebase first.");
      return;
    }

    const targetTables =
      overrideTables !== undefined
        ? overrideTables
        : selectedTablesForExecution.length > 0
          ? selectedTablesForExecution
          : undefined;

    setIsRephraseEnabled(true);
    setRephraseLoading(true);
    setRephrasePanelOpen(true);
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/query/suggest-rephrasings`,
        {
          method: "POST",
          headers: {
            ...getAuthHeaders(),
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            query: q,
            selected_tables: targetTables,
          }),
        }
      );

      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(errData.detail || `Server responded with ${res.status}`);
      }

      const data = await res.json();
      const opts: RephraseOption[] = data.options || [];
      setRephraseOptions(opts);
      if (opts.length > 0) {
        setSelectedOptionId(opts[0].id);
        setEditableRephrasedQuery(opts[0].rephrased_query);
      } else {
        setSelectedOptionId(null);
        setEditableRephrasedQuery(q);
      }
    } catch (err: any) {
      console.error("Failed to suggest query rephrasings:", err);
      toast.error(`Failed to generate rephrasings: ${err.message}`);
    } finally {
      setRephraseLoading(false);
    }
  };

  const handleSelectRephraseOption = (opt: RephraseOption) => {
    setSelectedOptionId(opt.id);
    setEditableRephrasedQuery(opt.rephrased_query);
  };

  const handleExecuteRephrasedQuery = (overrideTables?: string[], overrideStrategy?: "separate" | "union") => {
    const finalQuery = editableRephrasedQuery.trim() || userQuery.trim() || activePendingQuery || "";
    if (!finalQuery) {
      toast.error("Query cannot be empty.");
      return;
    }
    const targetTables =
      overrideTables !== undefined
        ? overrideTables
        : selectedTablesForExecution.length > 0
          ? selectedTablesForExecution
          : undefined;
    const targetStrategy =
      overrideStrategy ||
      (targetTables && targetTables.length > 1 ? multiTableStrategy : undefined);

    setUserQuery(finalQuery);
    setRephrasePanelOpen(false);
    setDisambiguationData(null);
    setSelectedTablesForExecution([]);
    setTableSearchFilter("");
    handleRunQuery(finalQuery, undefined, targetTables, targetStrategy);
  };

  // Phase 3B Tabs & Observability State
  const [activeTab, setActiveTab] = useState<string>("query");
  const [structuredProfiles, setStructuredProfiles] = useState<StructuredProfileItem[]>([]);
  const [syncStatusData, setSyncStatusData] = useState<SyncStatusResponse | null>(null);
  const [syncPanelLoading, setSyncPanelLoading] = useState(false);
  const [triggerSyncLoading, setTriggerSyncLoading] = useState<string | null>(null);
  const [profileModalOpen, setProfileModalOpen] = useState(false);
  const [profileSaving, setProfileSaving] = useState(false);
  const [profileSchemaName, setProfileSchemaName] = useState("public");
  const [profileTableName, setProfileTableName] = useState("ticket");
  const [profilePrimaryKey, setProfilePrimaryKey] = useState("ticket_id");
  const [profileBusinessKey, setProfileBusinessKey] = useState("ticket_num");
  const [profileStatusCol, setProfileStatusCol] = useState("ticket_status");
  const [profileSubjectCol, setProfileSubjectCol] = useState("subject");
  const [profileDescCols, setProfileDescCols] = useState("description_plain_text, description");
  const [profileResCols, setProfileResCols] = useState("action_taken_resolution");
  const [profileUpdatedCol, setProfileUpdatedCol] = useState("last_modified_date");
  const [profileCreatedCol, setProfileCreatedCol] = useState("entered_on");
  const [profilePiiCols, setProfilePiiCols] = useState(
    "sender_email, service_desk_email, cc, user_ph_number, additional_contact_number, contact_code, entered_by, entered_by2, agent_code, assignee_code"
  );
  const [statusMapModalOpen, setStatusMapModalOpen] = useState(false);
  const [statusMapTargetTable, setStatusMapTargetTable] = useState("ticket");
  const [statusMapTargetSchema, setStatusMapTargetSchema] = useState("public");
  const [statusMapVersion, setStatusMapVersion] = useState("v1");
  const [statusMapJson, setStatusMapJson] = useState("{}");
  const [statusMapSaving, setStatusMapSaving] = useState(false);
  const [metricsData, setMetricsData] = useState<OperationalMetrics | null>(null);
  const [healthData, setHealthData] = useState<DBHealthStatus | null>(null);
  const [metricsLoading, setMetricsLoading] = useState(false);
  const [auditLogs, setAuditLogs] = useState<AuditLogEntry[]>([]);
  const [auditTotal, setAuditTotal] = useState(0);
  const [auditPage, setAuditPage] = useState(1);
  const [auditStatusFilter, setAuditStatusFilter] = useState<string>("ALL");
  const [auditLoading, setAuditLoading] = useState(false);

  // DuckDB Agent-Isolated Table Knowledgebase State
  const [sourceTables, setSourceTables] = useState<SourceTableEntry[]>([]);
  const [selectedSourceTableKey, setSelectedSourceTableKey] = useState<string | undefined>(undefined);
  const [duckdbTargetAgentId, setDuckdbTargetAgentId] = useState<string | undefined>(undefined);
  const [duckdbInitialSyncEnabled, setDuckdbInitialSyncEnabled] = useState<boolean>(false);
  const [duckdbTables, setDuckdbTables] = useState<DuckDBTableSummary[]>([]);
  const [duckdbLoading, setDuckdbLoading] = useState<boolean>(false);
  const [duckdbLoadBusy, setDuckdbLoadBusy] = useState<boolean>(false);
  const [duckdbSyncBusyId, setDuckdbSyncBusyId] = useState<string | null>(null);
  const [duckdbPreview, setDuckdbPreview] = useState<DuckDBPreviewPayload | null>(null);
  const [duckdbPreviewLoading, setDuckdbPreviewLoading] = useState<boolean>(false);
  const [duckdbPreviewOffset, setDuckdbPreviewOffset] = useState<number>(0);
  const [duckdbPreviewLimit, setDuckdbPreviewLimit] = useState<number>(25);
  const [duckdbColumnSearch, setDuckdbColumnSearch] = useState<string>("");
  const [duckdbPriorityFirst, setDuckdbPriorityFirst] = useState<boolean>(true);
  const [selectedDuckdbRowKey, setSelectedDuckdbRowKey] = useState<string | null>(null);
  const [selectedDuckdbRowRecord, setSelectedDuckdbRowRecord] = useState<Record<string, any> | null>(null);
  const [duckdbRowDetailSearch, setDuckdbRowDetailSearch] = useState<string>("");

  const fetchSourceTablesAndDuckDB = async (kbId: string) => {
    setDuckdbLoading(true);
    try {
      const [tRes, dRes] = await Promise.all([
        fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/tables`, { headers: getAuthHeaders() }),
        fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/duckdb-tables`, { headers: getAuthHeaders() }),
      ]);
      if (tRes.ok) {
        const tJson = await tRes.json();
        const list: SourceTableEntry[] = Array.isArray(tJson?.tables) ? tJson.tables : [];
        setSourceTables(list);
        if (list.length > 0 && !selectedSourceTableKey) {
          const ticketTbl = list.find((t) => t.table_name.toLowerCase().includes("ticket"));
          const chosen = ticketTbl || list[0];
          setSelectedSourceTableKey(`${chosen.schema_name}.${chosen.table_name}`);
        }
      }
      if (dRes.ok) {
        const dJson = await dRes.json();
        const loaded: DuckDBTableSummary[] = Array.isArray(dJson?.tables) ? dJson.tables : [];
        setDuckdbTables(loaded);
        if (loaded.length > 0) {
          await handlePreviewDuckDBTable(kbId, loaded[0].id, 0, duckdbPreviewLimit);
        } else {
          setDuckdbPreview(null);
        }
      }
    } catch (err) {
      console.error("Failed loading source tables / DuckDB state:", err);
    } finally {
      setDuckdbLoading(false);
    }
  };

  const handlePreviewDuckDBTable = async (kbId: string, tableId: string, offset = 0, limit = duckdbPreviewLimit) => {
    setDuckdbPreviewLoading(true);
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${kbId}/duckdb-tables/${tableId}/preview?limit=${limit}&offset=${offset}`,
        { headers: getAuthHeaders() }
      );
      if (res.ok) {
        const json = await res.json();
        setDuckdbPreview(json);
        setDuckdbPreviewOffset(offset);
        setDuckdbPreviewLimit(limit);
        setSelectedDuckdbRowKey(null);
        setSelectedDuckdbRowRecord(null);
        setDuckdbRowDetailSearch("");
      }
    } catch (err) {
      console.error("Failed loading DuckDB preview:", err);
    } finally {
      setDuckdbPreviewLoading(false);
    }
  };

  const handleLoadTableToDuckDB = async () => {
    if (!selectedKb) return;
    const effectiveAgentId = duckdbTargetAgentId || selectedKb.agent_id;
    if (!effectiveAgentId) {
      toast.error("Please select a Target AI Agent to isolate this DuckDB knowledgebase.");
      return;
    }
    if (!selectedSourceTableKey) {
      toast.error("Please select a database table to load into DuckDB.");
      return;
    }
    const [schemaName, ...rest] = selectedSourceTableKey.split(".");
    const tableName = rest.join(".") || schemaName;
    const resolvedSchema = rest.length > 0 ? schemaName : "public";

    setDuckdbLoadBusy(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/duckdb-tables/load`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({
          agent_id: effectiveAgentId,
          schema_name: resolvedSchema,
          table_name: tableName,
          sync_enabled: duckdbInitialSyncEnabled,
        }),
      });
      const json = await res.json().catch(() => ({}));
      if (res.ok && json.success) {
        toast.success(`Loaded ${json.table?.row_count ?? 0} rows of ${resolvedSchema}.${tableName} into DuckDB!`);
        if (json.preview) {
          setDuckdbPreview(json.preview);
          setDuckdbPreviewOffset(0);
        }
        await fetchSourceTablesAndDuckDB(selectedKb.id);
      } else {
        toast.error(json.detail || "Failed to load table into DuckDB.");
      }
    } catch (err: any) {
      toast.error(err.message || "Error loading table into DuckDB.");
    } finally {
      setDuckdbLoadBusy(false);
    }
  };

  const handleToggleDuckDBSync = async (tableId: string, nextEnabled: boolean) => {
    if (!selectedKb) return;
    setDuckdbSyncBusyId(tableId);
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/duckdb-tables/${tableId}/sync-config`,
        {
          method: "PUT",
          headers: getAuthHeaders(),
          body: JSON.stringify({ sync_enabled: nextEnabled }),
        }
      );
      if (res.ok) {
        toast.success(nextEnabled ? "Incremental sync enabled." : "Incremental sync disabled.");
        await fetchSourceTablesAndDuckDB(selectedKb.id);
      } else {
        toast.error("Failed to update sync setting.");
      }
    } catch (err: any) {
      toast.error(err.message || "Failed updating sync setting.");
    } finally {
      setDuckdbSyncBusyId(null);
    }
  };

  const handleSyncDuckDBNow = async (tableId: string) => {
    if (!selectedKb) return;
    setDuckdbSyncBusyId(tableId);
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/duckdb-tables/${tableId}/sync`,
        {
          method: "POST",
          headers: getAuthHeaders(),
        }
      );
      const json = await res.json().catch(() => ({}));
      if (res.ok && json.success) {
        const t = json.table || {};
        toast.success(
          `Synced! +${t.last_sync_inserted ?? 0} inserted, ~${t.last_sync_updated ?? 0} updated, -${t.last_sync_deleted ?? 0} deleted.`
        );
        if (json.preview) {
          setDuckdbPreview(json.preview);
        }
        await fetchSourceTablesAndDuckDB(selectedKb.id);
      } else {
        toast.error(json.detail || "Failed syncing DuckDB table.");
      }
    } catch (err: any) {
      toast.error(err.message || "Failed syncing DuckDB table.");
    } finally {
      setDuckdbSyncBusyId(null);
    }
  };

  const handleDeleteDuckDBTable = async (tableId: string) => {
    if (!selectedKb) return;
    setDuckdbSyncBusyId(tableId);
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/duckdb-tables/${tableId}`,
        {
          method: "DELETE",
          headers: getAuthHeaders(),
        }
      );
      if (res.ok) {
        toast.success("Removed DuckDB table snapshot.");
        if (duckdbPreview?.id === tableId) {
          setDuckdbPreview(null);
        }
        await fetchSourceTablesAndDuckDB(selectedKb.id);
      }
    } catch (err: any) {
      toast.error(err.message || "Delete failed.");
    } finally {
      setDuckdbSyncBusyId(null);
    }
  };

  const fetchAgentsList = async () => {
    try {
      const res = await fetch(`${API_BASE_URL}/agents?limit=100&offset=0`, {
        headers: getAuthHeaders(),
      });
      if (res.ok) {
        const json = await res.json();
        const rawAgents = json?.data?.agents ?? json?.agents ?? [];
        setAgentsList(Array.isArray(rawAgents) ? rawAgents : []);
      }
    } catch (err) {
      console.error("Failed to fetch agents:", err);
    }
  };

  const fetchStructuredProfilesAndSync = async (kbId: string) => {
    setSyncPanelLoading(true);
    try {
      const [pRes, sRes] = await Promise.all([
        fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/structured-profiles`, { headers: getAuthHeaders() }),
        fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/sync-status`, { headers: getAuthHeaders() }),
      ]);
      if (pRes.ok) {
        const pJson = await pRes.json();
        setStructuredProfiles(Array.isArray(pJson?.profiles) ? pJson.profiles : []);
      }
      if (sRes.ok) {
        const sJson = await sRes.json();
        setSyncStatusData(sJson);
      }
    } catch (err) {
      console.error("Failed to load structured profiles/sync status:", err);
    } finally {
      setSyncPanelLoading(false);
    }
  };

  const handleBindAgentToKb = async (kbId: string, nextAgentId: string | null) => {
    setAgentBindSaving(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}`, {
        method: "PUT",
        headers: getAuthHeaders(),
        body: JSON.stringify({ agent_id: nextAgentId || null }),
      });
      if (res.ok) {
        const updated: DBKnowledgebase = await res.json();
        setKbList((prev) => prev.map((k) => (k.id === kbId ? updated : k)));
        setSelectedKb((prev) => (prev && prev.id === kbId ? updated : prev));
        toast.success(nextAgentId ? "Database bound to agent successfully." : "Agent binding cleared.");
      } else {
        const err = await res.json().catch(() => ({}));
        toast.error(err.detail || "Failed to update agent binding.");
      }
    } catch (err: any) {
      toast.error(err.message || "Network error updating agent binding.");
    } finally {
      setAgentBindSaving(false);
    }
  };

  const handleTriggerRecordSync = async (mode: "incremental" | "initial" | "reconcile", tableName?: string, schemaName = "public") => {
    if (!selectedKb) return;
    const targetTable = tableName || structuredProfiles[0]?.table_name || "ticket";
    const targetSchema = schemaName || structuredProfiles[0]?.schema_name || "public";
    setTriggerSyncLoading(mode);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/sync-records`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({
          mode,
          schema_name: targetSchema,
          table_name: targetTable,
          run_inline: true,
        }),
      });
      const json = await res.json().catch(() => ({}));
      if (res.ok) {
        toast.success(`Structured sync (${mode}) completed cleanly.`);
        await fetchStructuredProfilesAndSync(selectedKb.id);
      } else {
        toast.error(json.detail || `Sync (${mode}) failed.`);
      }
    } catch (err: any) {
      toast.error(err.message || "Failed to run structured record sync.");
    } finally {
      setTriggerSyncLoading(null);
    }
  };

  const handleSaveStructuredProfile = async () => {
    if (!selectedKb) return;
    if (!profileTableName.trim() || !profilePrimaryKey.trim()) {
      toast.error("Table name and Primary Key are required.");
      return;
    }
    setProfileSaving(true);
    try {
      const splitCsv = (val: string) =>
        val
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
      const payload = {
        schema_name: profileSchemaName.trim() || "public",
        table_name: profileTableName.trim(),
        primary_key: profilePrimaryKey.trim(),
        business_key: profileBusinessKey.trim() || profilePrimaryKey.trim(),
        status_column: profileStatusCol.trim() || undefined,
        subject_column: profileSubjectCol.trim() || undefined,
        description_columns: splitCsv(profileDescCols),
        resolution_columns: splitCsv(profileResCols),
        lifecycle_dates: {
          created_at: profileCreatedCol.trim() || undefined,
          updated_at: profileUpdatedCol.trim() || undefined,
        },
        pii_blocked_columns: splitCsv(profilePiiCols),
      };
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/structured-profiles`, {
        method: "PUT",
        headers: getAuthHeaders(),
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        toast.success("Structured Entity Profile saved!");
        setProfileModalOpen(false);
        await fetchStructuredProfilesAndSync(selectedKb.id);
      } else {
        const err = await res.json().catch(() => ({}));
        toast.error(err.detail || "Failed to save Structured Entity Profile.");
      }
    } catch (err: any) {
      toast.error(err.message || "Error saving Structured Entity Profile.");
    } finally {
      setProfileSaving(false);
    }
  };

  const handleSaveStatusMapping = async () => {
    if (!selectedKb || !statusMapTargetTable) return;
    let parsedMapping: Record<string, any>;
    try {
      parsedMapping = JSON.parse(statusMapJson);
    } catch {
      toast.error("Invalid JSON in status mapping editor.");
      return;
    }
    setStatusMapSaving(true);
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/structured-profiles/${encodeURIComponent(statusMapTargetTable)}/status-mapping`,
        {
          method: "PUT",
          headers: getAuthHeaders(),
          body: JSON.stringify({
            schema_name: statusMapTargetSchema || "public",
            status_mapping_version: statusMapVersion.trim() || "v1",
            status_mapping: parsedMapping,
          }),
        }
      );
      const json = await res.json().catch(() => ({}));
      if (res.ok) {
        toast.success(`Status mapping updated (${json.recomputed_count ?? 0} local records recomputed).`);
        setStatusMapModalOpen(false);
        await fetchStructuredProfilesAndSync(selectedKb.id);
      } else {
        toast.error(json.detail || "Failed to update status mapping.");
      }
    } catch (err: any) {
      toast.error(err.message || "Error updating status mapping.");
    } finally {
      setStatusMapSaving(false);
    }
  };

  const fetchKnowledgebases = async () => {
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases`, {
        headers: getAuthHeaders(),
      });
      if (res.ok) {
        const json = await res.json();
        const data = json.data || [];
        setKbList(data);
        if (data.length > 0) {
          const savedId = typeof window !== "undefined" ? sessionStorage.getItem("selected_db_kb_id") : null;
          const matched = savedId ? data.find((d: DBKnowledgebase) => d.id === savedId) : null;
          setSelectedKb(matched || data[0]);
        }
      } else {
        toast.error("Failed to load database knowledgebases.");
      }
    } catch (err) {
      console.error(err);
      toast.error("Network error while loading knowledgebases.");
    } finally {
      setLoading(false);
    }
  };

  const fetchMetricsAndHealth = async (kbId: string) => {
    setMetricsLoading(true);
    try {
      const [mRes, hRes] = await Promise.all([
        fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/metrics`, { headers: getAuthHeaders() }),
        fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/health`, { headers: getAuthHeaders() }),
      ]);
      if (mRes.ok) {
        const mJson = await mRes.json();
        setMetricsData(mJson.data);
      }
      if (hRes.ok) {
        const hJson = await hRes.json();
        setHealthData(hJson);
      }
    } catch (err) {
      console.error("Failed to load metrics/health:", err);
    } finally {
      setMetricsLoading(false);
    }
  };

  const fetchAuditLogs = async (kbId: string, page = 1, status = "ALL") => {
    setAuditLoading(true);
    try {
      const offset = (page - 1) * 20;
      let url = `${API_BASE_URL}/database-knowledgebases/${kbId}/audit-logs?limit=20&offset=${offset}`;
      if (status !== "ALL") {
        url += `&final_status=${status}`;
      }
      const res = await fetch(url, { headers: getAuthHeaders() });
      if (res.ok) {
        const json = await res.json();
        setAuditLogs(json.items || []);
        setAuditTotal(json.total || 0);
        setAuditPage(page);
      }
    } catch (err) {
      console.error("Failed to load audit logs:", err);
    } finally {
      setAuditLoading(false);
    }
  };

  useEffect(() => {
    fetchKnowledgebases();
    fetchAgentsList();
  }, []);

  useEffect(() => {
    if (kbList.length > 0) {
      kbList.forEach((kb) => {
        pollPipelineStatus(kb.id);
      });
    }
  }, [kbList.map((k) => k.id).join(",")]);

  useEffect(() => {
    if (selectedKb) {
      fetchMetricsAndHealth(selectedKb.id);
      fetchAuditLogs(selectedKb.id, 1, auditStatusFilter);
      fetchStructuredProfilesAndSync(selectedKb.id);
      setDuckdbTargetAgentId(selectedKb.agent_id || undefined);
      setSelectedSourceTableKey(undefined);
      fetchSourceTablesAndDuckDB(selectedKb.id);
    }
    if (selectedKb?.id) {
      fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/schema`, {
        headers: getAuthHeaders(),
      })
        .then((res) => (res.ok ? res.json() : null))
        .then((json) => {
          if (json) {
            const raw = json.schema_data || json;
            const tbls: string[] = [];
            if (raw.schemas) {
              Object.values(raw.schemas).forEach((s: any) => {
                if (s && s.tables) {
                  tbls.push(...Object.keys(s.tables));
                }
              });
            } else if (raw.tables) {
              tbls.push(...Object.keys(raw.tables));
            }
            if (tbls.length > 0) {
              setAllDbTablesList(Array.from(new Set(tbls)).sort());
            }
          }
        })
        .catch((e) => console.warn("Failed to load schema for search:", e));
    }
  }, [selectedKb?.id]);

  const handleTestConnection = async () => {
    setTestLoading(true);
    setTestResult(null);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/test-connection-adhoc`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({
          db_type: formDbType,
          host: formHost,
          port: formPort,
          database_name: formDbName,
          username: formUser,
          password: formPassword,
          ssl_mode: formSsl,
          connection_timeout: formTimeout,
        }),
      });
      const data = await res.json();
      if (res.ok && data.success) {
        setTestResult({
          success: true,
          latency_ms: data.latency_ms,
          message: `Connected successfully (${data.latency_ms?.toFixed(1)} ms).`,
        });
        toast.success(`Connection verified (${data.latency_ms?.toFixed(1)} ms)`);
      } else {
        setTestResult({
          success: false,
          message: data.error_message || "Connection failed. Please check host, port, credentials, and SSL mode.",
        });
        toast.error("Connection failed.");
      }
    } catch (err: any) {
      setTestResult({ success: false, message: err.message || "Network error" });
      toast.error("Connection test failed.");
    } finally {
      setTestLoading(false);
    }
  };

  const handleSaveConnection = async () => {
    if (!formName.trim()) {
      toast.error("Please provide a database knowledgebase name.");
      return;
    }
    setSaveLoading(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({
          name: formName,
          description: formDesc,
          agent_id: formAgentId || null,
          connection: {
            db_type: formDbType,
            host: formHost,
            port: formPort,
            database_name: formDbName,
            username: formUser,
            password: formPassword,
            ssl_mode: formSsl,
            connection_timeout: formTimeout,
          },
        }),
      });
      if (res.ok) {
        toast.success("Database Knowledgebase registered successfully!");
        setModalOpen(false);
        await fetchKnowledgebases();
      } else {
        const err = await res.json();
        toast.error(err.detail || "Failed to create database knowledgebase.");
      }
    } catch (err: any) {
      toast.error(err.message || "Failed to create database knowledgebase.");
    } finally {
      setSaveLoading(false);
    }
  };

  const handleSyncSchema = async (kbId: string) => {
    setLoading(true);
    setPipelineProgressMap((prev) => ({
      ...prev,
      [kbId]: {
        is_active: true,
        progress_percent: 5,
        current_stage_label: "Introspecting schema and catalogs...",
        status: "running",
      },
    }));
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/introspect`, {
        method: "POST",
        headers: getAuthHeaders(),
      });
      if (res.ok) {
        toast.success("Database schema synchronized! Starting Phase 2 knowledge processing...");
        await fetchKnowledgebases();
        try {
          fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/knowledge/pipeline/run?force_recompute=true&run_inline=false`, {
            method: "POST",
            headers: getAuthHeaders(),
          }).catch(() => { });
        } catch { }
        pollPipelineStatus(kbId);
      } else {
        const err = await res.json().catch(() => ({}));
        const rawMsg = typeof err.detail === "string" ? err.detail : "";
        const friendlyMsg =
          rawMsg && (rawMsg.includes("timed out") || rawMsg.includes("Cannot reach") || rawMsg.includes("Failed to connect") || rawMsg.includes("TooManyConnectionsError") || rawMsg.includes("clients already"))
            ? (rawMsg.includes("clients already") ? "Target database connection limit reached ('too many clients'). Please check active connections." : "Cannot reach the database server. Please check your network and database credentials.")
            : (rawMsg || "Cannot reach the database server. Please check your network and database credentials.");
        toast.error(friendlyMsg);
        setPipelineProgressMap((prev) => ({
          ...prev,
          [kbId]: {
            is_active: false,
            progress_percent: 0,
            current_stage_label: "Introspection failed",
            status: "failed",
          },
        }));
      }
    } catch (err: any) {
      toast.error(err.message || "Schema introspection error.");
      setPipelineProgressMap((prev) => ({
        ...prev,
        [kbId]: {
          is_active: false,
          progress_percent: 0,
          current_stage_label: "Introspection error",
          status: "failed",
        },
      }));
    } finally {
      setLoading(false);
    }
  };

  const confirmDeleteDatabase = (kb: DBKnowledgebase) => {
    Modal.confirm({
      title: (
        <div className="flex items-center gap-2 text-red-500 font-semibold text-base">
          <DeleteOutlined />
          <span>Delete Connected Database</span>
        </div>
      ),
      content: (
        <div className="py-2">
          <p className="text-sm text-[var(--app-text)] font-medium">
            Are you sure you want to delete &quot;{kb.name}&quot;?
          </p>
          <p className="text-xs text-gray-400 mt-2 leading-relaxed">
            This action will disconnect the database from GraphMind, remove its catalog registration, and delete its indexed canonical schema snapshot.
          </p>
        </div>
      ),
      okText: "Delete Database",
      okButtonProps: { danger: true },
      cancelText: "Cancel",
      onOk: async () => {
        try {
          const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kb.id}`, {
            method: "DELETE",
            headers: getAuthHeaders(),
          });
          if (res.ok) {
            toast.success(`Database "${kb.name}" deleted successfully.`);
            const updatedList = kbList.filter((item) => item.id !== kb.id);
            setKbList(updatedList);
            if (selectedKb?.id === kb.id) {
              setSelectedKb(updatedList.length > 0 ? updatedList[0] : null);
            }
          } else {
            const err = await res.json().catch(() => ({}));
            toast.error(err.detail || "Failed to delete database.");
          }
        } catch (err: any) {
          console.error("Delete database error:", err);
          toast.error(err.message || "Network error while deleting database.");
        }
      },
    });
  };

  const handleViewSchema = async (kbId: string) => {
    setSchemaLoading(true);
    setSchemaModalOpen(true);
    setSchemaData(null);
    setSchemaSearchQuery("");
    fetchColumnMappings(kbId);
    fetchSemanticMetrics(kbId);
    fetchApprovedJoins(kbId);
    fetchUnmatchedTerms(kbId);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/schema`, {
        headers: getAuthHeaders(),
      });
      if (res.ok) {
        const json = await res.json();
        const rawSchema = json.schema_data || json;

        // Aggregate tables across all schemas (public, etc.)
        let tablesDict: Record<string, any> = {};
        if (rawSchema.schemas) {
          for (const s of Object.values(rawSchema.schemas) as any[]) {
            if (s && s.tables) {
              tablesDict = { ...tablesDict, ...s.tables };
            }
          }
        }

        // Normalize columns (convert dict to array if needed)
        const normalizedTables: Record<string, any> = {};
        for (const [tblName, tblObj] of Object.entries(tablesDict) as any[]) {
          const rawCols = tblObj.columns || {};
          const colList = Array.isArray(rawCols) ? rawCols : Object.values(rawCols);
          normalizedTables[tblName] = {
            ...tblObj,
            columns: colList,
          };
        }

        const normalizedData: SchemaResponse = {
          database_name: rawSchema.database_name || "Database",
          database_type: rawSchema.database_type || "postgresql",
          fingerprint: json.schema_version || rawSchema.fingerprint || "",
          introspected_at: json.introspected_at || rawSchema.introspected_at || "",
          summary: rawSchema.summary || {
            table_count: Object.keys(normalizedTables).length,
            column_count: Object.values(normalizedTables).reduce(
              (acc: number, t: any) => acc + (t.columns?.length || 0),
              0
            ),
            foreign_key_count: 0,
            relationship_count: 0,
          },
          schemas: {
            public: {
              schema_name: "public",
              tables: normalizedTables,
            },
          },
        };

        setSchemaData(normalizedData);
      } else {
        toast.error("No canonical schema snapshot found. Please sync schema first.");
      }
    } catch (err) {
      console.error(err);
      toast.error("Failed to load schema.");
    } finally {
      setSchemaLoading(false);
    }
  };

  const handleSaveCustomMappings = async (mappings: Array<{ sourceTable: string; sourceColumn: string; targetTable: string; targetColumn: string }>) => {
    if (!selectedKb?.id) return;
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/user-mappings`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({ mappings }),
      });
      if (res.ok) {
        toast.success("Relationships saved to database and pipeline updated!");
        handleViewSchema(selectedKb.id);
      } else {
        const errJson = await res.json().catch(() => ({}));
        toast.error(errJson.detail || "Failed to save mappings to database.");
      }
    } catch (err) {
      console.error("Error saving user mappings:", err);
      toast.error("Failed to persist mappings to backend.");
    }
  };

  const handleDownloadSchema = (format: "json" | "sql" = "json") => {
    if (!schemaData) {
      toast.error("No schema data available to download.");
      return;
    }

    const dbName = (schemaData.database_name || "database").toLowerCase().replace(/[^a-z0-9_]/g, "_");
    const version = (schemaData.fingerprint || "snapshot").substring(0, 8);

    if (format === "json") {
      const jsonString = JSON.stringify(schemaData, null, 2);
      const blob = new Blob([jsonString], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `schema_${dbName}_${version}.json`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      toast.success("Full schema snapshot exported as JSON.");
    } else if (format === "sql") {
      let ddl = `-- Canonical Schema DDL for ${schemaData.database_name || "database"}\n`;
      ddl += `-- Engine: ${schemaData.database_type || "PostgreSQL"}\n`;
      ddl += `-- Introspected at: ${schemaData.introspected_at || new Date().toISOString()}\n`;
      ddl += `-- Fingerprint: ${schemaData.fingerprint}\n\n`;

      const tables = Object.values(schemaData.schemas?.public?.tables || {});
      for (const tbl of tables as any[]) {
        ddl += `CREATE TABLE IF NOT EXISTS "${tbl.table_name}" (\n`;
        const cols = Array.isArray(tbl.columns) ? tbl.columns : Object.values(tbl.columns || {});
        const colDefs = cols.map((col: any) => {
          let def = `  "${col.name}" ${col.data_type.toUpperCase()}`;
          if (!col.is_nullable) def += " NOT NULL";
          if (col.is_primary_key) def += " PRIMARY KEY";
          return def;
        });
        if (tbl.foreign_keys && tbl.foreign_keys.length > 0) {
          for (const fk of tbl.foreign_keys) {
            const srcCols = (fk.constrained_columns || []).map((c: string) => `"${c}"`).join(", ");
            const refCols = (fk.referred_columns || []).map((c: string) => `"${c}"`).join(", ");
            colDefs.push(`  FOREIGN KEY (${srcCols}) REFERENCES "${fk.referred_table}" (${refCols})`);
          }
        }
        ddl += colDefs.join(",\n");
        ddl += `\n);\n\n`;
      }

      const blob = new Blob([ddl], { type: "text/plain" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `schema_${dbName}_${version}.sql`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      toast.success("Full schema DDL script exported as SQL.");
    }
  };

  const handleCancelQuery = () => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    setIsCancelled(true);
    setQueryLoading(false);
    setVisualizationLoading(false);
    toast("Query cancelled by user.", { icon: "🛑" });
  };

  const handleUpdateTurnVisualization = useCallback((turnId: string, viz: VisualizationResponse | null) => {
    setChatTurns((prev) =>
      prev.map((t) =>
        t.id === turnId ? { ...t, visualization: viz, answer: { ...t.answer, visualization: viz } } : t
      )
    );
  }, []);

  useEffect(() => {
    if (queryLoading || disambiguationData) {
      isAtBottomRef.current = true;
    }
    if (isAtBottomRef.current) {
      bottomRef.current?.scrollIntoView({ behavior: queryLoading ? "auto" : "smooth" });
    }
  }, [chatTurns, queryLoading, streamEvents.length, disambiguationData, streamError, isCancelled, activePendingQuery]);

  const handleSelectDisambiguation = (option: any) => {
    const mergeResolved = (newEnt: any) => {
      const next = [
        ...activeResolvedEntities.filter(
          (e) =>
            !(
              e.type === newEnt.type &&
              e.table === newEnt.table &&
              e.column === newEnt.column &&
              (e.original_term || e.matched_term || "") === (newEnt.original_term || newEnt.matched_term || "")
            )
        ),
        newEnt,
      ];
      setActiveResolvedEntities(next);
      return next;
    };

    const preservedTables = activeSelectedTables.length > 0 ? activeSelectedTables : undefined;
    const activeQ = activePendingQuery || userQuery;

    if (disambiguationData?.entity_type === "column_value" || option.type === "column_value") {
      const ctx = disambiguationData?.disambiguation_context || {};
      const tbl = option.table || ctx.table;
      const col = option.column || ctx.column;
      const origTerm = option.original_term || ctx.original_term;
      const val = option.value ?? option.name;
      const nextResolved = mergeResolved({
        type: "column_value",
        id: option.id,
        table: tbl,
        column: col,
        original_term: origTerm,
        value: val,
        matched_value: val,
        save_to_knowledge: true,
      });
      setDisambiguationData(null);
      handleRunQuery(activeQ, nextResolved, preservedTables, activeExecutionStrategy);
      return;
    }

    if (disambiguationData?.entity_type === "column" || option.type === "column") {
      const nextResolved = mergeResolved({
        type: "column",
        table: option.table,
        column: option.column,
        matched_term: option.matched_term || (disambiguationData as any)?.matched_term,
        save_synonym: true,
      });
      setDisambiguationData(null);
      handleRunQuery(activeQ, nextResolved, preservedTables, activeExecutionStrategy);
      return;
    }

    if (disambiguationData?.entity_type === "value" || option.type === "value") {
      const nextResolved = mergeResolved({
        type: "value",
        table: option.table,
        column: option.column,
        stored_value: option.stored_value,
        matched_term: option.matched_term || (disambiguationData as any)?.matched_term,
        save_synonym: true,
      });
      setDisambiguationData(null);
      handleRunQuery(activeQ, nextResolved, preservedTables, activeExecutionStrategy);
      return;
    }

    const isTable =
      disambiguationData?.entity_type === "table" ||
      (disambiguationData?.entity_type !== "column_value" &&
        (Boolean(option.table_name) || (Boolean(option.table) && !option.column)));
    const tblName = option.table_name || option.table || (typeof option.id === "string" ? option.id : null);
    setDisambiguationData(null);
    if (isTable && tblName) {
      handleRunQuery(
        activeQ,
        activeResolvedEntities.length > 0 ? activeResolvedEntities : undefined,
        [tblName],
        activeExecutionStrategy
      );
    } else {
      const nextResolved = mergeResolved(option);
      handleRunQuery(activeQ, nextResolved, preservedTables, activeExecutionStrategy);
    }
  };

  const handleRunQuery = async (
    queryText?: string,
    explicitResolvedEntities?: any[],
    explicitSelectedTables?: string[],
    explicitStrategy?: "separate" | "union"
  ) => {
    const q =
      queryText ||
      userQuery ||
      ((explicitResolvedEntities?.length || explicitSelectedTables?.length)
        ? activePendingQuery || recentQueries[0] || ""
        : "");
    if (!q.trim()) {
      toast.error("Please enter a question.");
      return;
    }
    if (!selectedKb) {
      toast.error("Please select a database knowledgebase first.");
      return;
    }

    if (pendingSessionSaveRef.current) {
      try {
        await pendingSessionSaveRef.current;
      } catch {
        // Ignore previous save failure
      }
    }

    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
    }

    const controller = new AbortController();
    abortControllerRef.current = controller;

    const trimmedQuery = q.trim();
    const runTurnId = createTurnId();
    const runEpoch = workspaceEpochRef.current;
    activeRunTurnIdRef.current = runTurnId;
    pendingVizRef.current = null;
    activeStreamEventsRef.current = [];
    isAtBottomRef.current = true;

    setActivePendingQuery(trimmedQuery);
    setRecentQueries((prev) => [trimmedQuery, ...prev.filter((item) => item !== trimmedQuery)]);
    setUserQuery("");
    setQueryLoading(true);
    setVisualizationLoading(false);
    setStreamEvents([]);
    setStreamError(null);
    setIsCancelled(false);

    if (!explicitResolvedEntities && !explicitSelectedTables) {
      setDisambiguationData(null);
      setActiveSelectedTables([]);
      setActiveExecutionStrategy(undefined);
      setActiveResolvedEntities([]);
    } else {
      if (explicitSelectedTables && explicitSelectedTables.length > 0) {
        setActiveSelectedTables(explicitSelectedTables);
        setActiveExecutionStrategy(explicitStrategy);
      }
      if (explicitResolvedEntities) {
        setActiveResolvedEntities(explicitResolvedEntities);
      }
    }

    const conversationHistory = chatTurns.slice(-10).map((t) => ({
      question: t.question,
      sql_query:
        t.answer?.generation_metadata?.sql ||
        t.answer?.pipeline_trace?.sql_generation?.candidate_sql ||
        null,
      answer_text: t.answer?.answer_text || null,
    }));

    const chartEnabledForRun = isChartEnabled;
    const parsedLimit = Number.parseInt(rowLimitValue, 10);
    const effectiveRowLimit: number | "ALL" =
      rowLimitMode === "ALL"
        ? "ALL"
        : Number.isFinite(parsedLimit) && parsedLimit >= 1
          ? Math.min(10000, parsedLimit)
          : 50;
    try {
      const token = getCookie(AUTH_COOKIE_KEY);
      await DatabaseStreamClient.streamQuery({
        apiBaseUrl: API_BASE_URL,
        kbId: selectedKb.id,
        query: trimmedQuery,
        token: token || undefined,
        sessionId: activeChatSessionIdRef.current,
        conversationHistory: conversationHistory.length > 0 ? conversationHistory : undefined,
        useLlm: true,
        includeVisualization: chartEnabledForRun,
        rowLimit: effectiveRowLimit,
        resolvedEntities: explicitResolvedEntities,
        selectedTables: explicitSelectedTables,
        executionStrategy: explicitStrategy,
        abortSignal: controller.signal,
        onEvent: (event: DatabaseStreamEvent) => {
          activeStreamEventsRef.current = [...activeStreamEventsRef.current, event];
          setStreamEvents((prev) => [...prev, event]);
        },
        onDisambiguationRequired: (data) => {
          setDisambiguationData(data);
          setQueryLoading(false);
        },
        onAnswer: (answerData: any) => {
          const normEvidence = answerData.evidence || {};
          let parsedRows = answerData.rows || normEvidence.rows || [];
          let parsedCols = answerData.columns || normEvidence.columns || [];

          if ((!parsedRows || parsedRows.length === 0) && answerData.answer_text) {
            const parsed = parseMarkdownTable(answerData.answer_text);
            if (parsed.rows.length > 0) {
              parsedRows = parsed.rows;
              parsedCols = parsed.columns;
            }
          }

          const resolvedViz =
            (chartEnabledForRun && (answerData.visualization || pendingVizRef.current)) || null;
          const executionTimeMs =
            answerData.pipeline_trace?.execution?.execution_time_ms ??
            answerData.execution_time_ms ??
            answerData.generation_metadata?.execution_time_ms ??
            answerData.generation_metadata?.latency_ms ??
            null;

          const rawGenMeta =
            answerData.generation_metadata && typeof answerData.generation_metadata === "object"
              ? { ...answerData.generation_metadata }
              : {};
          const resolvedSqlQuery =
            rawGenMeta.sql ||
            answerData.pipeline_trace?.sql_generation?.candidate_sql ||
            answerData.sql_query ||
            answerData.sql ||
            null;
          if (resolvedSqlQuery && !rawGenMeta.sql) {
            rawGenMeta.sql = resolvedSqlQuery;
          }

          const resolvedTrace = mergeMaskingStageIntoTrace(
            answerData.pipeline_trace,
            resolvedViz?.masking_trace
          );

          const ans: GroundedAnswer = {
            query_id: answerData.query_id || "",
            database_knowledgebase_id: selectedKb.id,
            schema_version: answerData.schema_version || "",
            answer_text: answerData.answer_text || "",
            answer_type: answerData.answer_type || "NARRATIVE",
            grounding_status: answerData.grounding_status || "VERIFIED",
            verification_status: answerData.verification_status || "PASSED",
            source_columns: answerData.source_columns || parsedCols || [],
            row_count:
              answerData.row_count !== undefined
                ? answerData.row_count
                : parsedRows.length || normEvidence.row_count || 0,
            truncated: Boolean(answerData.truncated || normEvidence.truncated),
            warnings: answerData.warnings || [],
            generation_metadata: rawGenMeta,
            rows: parsedRows,
            columns: parsedCols,
            pipeline_trace: resolvedTrace,
            visualization: resolvedViz,
            execution_time_ms: executionTimeMs,
          };

          const turnId = answerData.query_id || runTurnId;
          activeRunTurnIdRef.current = turnId;
          const nowIso = new Date().toISOString();
          const completedTurn: DBChatTurn = {
            id: turnId,
            session_id: activeChatSessionIdRef.current,
            position: chatTurns.length,
            question: trimmedQuery,
            answer: ans,
            visualization: resolvedViz,
            streamEvents: [...activeStreamEventsRef.current],
            created_at: nowIso,
            time: new Date(nowIso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
          };

          setChatTurns((prev) => [...prev, completedTurn]);
          setActivePendingQuery(null);

          if (chartEnabledForRun && resolvedViz) {
            setVisualizationLoading(false);
          } else if (chartEnabledForRun && parsedRows.length > 0) {
            setVisualizationLoading(true);
          } else {
            setVisualizationLoading(false);
          }
          setQueryLoading(false);
          toast.success("Grounded database answer synthesized!");

          const savePromise = fetch(`${API_BASE_URL}/database-knowledgebases/${selectedKb.id}/chat-sessions`, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
            body: JSON.stringify({
              session_id: activeChatSessionIdRef.current,
              question: trimmedQuery,
              answer_text: ans.answer_text,
              sql_query: resolvedSqlQuery,
              columns: ans.columns,
              rows: ans.rows,
              row_count: ans.row_count,
              visualization: resolvedViz,
              grounding_status: ans.grounding_status,
              verification_status: ans.verification_status,
              execution_time_ms: executionTimeMs,
              warnings: ans.warnings,
              pipeline_trace: ans.pipeline_trace || null,
              generation_metadata: ans.generation_metadata || {},
            }),
          })
            .then((r) => (r.ok ? r.json() : null))
            .then((saved) => {
              if (saved?.session?.id) {
                setChatSessions((prev) => [
                  saved.session,
                  ...prev.filter((s) => s.id !== saved.session.id),
                ]);
                if (workspaceEpochRef.current === runEpoch) {
                  setActiveChatSessionId(saved.session.id);
                  activeChatSessionIdRef.current = saved.session.id;
                  setChatTurns((prev) =>
                    prev.map((t) =>
                      t.id === turnId
                        ? {
                            ...t,
                            id: saved.message?.id || t.id,
                            session_id: saved.session.id,
                          }
                        : t
                    )
                  );
                  if (saved.message?.id) {
                    activeRunTurnIdRef.current = saved.message.id;
                  }
                }
              }
            })
            .catch(() => {})
            .finally(() => {
              if (pendingSessionSaveRef.current === savePromise) {
                pendingSessionSaveRef.current = null;
              }
            });
          pendingSessionSaveRef.current = savePromise;
        },
        onVisualization: (vizData: VisualizationResponse) => {
          setVisualizationLoading(false);
          if (!chartEnabledForRun) {
            return;
          }
          pendingVizRef.current = vizData;
          const targetTurnId = activeRunTurnIdRef.current;
          if (targetTurnId) {
            setChatTurns((prev) =>
              prev.map((t) =>
                t.id === targetTurnId
                  ? {
                      ...t,
                      visualization: vizData,
                      answer: {
                        ...t.answer,
                        visualization: vizData,
                        pipeline_trace: mergeMaskingStageIntoTrace(
                          t.answer.pipeline_trace,
                          vizData.masking_trace
                        ),
                      },
                    }
                  : t
              )
            );
            setActiveTraceTurn((prev) =>
              prev && prev.id === targetTurnId
                ? {
                    ...prev,
                    visualization: vizData,
                    answer: {
                      ...prev.answer,
                      visualization: vizData,
                      pipeline_trace: mergeMaskingStageIntoTrace(
                        prev.answer.pipeline_trace,
                        vizData.masking_trace
                      ),
                    },
                  }
                : prev
            );
          }
        },
        onError: (err: any) => {
          setStreamError(`${err.code}: ${err.message}`);
          setQueryLoading(false);
          setVisualizationLoading(false);
          toast.error(err.message || "Query execution failed.");
        },
        onCancelled: () => {
          setIsCancelled(true);
          setQueryLoading(false);
          setVisualizationLoading(false);
        },
        onComplete: () => {
          setQueryLoading(false);
          setVisualizationLoading(false);
        },
      });
    } catch (err: any) {
      if (err.name !== "AbortError") {
        setStreamError(err.message || "Query streaming error.");
        toast.error(err.message || "Query execution failed.");
      }
      setQueryLoading(false);
      setVisualizationLoading(false);
    } finally {
      setVisualizationLoading(false);
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null;
      }
    }
  };

  const allSchemaTables = React.useMemo(() => {
    if (!schemaData?.schemas?.public?.tables) return [];
    return Object.values(schemaData.schemas.public.tables);
  }, [schemaData]);

  const filteredSchemaTables = React.useMemo(() => {
    if (!allSchemaTables.length) return [];
    if (!schemaSearchQuery.trim()) return allSchemaTables;
    const q = schemaSearchQuery.toLowerCase();
    return allSchemaTables.filter((tbl: any) => {
      const tName = tbl.table_name || "";
      if (tName.toLowerCase().includes(q)) return true;
      if (tbl.comment && tbl.comment.toLowerCase().includes(q)) return true;

      // Also filter by alternative table names / aliases
      const aliases = tableCustomNames[tName] || tableCustomNames[tName.toLowerCase()] || [];
      if (aliases.some((a: string) => a.toLowerCase().includes(q))) return true;

      const cols = Array.isArray(tbl.columns) ? tbl.columns : Object.values(tbl.columns || {});
      const tblColAliases = columnCustomNames[tName] || columnCustomNames[tName.toLowerCase()] || {};

      return cols.some(
        (c: any) => {
          if (c.name.toLowerCase().includes(q)) return true;
          if (c.comment && c.comment.toLowerCase().includes(q)) return true;
          const colAliases = tblColAliases[c.name] || tblColAliases[c.name.toLowerCase()] || [];
          return colAliases.some((ca: string) => ca.toLowerCase().includes(q));
        }
      );
    });
  }, [allSchemaTables, schemaSearchQuery, tableCustomNames, columnCustomNames]);

  const groupedChatSessions = React.useMemo(() => {
    return (["Today", "Yesterday", "Previous 7 Days", "Older"] as const)
      .map((bucket) => ({
        bucket,
        items: chatSessions.filter(
          (s) => getSessionDateBucket(s.last_message_at || s.updated_at || s.created_at) === bucket
        ),
      }))
      .filter((g) => g.items.length > 0);
  }, [chatSessions]);

  return (
    <div
      className={
        workspaceOpen
          ? "database-knowledge-page w-full h-[calc(100vh-96px)] overflow-hidden text-[var(--app-text)]"
          : "database-knowledge-page p-6 md:p-8 pb-36 max-w-[1600px] mx-auto min-h-screen text-[var(--app-text)]"
      }
    >
      {!workspaceOpen && (
        <>
      {/* Header Banner */}
      <div className="flex flex-col md:flex-row md:items-center justify-between gap-4 pb-6 border-b border-[var(--app-border)]">
        <div>
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-xl bg-teal-500/10 text-teal-500 flex items-center justify-center font-bold text-xl">
              <BsDatabaseFillGear style={{ fontSize: 22 }} />
            </div>
            <div>
              <Title level={2} style={{ margin: 0, color: "var(--app-text)" }}>
                Database Knowledgebase
              </Title>
              <Text style={{ color: "#8c8c8c" }}>
                Safe Read-Only Relational Intelligence & Semantic Grounded Synthesis
              </Text>
            </div>
          </div>
        </div>

        <Space>
          <PrivacyShieldBadge />
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={() => {
              setTestResult(null);
              setModalOpen(true);
            }}
            style={{
              backgroundColor: "var(--app-primary)",
              borderColor: "var(--app-primary)",
              height: 42,
              padding: "0 20px",
              borderRadius: 8,
              fontWeight: 600,
            }}
          >
            Connect Database
          </Button>
        </Space>
      </div>
          {/* Connected Databases Section Header */}
      <div className="flex items-center justify-between mt-6 mb-3">
        <div className="flex items-center gap-2">
          <span style={{ fontSize: 14.5, fontWeight: 750, color: "#1e293b" }}>
            Connected Databases
          </span>
          <span
            style={{
              fontSize: 11,
              fontWeight: 700,
              backgroundColor: "#f0fdfa",
              color: "#0f766e",
              border: "1px solid #99f6e4",
              padding: "1px 7px",
              borderRadius: 9999,
            }}
          >
            {kbList.length}
          </span>
        </div>
        <Button
          type="text"
          size="small"
          icon={<SyncOutlined spin={loading} style={{ fontSize: 11 }} />}
          onClick={fetchKnowledgebases}
          style={{ fontSize: 12, color: "#64748b", borderRadius: 6 }}
          className="hover:text-teal-600 hover:bg-teal-50"
        >
          Refresh
        </Button>
      </div>

      {/* Connected Databases Horizontal Card Grid (Agent Creation Style) */}
      <div className="mb-8">
        <div>
          {loading && kbList.length === 0 ? (
            <div className="py-12 text-center">
              <Spin size="large" />
              <Paragraph style={{ marginTop: 16, color: "#8c8c8c" }}>Loading databases...</Paragraph>
            </div>
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
              {kbList.map((kb) => {
                const isSelected = selectedKb?.id === kb.id;
                const isReady = kb.status === "introspected" || kb.status === "indexed";
                return (
                  <div
                    key={kb.id}
                    onClick={() => setSelectedKb(kb)}
                    style={{
                      borderRadius: 16,
                      border: isSelected ? "1.5px solid #0d9488" : "1px solid #e2e8f0",
                      background: isSelected
                        ? "linear-gradient(180deg, rgba(13, 148, 136, 0.04) 0%, #ffffff 100%)"
                        : "#ffffff",
                      boxShadow: isSelected
                        ? "0 8px 24px -4px rgba(13, 148, 136, 0.16), 0 0 0 1px rgba(13, 148, 136, 0.25)"
                        : "0 2px 8px -2px rgba(0, 0, 0, 0.04)",
                      padding: "22px 24px",
                      minHeight: 220,
                      display: "flex",
                      flexDirection: "column",
                      justifyContent: "space-between",
                      cursor: "pointer",
                      transition: "all 0.2s ease",
                      position: "relative",
                    }}
                    className="group hover:border-teal-500/80 hover:shadow-md"
                  >
                    {/* Active Selected Left Accent Bar */}
                    {isSelected && (
                      <div
                        style={{
                          position: "absolute",
                          left: 0,
                          top: 14,
                          bottom: 14,
                          width: 4,
                          backgroundColor: "#0d9488",
                          borderTopRightRadius: 4,
                          borderBottomRightRadius: 4,
                        }}
                      />
                    )}

                    {/* Top Header: Icon + Title + Status Pill + Delete */}
                    <div className="flex items-start justify-between gap-3">
                      <div className="flex items-start gap-2.5 min-w-0 flex-1">
                        {/* Database Badge Avatar */}
                        <div
                          style={{
                            width: 38,
                            height: 38,
                            borderRadius: 10,
                            background: isSelected
                              ? "linear-gradient(135deg, #0d9488 0%, #0f766e 100%)"
                              : "linear-gradient(135deg, #f1f5f9 0%, #e2e8f0 100%)",
                            color: isSelected ? "#ffffff" : "#475569",
                            display: "flex",
                            alignItems: "center",
                            justifyContent: "center",
                            flexShrink: 0,
                            boxShadow: isSelected ? "0 4px 10px rgba(13, 148, 136, 0.3)" : "none",
                            transition: "all 0.2s ease",
                          }}
                        >
                          <DatabaseOutlined style={{ fontSize: 17 }} />
                        </div>

                        <div className="min-w-0 flex-1">
                          <span
                            style={{
                              fontSize: 14,
                              fontWeight: 700,
                              color: isSelected ? "#0f766e" : "#1e293b",
                              display: "block",
                              lineHeight: 1.3,
                            }}
                            className="truncate"
                            title={kb.name}
                          >
                            {kb.name}
                          </span>
                          <span
                            style={{
                              fontSize: 11.5,
                              color: "#64748b",
                              display: "-webkit-box",
                              WebkitLineClamp: 2,
                              WebkitBoxOrient: "vertical",
                              overflow: "hidden",
                              marginTop: 3,
                              lineHeight: 1.45,
                            }}
                          >
                            {kb.description || "PostgreSQL Knowledgebase"}
                          </span>
                        </div>
                      </div>

                      {/* Top Right: Status Pill & Delete Button */}
                      <div className="flex items-center gap-1.5 shrink-0">
                        {pipelineProgressMap[kb.id]?.is_active ? (
                          <Tooltip
                            title={`${pipelineProgressMap[kb.id]?.current_stage_label || "Processing"} (${pipelineProgressMap[kb.id]?.progress_percent || 0}%)`}
                          >
                            <div
                              style={{
                                display: "inline-flex",
                                alignItems: "center",
                                gap: 5,
                                padding: "2px 7px 2px 4px",
                                borderRadius: 9999,
                                backgroundColor: "#f0fdfa",
                                border: "1px solid #99f6e4",
                                boxShadow: "0 1px 3px rgba(13, 148, 136, 0.12)",
                              }}
                            >
                              <Progress
                                type="circle"
                                percent={pipelineProgressMap[kb.id]?.progress_percent || 0}
                                size={20}
                                strokeColor={{ "0%": "#14b8a6", "100%": "#0d9488" }}
                                trailColor="#e2e8f0"
                                strokeWidth={14}
                                showInfo={false}
                              />
                              <span
                                style={{
                                  fontSize: 10.5,
                                  fontWeight: 700,
                                  color: "#0f766e",
                                  fontFamily: "ui-monospace, monospace",
                                }}
                              >
                                {pipelineProgressMap[kb.id]?.progress_percent || 0}%
                              </span>
                            </div>
                          </Tooltip>
                        ) : (
                          <span
                            style={{
                              fontSize: 10,
                              fontWeight: 700,
                              letterSpacing: "0.5px",
                              padding: "2px 7px",
                              borderRadius: 9999,
                              backgroundColor: isReady ? "#ecfdf5" : "#f0f9ff",
                              color: isReady ? "#047857" : "#0369a1",
                              border: isReady ? "1px solid #a7f3d0" : "1px solid #bae6fd",
                              display: "inline-flex",
                              alignItems: "center",
                              gap: 4,
                              textTransform: "uppercase",
                            }}
                          >
                            <span
                              style={{
                                width: 5,
                                height: 5,
                                borderRadius: "50%",
                                backgroundColor: isReady ? "#10b981" : "#0ea5e9",
                              }}
                            />
                            {kb.status}
                          </span>
                        )}

                        {!pipelineProgressMap[kb.id]?.is_active && (
                          <Button
                            size="small"
                            icon={<SyncOutlined style={{ fontSize: 10 }} />}
                            onClick={(e) => {
                              e.stopPropagation();
                              handleSyncSchema(kb.id);
                            }}
                            style={{
                              borderRadius: 9999,
                              fontSize: 10.5,
                              fontWeight: 600,
                              borderColor: "#cbd5e1",
                              backgroundColor: "#ffffff",
                              color: "#334155",
                              height: 22,
                              padding: "0 8px",
                            }}
                            className="hover:border-teal-500 hover:text-teal-600"
                          >
                            Sync Now
                          </Button>
                        )}

                        <Tooltip title="Delete Database">
                          <Button
                            danger
                            type="text"
                            size="small"
                            icon={<DeleteOutlined style={{ fontSize: 12 }} />}
                            style={{
                              color: "#94a3b8",
                              borderRadius: 8,
                              padding: "4px",
                              height: 26,
                              width: 26,
                              display: "flex",
                              alignItems: "center",
                              justifyContent: "center",
                            }}
                            className="hover:text-red-500 hover:bg-red-50"
                            onClick={(e) => {
                              e.stopPropagation();
                              confirmDeleteDatabase(kb);
                            }}
                          />
                        </Tooltip>
                      </div>
                    </div>

                    {/* Metadata Row: Engine & Fingerprint */}
                    <div
                      style={{
                        marginTop: 12,
                        paddingTop: 10,
                        borderTop: "1px dashed #e2e8f0",
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        fontSize: 11,
                      }}
                    >
                      <span
                        style={{
                          fontFamily: "ui-monospace, monospace",
                          fontWeight: 600,
                          color: "#475569",
                          backgroundColor: "#f8fafc",
                          border: "1px solid #e2e8f0",
                          padding: "2px 8px",
                          borderRadius: 6,
                          display: "inline-flex",
                          alignItems: "center",
                          gap: 4,
                          fontSize: 10.5,
                        }}
                      >
                        <span style={{ width: 4, height: 4, borderRadius: "50%", backgroundColor: "#0d9488" }} />
                        ENGINE: {kb.database_type.toUpperCase()}
                      </span>

                      {kb.agent_id && (
                        <Tag color="geekblue" style={{ margin: 0, fontSize: 10, borderRadius: 6, fontWeight: 600 }}>
                          Agent: {agentsList.find((a) => a.id === kb.agent_id)?.name || "Bound"}
                        </Tag>
                      )}

                      {kb.schema_version && (
                        <Tooltip title={`Fingerprint: ${kb.schema_version}`}>
                          <span
                            style={{
                              fontFamily: "ui-monospace, monospace",
                              fontSize: 10.5,
                              fontWeight: 600,
                              color: "#0f766e",
                              backgroundColor: "#f0fdfa",
                              border: "1px solid #ccfbf1",
                              padding: "2px 7px",
                              borderRadius: 6,
                            }}
                          >
                            v:{kb.schema_version.substring(0, 8)}
                          </span>
                        </Tooltip>
                      )}
                    </div>

                    {/* Action Buttons: Explore Schema & Chat */}
                    <div style={{ marginTop: 12, display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8 }}>
                      <Button
                        size="small"
                        icon={<TableOutlined style={{ fontSize: 11 }} />}
                        onClick={(e) => {
                          e.stopPropagation();
                          handleViewSchema(kb.id);
                        }}
                        style={{
                          borderRadius: 8,
                          fontSize: 11.5,
                          fontWeight: 700,
                          backgroundColor: "#f0fdfa",
                          borderColor: "#99f6e4",
                          color: "#0f766e",
                          height: 30,
                        }}
                        className="hover:bg-teal-100 hover:border-teal-400"
                      >
                        Explore Schema
                      </Button>
                      <Button
                        type="primary"
                        size="small"
                        icon={
                          <svg
                            width="12"
                            height="12"
                            viewBox="0 0 24 24"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2.2"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                          >
                            <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
                          </svg>
                        }
                        onClick={(e) => {
                          e.stopPropagation();
                          if (typeof window !== "undefined") {
                            sessionStorage.setItem("selected_db_kb_id", kb.id);
                          }
                          setSelectedKb(kb);
                          setWorkspaceOpen(true);
                          router.push("/dashboard/database-knowledge/chat");
                        }}
                        style={{
                          borderRadius: 8,
                          fontSize: 11.5,
                          fontWeight: 700,
                          backgroundColor: "#0d9488",
                          borderColor: "#0d9488",
                          color: "#ffffff",
                          height: 30,
                        }}
                        className="hover:bg-teal-700"
                      >
                        Chat
                      </Button>
                    </div>
                  </div>
                );
              })}

              {/* Dashed "+ Connect Database" Card (Agent Creation Style) */}
              <div
                onClick={() => setModalOpen(true)}
                style={{
                  borderRadius: 16,
                  border: "1.5px dashed #cbd5e1",
                  background: "rgba(255, 255, 255, 0.55)",
                  minHeight: 220,
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "center",
                  justifyContent: "center",
                  gap: 10,
                  cursor: "pointer",
                  transition: "all 0.2s ease",
                }}
                className="hover:border-teal-500 hover:bg-teal-50/40 group"
              >
                <div
                  style={{
                    width: 42,
                    height: 42,
                    borderRadius: "50%",
                    border: "1px solid #e2e8f0",
                    background: "#ffffff",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    color: "#64748b",
                  }}
                  className="group-hover:border-teal-400 group-hover:text-teal-600"
                >
                  <PlusOutlined style={{ fontSize: 16 }} />
                </div>
                <span
                  style={{
                    fontSize: 12,
                    fontWeight: 700,
                    letterSpacing: "0.08em",
                    color: "#334155",
                    textTransform: "uppercase",
                  }}
                >
                  Connect Database
                </span>
              </div>
            </div>
          )}
        </div>
      </div>
        </>
      )}

      {workspaceOpen && (
        <>

      {/* Active Database Workspace (Full Width) */}
      <div className="w-full">
        {/* Query & Grounded Answer Agent */}
        <div className="flex flex-col gap-6">
          {selectedKb ? (
            <>
              <Tabs
                activeKey={activeTab}
                renderTabBar={() => <></>}
                style={{ margin: 0 }}
                onChange={(key) => {
                  setActiveTab(key);
                  if (key === "telemetry" && selectedKb) {
                    fetchMetricsAndHealth(selectedKb.id);
                  } else if (key === "audit" && selectedKb) {
                    fetchAuditLogs(selectedKb.id, 1, auditStatusFilter);
                  } else if (key === "sync" && selectedKb) {
                    fetchStructuredProfilesAndSync(selectedKb.id);
                  } else if (key === "duckdb" && selectedKb) {
                    fetchSourceTablesAndDuckDB(selectedKb.id);
                  }
                }}
                items={[
                  {
                    key: "query",
                    label: (
                      <span style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 650, fontSize: 13 }}>
                        <SearchOutlined style={{ color: activeTab === "query" ? "#0d6e65" : "#94a3b8" }} />
                        Natural Language Query Agent
                      </span>
                    ),
                    children: (
                      <div className="flex flex-col lg:flex-row h-[calc(100vh-96px)] overflow-hidden">
                        {/* Desktop Collapsible Sidebar */}
                        <aside
                          className={`hidden lg:flex flex-col shrink-0 border-r border-slate-200 bg-white transition-all duration-200 overflow-hidden ${
                            desktopSidebarOpen ? "w-[272px]" : "w-0 border-r-0"
                          }`}
                        >
                          {desktopSidebarOpen && (
                            <DatabaseChatSidebar
                              groupedChatSessions={groupedChatSessions}
                              totalSessionsCount={chatSessions.length}
                              activeChatSessionId={activeChatSessionId}
                              editingSessionId={editingSessionId}
                              editingSessionTitle={editingSessionTitle}
                              renamingSessionId={renamingSessionId}
                              onStartNewChat={handleStartNewChat}
                              onLoadSession={handleLoadChatSession}
                              onStartRename={(sess) => {
                                setEditingSessionId(sess.id);
                                setEditingSessionTitle(sess.title || "");
                              }}
                              onChangeEditingTitle={setEditingSessionTitle}
                              onSubmitRename={handleRenameChatSession}
                              onCancelRename={() => {
                                setEditingSessionId(null);
                                setEditingSessionTitle("");
                              }}
                              onDeleteSession={handleDeleteChatSession}
                            />
                          )}
                        </aside>

                        {/* Mobile Session History Drawer */}
                        <Drawer
                          zIndex={10000}
                          placement="left"
                          open={mobileSidebarOpen}
                          onClose={() => setMobileSidebarOpen(false)}
                          size={280}
                          closeIcon={null}
                          styles={{ body: { padding: 0, height: "100%" } }}
                        >
                          <DatabaseChatSidebar
                            groupedChatSessions={groupedChatSessions}
                            totalSessionsCount={chatSessions.length}
                            activeChatSessionId={activeChatSessionId}
                            editingSessionId={editingSessionId}
                            editingSessionTitle={editingSessionTitle}
                            renamingSessionId={renamingSessionId}
                            onStartNewChat={handleStartNewChat}
                            onLoadSession={handleLoadChatSession}
                            onStartRename={(sess) => {
                              setEditingSessionId(sess.id);
                              setEditingSessionTitle(sess.title || "");
                            }}
                            onChangeEditingTitle={setEditingSessionTitle}
                            onSubmitRename={handleRenameChatSession}
                            onCancelRename={() => {
                              setEditingSessionId(null);
                              setEditingSessionTitle("");
                            }}
                            onDeleteSession={handleDeleteChatSession}
                          />
                        </Drawer>

                        {/* Right Main Area: Header + Scrollable Results + Pinned Bottom Chat Box */}
                        <div
                          className="flex-1 flex flex-col min-w-0 overflow-hidden"
                          style={{
                            backgroundImage: "radial-gradient(#cbd5e1 1px, transparent 1px)",
                            backgroundSize: "24px 24px",
                          }}
                        >
                          {/* Top Chat Bar (Sidebar toggle + active KB + Mobile New Query) */}
                          <div className="w-full px-4 md:px-6 py-2.5 border-b border-slate-200/80 bg-white/85 backdrop-blur-md flex items-center justify-between gap-2 shrink-0 z-10">
                            <div className="flex items-center gap-2 min-w-0">
                              <Button
                                type="text"
                                icon={<MenuOutlined />}
                                onClick={() => {
                                  if (typeof window !== "undefined" && window.innerWidth >= 1024) {
                                    setDesktopSidebarOpen((prev) => !prev);
                                  } else {
                                    setMobileSidebarOpen((prev) => !prev);
                                  }
                                }}
                                className="hover:bg-slate-100 rounded-lg"
                                title="Toggle chat history"
                              />
                              <span className="font-bold text-sm text-slate-800 truncate">
                                Database Chat
                              </span>
                              <span className="hidden sm:inline-block text-[11px] font-semibold px-2.5 py-0.5 rounded-full bg-teal-50 text-teal-700 border border-teal-200 truncate max-w-[220px]">
                                {selectedKb.name} • {selectedKb.database_type?.toUpperCase() || "DB"}
                              </span>
                            </div>

                            <div className="flex items-center gap-2 shrink-0">
                              {activeChatSessionId && (
                                <span className="hidden md:inline-block text-[11px] text-slate-500 font-medium truncate max-w-[200px]">
                                  {chatSessions.find((s) => s.id === activeChatSessionId)?.title || "Active Session"}
                                </span>
                              )}
                              <Button
                                size="small"
                                onClick={handleStartNewChat}
                                className="lg:hidden"
                                style={{
                                  borderRadius: 8,
                                  borderColor: "#0d9488",
                                  color: "#0f766e",
                                  backgroundColor: "#ecfdf5",
                                  fontWeight: 600,
                                  fontSize: 12,
                                }}
                              >
                                + New Query
                              </Button>
                            </div>
                          </div>

                          <div className="flex-1 flex flex-col justify-between gap-3 min-w-0 p-4 md:p-5 overflow-hidden">
                          {/* Bottom-Center Chat Box (Full Width, pinned at bottom via order-2) */}
                          <div className="w-full shrink-0 order-2">
                            <div
                              style={{
                                backgroundColor: "#ffffff",
                                border: "1px solid #d1e7e2",
                                borderRadius: 18,
                                padding: "14px 18px",
                                boxShadow: "0 10px 30px rgba(13, 148, 136, 0.08)",
                              }}
                            >
                              <div className="flex items-center justify-between mb-2">
                                <span style={{ fontSize: 12, fontWeight: 600, color: "#64748b" }}>
                                  Natural Language Query Agent
                                </span>
                                <span
                                  style={{
                                    backgroundColor: "#ecfdf5",
                                    color: "#0d9488",
                                    padding: "2px 10px",
                                    borderRadius: 9999,
                                    fontSize: 11,
                                    fontWeight: 600,
                                    border: "1px solid #a7f3d0",
                                  }}
                                >
                                  {selectedKb.name} • {selectedKb.database_type?.toUpperCase() || "DB"}
                                </span>
                              </div>

                              {/* Lite / Subtle Quick Templates inside the chat box */}
                              <div className="flex flex-wrap gap-1.5 mb-2.5">
                                {[
                                  { label: "📈 Monthly sales trend", text: "Show monthly sales trend for the last 6 months" },
                                  { label: "🏆 Top 5 categories", text: "Top 5 product categories by total revenue" },
                                  { label: "👥 Top 5 departments", text: "Show top 5 departments by headcount" },
                                  { label: "📋 Active employees", text: "List all active employees and their roles" },
                                ].map((tpl, pIdx) => (
                                  <button
                                    key={pIdx}
                                    type="button"
                                    onClick={() => setUserQuery(tpl.text)}
                                    style={{
                                      fontSize: 12,
                                      padding: "4px 10px",
                                      borderRadius: 9999,
                                      border: "1px dashed rgba(13, 148, 136, 0.22)",
                                      backgroundColor: "rgba(13, 148, 136, 0.03)",
                                      color: "rgba(15, 23, 42, 0.5)",
                                      cursor: "pointer",
                                      transition: "all 0.18s ease",
                                    }}
                                    className="hover:bg-teal-50 hover:border-teal-400 hover:text-teal-700"
                                  >
                                    {tpl.label}
                                  </button>
                                ))}
                              </div>

                              <textarea
                                placeholder={`Ask any natural-language question about ${selectedKb.name}...`}
                                value={userQuery}
                                onChange={(e) => setUserQuery(e.target.value)}
                                onKeyDown={(e) => {
                                  if (e.key === "Enter" && !e.shiftKey && !queryLoading) {
                                    e.preventDefault();
                                    handleRunQuery();
                                  }
                                }}
                                disabled={queryLoading}
                                rows={2}
                                style={{
                                  width: "100%",
                                  border: "none",
                                  outline: "none",
                                  resize: "none",
                                  fontSize: 14,
                                  lineHeight: 1.5,
                                  color: "#0f172a",
                                  backgroundColor: "transparent",
                                }}
                                className="placeholder:text-slate-400"
                              />

                              <div className="flex flex-wrap items-center justify-between gap-2 pt-2.5 mt-1.5 border-t border-slate-100">
                                <div className="flex items-center gap-2 flex-wrap">
                                  <button
                                    type="button"
                                    onClick={() => handleToggleChart(!isChartEnabled)}
                                    style={{
                                      display: "inline-flex",
                                      alignItems: "center",
                                      gap: 6,
                                      padding: "5px 11px",
                                      borderRadius: 9999,
                                      fontSize: 12,
                                      fontWeight: 500,
                                      border: isChartEnabled ? "1px solid #14b8a6" : "1px solid #e2e8f0",
                                      backgroundColor: isChartEnabled ? "#ecfdf5" : "#f8fafc",
                                      color: isChartEnabled ? "#0f766e" : "#475569",
                                      cursor: "pointer",
                                    }}
                                  >
                                    📊 Generate Charts: {isChartEnabled ? "ON" : "OFF"}
                                  </button>
                                  <button
                                    type="button"
                                    onClick={() => handleToggleRephrase(!isRephraseEnabled)}
                                    style={{
                                      display: "inline-flex",
                                      alignItems: "center",
                                      gap: 6,
                                      padding: "5px 11px",
                                      borderRadius: 9999,
                                      fontSize: 12,
                                      fontWeight: 500,
                                      border: isRephraseEnabled ? "1px solid #14b8a6" : "1px solid #e2e8f0",
                                      backgroundColor: isRephraseEnabled ? "#ecfdf5" : "#f8fafc",
                                      color: isRephraseEnabled ? "#0f766e" : "#475569",
                                      cursor: "pointer",
                                    }}
                                  >
                                    ✨ Query Rephrasing: {isRephraseEnabled ? "ON" : "OFF"}
                                  </button>
                                  <div
                                    style={{
                                      display: "inline-flex",
                                      alignItems: "center",
                                      gap: 5,
                                      padding: "3px 8px 3px 10px",
                                      borderRadius: 9999,
                                      fontSize: 12,
                                      fontWeight: 500,
                                      border: rowLimitMode === "ALL" ? "1px solid #f59e0b" : "1px solid #14b8a6",
                                      backgroundColor: rowLimitMode === "ALL" ? "#fffbeb" : "#f8fafc",
                                      color: rowLimitMode === "ALL" ? "#92400e" : "#334155",
                                    }}
                                    title="Maximum rows returned per query (default 50, up to 10000, or ALL)"
                                  >
                                    <span style={{ whiteSpace: "nowrap" }}>Limit:</span>
                                    {rowLimitMode === "custom" ? (
                                      <input
                                        type="number"
                                        min={1}
                                        max={10000}
                                        value={rowLimitValue}
                                        onChange={(e) => {
                                          const raw = e.target.value;
                                          if (raw === "") {
                                            setRowLimitValue("");
                                            return;
                                          }
                                          const n = Number.parseInt(raw, 10);
                                          if (Number.isFinite(n)) {
                                            setRowLimitValue(String(Math.max(1, Math.min(10000, n))));
                                          }
                                        }}
                                        onBlur={() => {
                                          if (!rowLimitValue || Number.parseInt(rowLimitValue, 10) < 1) {
                                            setRowLimitValue("50");
                                          }
                                        }}
                                        aria-label="Row limit"
                                        style={{
                                          width: 56,
                                          padding: "1px 4px",
                                          borderRadius: 6,
                                          border: "1px solid #cbd5e1",
                                          backgroundColor: "#ffffff",
                                          fontSize: 12,
                                          fontWeight: 600,
                                          color: "#0f172a",
                                          textAlign: "center",
                                          outline: "none",
                                        }}
                                      />
                                    ) : (
                                      <span style={{ fontWeight: 700, padding: "1px 4px" }}>ALL</span>
                                    )}
                                    <button
                                      type="button"
                                      onClick={() => {
                                        if (rowLimitMode === "ALL") {
                                          setRowLimitMode("custom");
                                          if (!rowLimitValue) setRowLimitValue("50");
                                        } else {
                                          setRowLimitMode("ALL");
                                        }
                                      }}
                                      style={{
                                        padding: "1px 7px",
                                        borderRadius: 9999,
                                        border: "1px solid " + (rowLimitMode === "ALL" ? "#f59e0b" : "#cbd5e1"),
                                        backgroundColor: rowLimitMode === "ALL" ? "#fef3c7" : "#ffffff",
                                        color: rowLimitMode === "ALL" ? "#92400e" : "#475569",
                                        fontSize: 11,
                                        fontWeight: 600,
                                        cursor: "pointer",
                                      }}
                                    >
                                      {rowLimitMode === "ALL" ? "ALL ✓" : "ALL"}
                                    </button>
                                  </div>
                                </div>

                                <div className="flex items-center gap-2">
                                  <Button
                                    size="small"
                                    loading={rephraseLoading}
                                    onClick={() => {
                                      if (!isRephraseEnabled) {
                                        handleToggleRephrase(true);
                                      } else {
                                        handleFetchRephrasings();
                                      }
                                    }}
                                    style={{
                                      backgroundColor: rephrasePanelOpen ? "#fef3c7" : "#ffffff",
                                      borderColor: rephrasePanelOpen ? "#f59e0b" : "#e2e8f0",
                                      color: rephrasePanelOpen ? "#92400e" : "#334155",
                                      borderRadius: 10,
                                      fontWeight: 600,
                                      fontSize: 12,
                                      height: 34,
                                      paddingLeft: 12,
                                      paddingRight: 12,
                                    }}
                                  >
                                    ✨ 3 Ways Rephrase
                                  </Button>
                                  <Button
                                    type="primary"
                                    size="small"
                                    loading={queryLoading}
                                    onClick={() => handleRunQuery()}
                                    style={{
                                      backgroundColor: "#0d9488",
                                      borderColor: "#0d9488",
                                      borderRadius: 10,
                                      fontWeight: 600,
                                      fontSize: 12,
                                      height: 34,
                                      paddingLeft: 16,
                                      paddingRight: 16,
                                    }}
                                  >
                                    Ask Database
                                  </Button>
                                </div>
                              </div>
                            </div>
                          </div>

                          {/* Scrollable Results & Pipeline Area (order-1, above chat box) */}
                          <div
                            ref={chatScrollContainerRef}
                            onScroll={handleChatScroll}
                            className="flex-1 overflow-y-auto flex flex-col gap-5 order-1 pr-1 custom-scrollbar"
                          >
                            {sessionLoading ? (
                              <div className="flex-1 flex flex-col items-center justify-center py-12 gap-3">
                                <Spin size="large" />
                                <span className="text-xs font-medium text-slate-500">
                                  Loading conversation turns...
                                </span>
                              </div>
                            ) : (
                              <>
                                {chatTurns.map((turn, idx) => (
                                  <DatabaseTurnItem
                                    key={turn.id}
                                    turn={turn}
                                    userInitials={userInitials}
                                    selectedKb={selectedKb}
                                    isVisualizationLoading={
                                      idx === chatTurns.length - 1 && visualizationLoading
                                    }
                                    onInspectTrace={(selectedTurn) => {
                                      setInspectedTrace(null);
                                      setActiveTraceTurn(selectedTurn);
                                      setObservabilityOpen(true);
                                    }}
                                    onOpenDetailModal={(modalData) => setDetailModalData(modalData)}
                                    onUpdateVisualization={handleUpdateTurnVisualization}
                                    onReRunQuery={(qText) => handleRunQuery(qText)}
                                  />
                                ))}

                                {!queryLoading &&
                                  chatTurns.length === 0 &&
                                  !activePendingQuery &&
                                  !disambiguationData &&
                                  !streamError &&
                                  !isCancelled && (
                                    <div className="flex-1 flex flex-col items-center justify-center py-6 text-center">
                                      <Title
                                        level={2}
                                        style={{ color: "#0f172a", marginBottom: 8, fontWeight: 700, fontSize: 30 }}
                                      >
                                        Hello {userName}! What can I do for you?
                                      </Title>
                                      <Paragraph style={{ color: "#64748b", margin: 0, fontSize: 15 }}>
                                        Your query results, SQL, and charts will appear here.
                                      </Paragraph>
                                    </div>
                                  )}
                              </>
                            )}

                        {/* Standalone 3-Way Rephrasing Studio under search box when Rephrase is ON */}
                        {isRephraseEnabled && (rephrasePanelOpen || rephraseOptions.length > 0) && !disambiguationData && !queryLoading && (
                          <div
                            style={{
                              marginTop: 14,
                              marginBottom: 12,
                              padding: "16px 18px",
                              borderRadius: 12,
                              background: "linear-gradient(145deg, #ffffff 0%, #f0fdfa 100%)",
                              border: "1.5px solid #5eead4",
                              boxShadow: "0 4px 16px -2px rgba(13, 110, 101, 0.12)",
                            }}
                            className="transition-all animate-fadeIn"
                          >
                            <div className="flex items-center justify-between pb-2.5 border-b border-teal-100 mb-3">
                              <div className="flex items-center gap-2">
                                <span style={{ fontSize: 18 }}>✨</span>
                                <div>
                                  <div className="flex items-center gap-2">
                                    <span style={{ fontSize: 13.5, fontWeight: 700, color: "#0f766e" }}>
                                      3 Schema-Aligned Query Angles
                                    </span>
                                    <Tag color="cyan" style={{ fontSize: 11, fontWeight: 800, borderRadius: 6, margin: 0 }}>
                                      Activate Rephrasing !!
                                    </Tag>
                                  </div>
                                  <div style={{ fontSize: 11, color: "#64748b" }}>
                                    Choose the query angle that best matches your intent, customize it, and execute against the database.
                                  </div>
                                </div>
                              </div>
                              <div className="flex items-center gap-2">
                                <Button
                                  size="small"
                                  icon={<SyncOutlined />}
                                  loading={rephraseLoading}
                                  onClick={() => handleFetchRephrasings()}
                                  style={{ fontSize: 11, borderRadius: 6 }}
                                >
                                  Regenerate
                                </Button>
                                <Button
                                  size="small"
                                  type="text"
                                  icon={<CloseOutlined />}
                                  onClick={() => setRephrasePanelOpen(false)}
                                  style={{ fontSize: 11 }}
                                />
                              </div>
                            </div>

                            {rephraseLoading ? (
                              <div className="py-6 flex flex-col items-center justify-center gap-2.5">
                                <Spin indicator={<LoadingOutlined style={{ fontSize: 24, color: "#0d6e65" }} spin />} />
                                <span style={{ fontSize: 12, fontWeight: 500, color: "#0f766e" }}>
                                  Generating 3 query interpretations...
                                </span>
                              </div>
                            ) : (
                              <div>
                                <div className="grid grid-cols-1 md:grid-cols-3 gap-3 mb-3.5">
                                  {rephraseOptions.map((opt) => {
                                    const isSelected = selectedOptionId === opt.id;
                                    return (
                                      <div
                                        key={opt.id}
                                        onClick={() => handleSelectRephraseOption(opt)}
                                        style={{
                                          cursor: "pointer",
                                          padding: "12px 14px",
                                          borderRadius: 8,
                                          backgroundColor: isSelected ? "#ffffff" : "rgba(255, 255, 255, 0.75)",
                                          border: isSelected ? "2px solid #0d6e65" : "1px solid #cbd5e1",
                                          boxShadow: isSelected
                                            ? "0 3px 10px rgba(13, 110, 101, 0.15)"
                                            : "0 1px 2px rgba(0,0,0,0.03)",
                                          transition: "all 0.15s ease",
                                          display: "flex",
                                          flexDirection: "column",
                                          justifyContent: "space-between",
                                        }}
                                        className={`hover:border-teal-500 hover:bg-white hover:shadow-sm ${isSelected ? "ring-2 ring-teal-200" : ""
                                          }`}
                                      >
                                        <div>
                                          <div className="flex items-center justify-between mb-1.5">
                                            <Tag
                                              color={
                                                opt.tag.toLowerCase().includes("aggregat")
                                                  ? "purple"
                                                  : opt.tag.toLowerCase().includes("detail")
                                                    ? "blue"
                                                    : "cyan"
                                              }
                                              style={{ fontSize: 10, fontWeight: 700, borderRadius: 4, margin: 0 }}
                                            >
                                              {opt.tag}
                                            </Tag>
                                            {isSelected && (
                                              <span className="flex items-center gap-1" style={{ fontSize: 11, fontWeight: 700, color: "#0d6e65" }}>
                                                <CheckCircleOutlined /> Selected
                                              </span>
                                            )}
                                          </div>
                                          <div style={{ fontSize: 12, fontWeight: 700, color: "#0f172a", marginBottom: 4 }}>
                                            {opt.title}
                                          </div>
                                          <div
                                            style={{
                                              fontSize: 11.5,
                                              fontWeight: 600,
                                              color: "#1e293b",
                                              backgroundColor: isSelected ? "#f0fdf4" : "#f8fafc",
                                              padding: "6px 8px",
                                              borderRadius: 6,
                                              border: "1px dashed #cbd5e1",
                                              marginBottom: 6,
                                              lineHeight: 1.35,
                                            }}
                                          >
                                            &quot;{opt.rephrased_query}&quot;
                                          </div>
                                        </div>
                                        <div style={{ fontSize: 10.5, color: "#64748b", lineHeight: 1.3 }}>
                                          {opt.description}
                                        </div>
                                      </div>
                                    );
                                  })}
                                </div>

                                <div
                                  style={{
                                    padding: "12px 14px",
                                    borderRadius: 8,
                                    backgroundColor: "#ffffff",
                                    border: "1.5px solid #94a3b8",
                                    marginBottom: 12,
                                  }}
                                >
                                  <div className="flex items-center justify-between mb-1.5">
                                    <div className="flex items-center gap-1.5" style={{ fontSize: 11.5, fontWeight: 700, color: "#334155" }}>
                                      <EditOutlined style={{ color: "#0d6e65" }} />
                                      <span>Edit Rephrased Query:</span>
                                    </div>
                                    <span style={{ fontSize: 10.5, color: "#94a3b8" }}>
                                      Editable — tweak columns or filters
                                    </span>
                                  </div>

                                  <Input.TextArea
                                    value={editableRephrasedQuery}
                                    onChange={(e) => setEditableRephrasedQuery(e.target.value)}
                                    rows={2}
                                    style={{
                                      fontSize: 12.5,
                                      fontWeight: 500,
                                      fontFamily: "var(--font-mono, monospace)",
                                      color: "#0f172a",
                                      borderRadius: 6,
                                      borderColor: "#cbd5e1",
                                    }}
                                    placeholder="Edit your query here..."
                                  />
                                </div>

                                <div className="flex items-center gap-2">
                                  <Button
                                    type="primary"
                                    size="middle"
                                    style={{
                                      borderRadius: 8,
                                      fontWeight: 700,
                                      backgroundColor: "#0d6e65",
                                      borderColor: "#0d6e65",
                                    }}
                                    onClick={() => handleExecuteRephrasedQuery()}
                                  >
                                    Execute Rephrased Query
                                  </Button>
                                  <Button
                                    size="middle"
                                    style={{ borderRadius: 8, fontSize: 12 }}
                                    onClick={() => {
                                      setRephrasePanelOpen(false);
                                      handleRunQuery(userQuery);
                                    }}
                                  >
                                    Execute Original Query (&quot;{userQuery.length > 25 ? userQuery.slice(0, 25) + '...' : userQuery}&quot;)
                                  </Button>
                                  <Button
                                    type="text"
                                    danger
                                    size="small"
                                    onClick={() => setRephrasePanelOpen(false)}
                                  >
                                    Close
                                  </Button>
                                </div>
                              </div>
                            )}
                          </div>
                        )}

                        {/* Interactive Disambiguation Prompt / Multi-Select Table Selection */}
                        {disambiguationData && !queryLoading && (
                          <div className="mt-4 p-5 rounded-2xl border border-teal-300 dark:border-teal-800 bg-teal-50/60 dark:bg-teal-950/20 shadow-md transition-all animate-fadeIn">
                            <div className="flex items-start gap-3.5">
                              <div className="p-2.5 rounded-xl bg-teal-100 dark:bg-teal-900/50 text-teal-700 dark:text-teal-400 mt-0.5 shadow-sm">
                                <QuestionCircleOutlined style={{ fontSize: 22 }} />
                              </div>
                              <div className="flex-1">
                                <div className="flex items-center justify-between flex-wrap gap-2">
                                  <Text strong style={{ fontSize: 16, color: "var(--app-text)" }}>
                                    {disambiguationData.message}
                                  </Text>
                                  <div className="flex items-center gap-2">
                                    {/* Rephrasing Mode Toggle Switch */}
                                    <div
                                      onClick={() => handleToggleRephrase(!isRephraseEnabled, selectedTablesForExecution)}
                                      style={{
                                        display: "inline-flex",
                                        alignItems: "center",
                                        gap: 6,
                                        padding: "3px 8px",
                                        borderRadius: 8,
                                        cursor: "pointer",
                                        backgroundColor: isRephraseEnabled ? "#ccfbf1" : "#f1f5f9",
                                        border: isRephraseEnabled ? "1px solid #14b8a6" : "1px solid #cbd5e1",
                                      }}
                                      title="Toggle Rephrasing Mode"
                                    >
                                      <Switch
                                        size="small"
                                        checked={isRephraseEnabled}
                                        onChange={(checked, e) => {
                                          e?.stopPropagation();
                                          handleToggleRephrase(checked, selectedTablesForExecution);
                                        }}
                                        style={{
                                          backgroundColor: isRephraseEnabled ? "#0d9488" : undefined,
                                        }}
                                      />
                                      <span style={{ fontSize: 11, fontWeight: 700, color: isRephraseEnabled ? "#0f766e" : "#475569" }}>
                                        {isRephraseEnabled ? "Activate Rephrasing !!" : "Rephrasing: OFF"}
                                      </span>
                                    </div>
                                    {(() => {
                                      const isTableDisambig =
                                        disambiguationData.entity_type !== "column" &&
                                        disambiguationData.entity_type !== "value" &&
                                        disambiguationData.entity_type !== "column_value" &&
                                        (disambiguationData.entity_type === "table" ||
                                          Boolean(disambiguationData.candidate_tables && disambiguationData.candidate_tables.length > 0) ||
                                          (disambiguationData.options &&
                                            disambiguationData.options.length > 0 &&
                                            Boolean(
                                              disambiguationData.options[0].table_name ||
                                                (disambiguationData.options[0].table && !disambiguationData.options[0].column)
                                            )));
                                      return (
                                        <Tag
                                          color={isTableDisambig ? "cyan" : disambiguationData.entity_type === "column_value" ? "purple" : "orange"}
                                          style={{ borderRadius: 8, fontWeight: 700, padding: "2px 10px", margin: 0 }}
                                        >
                                          {disambiguationData.entity_type === "column"
                                            ? "Column Clarification"
                                            : disambiguationData.entity_type === "value" || disambiguationData.entity_type === "column_value"
                                            ? "Value Clarification"
                                            : isTableDisambig
                                            ? "Table Selection Required"
                                            : "Action Required"}
                                        </Tag>
                                      );
                                    })()}
                                  </div>
                                </div>

                                {(disambiguationData.entity_type !== "column" &&
                                  disambiguationData.entity_type !== "value" &&
                                  disambiguationData.entity_type !== "column_value" &&
                                  (disambiguationData.entity_type === "table" ||
                                    Boolean(disambiguationData.candidate_tables && disambiguationData.candidate_tables.length > 0) ||
                                    (disambiguationData.options &&
                                      disambiguationData.options.length > 0 &&
                                      Boolean(
                                        disambiguationData.options[0].table_name ||
                                          (disambiguationData.options[0].table && !disambiguationData.options[0].column)
                                      )))) ? (
                                  <div className="mt-3 space-y-3.5">
                                    <p className="text-xs text-gray-600 dark:text-gray-300 m-0">
                                      Your question was broad. Choose which candidate table(s) to query, or search any other table in this database:
                                    </p>

                                    {/* Live Table Filter Search Bar */}
                                    <div className="relative max-w-md">
                                      <Input
                                        placeholder="Filter tables (e.g. work_flows, users, monitor)..."
                                        prefix={<SearchOutlined style={{ color: "#0d6e65" }} />}
                                        value={tableSearchFilter}
                                        onChange={(e) => setTableSearchFilter(e.target.value)}
                                        allowClear
                                        size="middle"
                                        style={{ borderRadius: 8 }}
                                      />
                                    </div>

                                    {/* Candidate & Searched Tables Grid */}
                                    {(() => {
                                      // Extract candidate tables from candidate_tables OR options
                                      const rawCandidates = (disambiguationData.candidate_tables && disambiguationData.candidate_tables.length > 0)
                                        ? disambiguationData.candidate_tables
                                        : (disambiguationData.options || []);

                                      const filterLower = (tableSearchFilter || "").toLowerCase().trim();
                                      // Merge backend table_aliases with local/state tableCustomNames case-insensitively
                                      const aliasMap: Record<string, string[]> = {};
                                      const registerAliases = (source?: Record<string, string[]>) => {
                                        if (!source) return;
                                        Object.entries(source).forEach(([k, vals]) => {
                                          if (!vals || !Array.isArray(vals)) return;
                                          const kLower = k.toLowerCase();
                                          if (!aliasMap[kLower]) aliasMap[kLower] = [];
                                          vals.forEach((v) => {
                                            if (v && !aliasMap[kLower].includes(v)) aliasMap[kLower].push(v);
                                          });
                                          if (!aliasMap[k]) aliasMap[k] = aliasMap[kLower];
                                        });
                                      };
                                      registerAliases(tableCustomNames);
                                      registerAliases(disambiguationData.table_aliases);

                                      const getAliasesForTable = (tbl: string): string[] => {
                                        return aliasMap[tbl] || aliasMap[tbl.toLowerCase()] || [];
                                      };

                                      const displayTables: { name: string; isCandidate: boolean; score?: number; isBackup?: boolean }[] = [];
                                      const seenNames = new Set<string>();

                                      rawCandidates.forEach((c: any) => {
                                        const tName = typeof c === "string" ? c : (c.table_name || c.table || c.name || c.label || c.id);
                                        if (tName && typeof tName === "string" && !seenNames.has(tName.toLowerCase())) {
                                          seenNames.add(tName.toLowerCase());
                                          const aliases = getAliasesForTable(tName);
                                          const aliasMatches = aliases.some((a: string) => a.toLowerCase().includes(filterLower));
                                          if (!filterLower || tName.toLowerCase().includes(filterLower) || aliasMatches) {
                                            displayTables.push({
                                              name: tName,
                                              isCandidate: true,
                                              score: c.score,
                                              isBackup: Boolean(c.is_backup || tName.includes("_bk_") || tName.startsWith("archive_")),
                                            });
                                          }
                                        }
                                      });

                                      // Also include schema tables or all_tables if user searches or if candidates are empty
                                      const schemaTableList: string[] = [];
                                      if (disambiguationData.all_tables && disambiguationData.all_tables.length > 0) {
                                        schemaTableList.push(...disambiguationData.all_tables);
                                      }
                                      if (allDbTablesList && allDbTablesList.length > 0) {
                                        schemaTableList.push(...allDbTablesList);
                                      }
                                      if ((selectedKb as any)?.schema?.schemas) {
                                        Object.values((selectedKb as any).schema.schemas).forEach((s: any) => {
                                          if (s?.tables) {
                                            schemaTableList.push(...Object.keys(s.tables));
                                          }
                                        });
                                      }
                                      if (schemaData?.schemas) {
                                        Object.values(schemaData.schemas).forEach((s: any) => {
                                          if (s?.tables) {
                                            schemaTableList.push(...Object.keys(s.tables));
                                          }
                                        });
                                      }
                                      // Include all tables having aliases so they are always searchable
                                      Object.keys(aliasMap).forEach((t) => schemaTableList.push(t));

                                      schemaTableList.forEach((tName: string) => {
                                        if (tName && !seenNames.has(tName.toLowerCase())) {
                                          const aliases = getAliasesForTable(tName);
                                          const aliasMatches = aliases.some((a: string) => a.toLowerCase().includes(filterLower));
                                          if (filterLower && (tName.toLowerCase().includes(filterLower) || aliasMatches)) {
                                            seenNames.add(tName.toLowerCase());
                                            displayTables.push({
                                              name: tName,
                                              isCandidate: false,
                                            });
                                          }
                                        }
                                      });

                                      const allSelected = displayTables.length > 0 && displayTables.every((t) => selectedTablesForExecution.includes(t.name));

                                      return (
                                        <div className="space-y-3">
                                          {/* Select All Row */}
                                          <div className="flex items-center justify-between pb-1 border-b border-teal-200/60 dark:border-teal-900/60">
                                            <Checkbox
                                              checked={allSelected}
                                              indeterminate={selectedTablesForExecution.length > 0 && !allSelected}
                                              onChange={(e) => {
                                                if (e.target.checked) {
                                                  const newSel = Array.from(new Set([...selectedTablesForExecution, ...displayTables.map((t) => t.name)]));
                                                  setSelectedTablesForExecution(newSel);
                                                  if (isRephraseEnabled && newSel.length > 0) {
                                                    handleFetchRephrasings(newSel);
                                                  }
                                                } else {
                                                  const displayedSet = new Set(displayTables.map((t) => t.name));
                                                  const nextSel = selectedTablesForExecution.filter((x) => !displayedSet.has(x));
                                                  setSelectedTablesForExecution(nextSel);
                                                  if (isRephraseEnabled) {
                                                    if (nextSel.length > 0) {
                                                      handleFetchRephrasings(nextSel);
                                                    } else {
                                                      setRephraseOptions([]);
                                                    }
                                                  }
                                                }
                                              }}
                                            >
                                              <span className="text-xs font-semibold text-gray-700 dark:text-gray-200">
                                                Select All Displayed ({displayTables.length} tables)
                                              </span>
                                            </Checkbox>

                                            <span className="text-xs text-teal-800 dark:text-teal-300 font-medium">
                                              {selectedTablesForExecution.length} selected
                                            </span>
                                          </div>

                                          {/* Checkbox List */}
                                          <div className="max-h-56 overflow-y-auto pr-1 grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 gap-2">
                                            {displayTables.map((item, idx) => {
                                              const isChecked = selectedTablesForExecution.includes(item.name);
                                              return (
                                                <div
                                                  key={idx}
                                                  onClick={() => {
                                                    let nextSel: string[];
                                                    if (isChecked) {
                                                      nextSel = selectedTablesForExecution.filter((t) => t !== item.name);
                                                    } else {
                                                      nextSel = [...selectedTablesForExecution, item.name];
                                                    }
                                                    setSelectedTablesForExecution(nextSel);
                                                    if (isRephraseEnabled) {
                                                      if (nextSel.length > 0) {
                                                        handleFetchRephrasings(nextSel);
                                                      } else {
                                                        setRephraseOptions([]);
                                                      }
                                                    }
                                                  }}
                                                  className={`flex items-center justify-between p-2 rounded-lg border text-xs cursor-pointer transition-all ${isChecked
                                                    ? "bg-teal-100/70 dark:bg-teal-900/40 border-teal-500 font-semibold"
                                                    : "bg-white dark:bg-slate-900/60 border-slate-200 dark:border-slate-800 hover:border-teal-400"
                                                    }`}
                                                >
                                                  {(() => {
                                                    const aliases = getAliasesForTable(item.name);
                                                    const primaryAlias = aliases.length > 0 ? aliases.join(", ") : null;
                                                    const fullTitle = primaryAlias ? `${item.name} / ${primaryAlias}` : item.name;

                                                    return (
                                                      <div className="flex items-center gap-2 truncate">
                                                        <Checkbox
                                                          checked={isChecked}
                                                          onChange={(e) => e.stopPropagation()}
                                                        />
                                                        <div className="flex items-baseline gap-1.5 truncate" title={fullTitle}>
                                                          <span className="truncate text-gray-800 dark:text-gray-100 font-medium">
                                                            {item.name}
                                                          </span>
                                                          {primaryAlias && (
                                                            <span className="text-[11px] text-teal-600 dark:text-teal-400 truncate font-normal">
                                                              / {primaryAlias}
                                                            </span>
                                                          )}
                                                        </div>
                                                      </div>
                                                    );
                                                  })()}
                                                  {item.score !== undefined && (
                                                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-teal-50 dark:bg-teal-950 text-teal-700 dark:text-teal-300 border border-teal-200 dark:border-teal-800 shrink-0">
                                                      {item.score}
                                                    </span>
                                                  )}
                                                </div>
                                              );
                                            })}
                                          </div>

                                          {/* Execution Strategy Selector when multiple tables are selected */}
                                          {selectedTablesForExecution.length > 1 && (
                                            <div className="p-3 bg-teal-50/70 dark:bg-slate-900/80 rounded-xl border border-teal-200 dark:border-teal-900/70 text-xs">
                                              <div className="font-semibold text-teal-900 dark:text-teal-200 mb-2 flex items-center justify-between">
                                                <span>Choose Execution Strategy for {selectedTablesForExecution.length} Tables:</span>
                                                <Tag color="cyan" style={{ fontSize: 10, borderRadius: 4 }}>Required</Tag>
                                              </div>
                                              <Radio.Group
                                                value={multiTableStrategy}
                                                onChange={(e) => setMultiTableStrategy(e.target.value)}
                                                className="flex flex-col gap-2"
                                              >
                                                <Radio value="separate" className="items-start">
                                                  <div className="ml-1">
                                                    <div className="font-bold text-gray-800 dark:text-gray-100">
                                                      Separate Execution (Per-Table Breakdown)
                                                      <span className="ml-1.5 text-[10px] text-teal-600 dark:text-teal-400 font-normal">[Recommended]</span>
                                                    </div>
                                                    <div className="text-[11px] text-gray-500 dark:text-gray-400 mt-0.5">
                                                      Executes the query independently on each selected table and returns all results in a clear table-by-table summary.
                                                    </div>
                                                  </div>
                                                </Radio>
                                                <Radio value="union" className="items-start">
                                                  <div className="ml-1">
                                                    <div className="font-bold text-gray-800 dark:text-gray-100">
                                                      Union Search (Merged Results)
                                                    </div>
                                                    <div className="text-[11px] text-gray-500 dark:text-gray-400 mt-0.5">
                                                      Combines matching records across selected tables using SQL UNION into one unified view.
                                                    </div>
                                                  </div>
                                                </Radio>
                                              </Radio.Group>
                                            </div>
                                          )}

                                          {/* 3-Way Query Rephrasing Studio After Table Selection - ONLY when Rephrasing is ON */}
                                          {isRephraseEnabled && selectedTablesForExecution.length > 0 && (
                                            <div
                                              style={{
                                                marginTop: 14,
                                                marginBottom: 12,
                                                padding: "16px 18px",
                                                borderRadius: 12,
                                                background: "linear-gradient(145deg, #ffffff 0%, #f0fdfa 100%)",
                                                border: "1.5px solid #5eead4",
                                                boxShadow: "0 4px 16px -2px rgba(13, 110, 101, 0.12)",
                                              }}
                                              className="transition-all animate-fadeIn"
                                            >
                                              <div className="flex items-center justify-between pb-2.5 border-b border-teal-100 mb-3">
                                                <div className="flex items-center gap-2">
                                                  <span style={{ fontSize: 18 }}>✨</span>
                                                  <div>
                                                    <div className="flex items-center gap-2 flex-wrap">
                                                      <span style={{ fontSize: 13.5, fontWeight: 700, color: "#0f766e" }}>
                                                        3 Schema-Aligned Query Angles for:{" "}
                                                        <span className="font-mono text-teal-950 font-bold underline">
                                                          {selectedTablesForExecution.join(", ")}
                                                        </span>
                                                      </span>
                                                      <Tag color="cyan" style={{ fontSize: 11, fontWeight: 800, borderRadius: 6, margin: 0 }}>
                                                        Activate Rephrasing !!
                                                      </Tag>
                                                    </div>
                                                    <div style={{ fontSize: 11, color: "#64748b" }}>
                                                      Choose the exact query phrasing that matches your intent, edit or customize it below, and execute.
                                                    </div>
                                                  </div>
                                                </div>
                                                <Button
                                                  size="small"
                                                  icon={<SyncOutlined />}
                                                  loading={rephraseLoading}
                                                  onClick={() => handleFetchRephrasings(selectedTablesForExecution)}
                                                  style={{ fontSize: 11, borderRadius: 6 }}
                                                >
                                                  Regenerate
                                                </Button>
                                              </div>

                                              {rephraseLoading ? (
                                                <div className="py-6 flex flex-col items-center justify-center gap-2.5">
                                                  <Spin indicator={<LoadingOutlined style={{ fontSize: 24, color: "#0d6e65" }} spin />} />
                                                  <span style={{ fontSize: 12, fontWeight: 500, color: "#0f766e" }}>
                                                    Crafting 3 query interpretations for {selectedTablesForExecution.join(", ")}...
                                                  </span>
                                                </div>
                                              ) : rephraseOptions.length === 0 ? (
                                                <div className="py-3 flex items-center justify-between flex-wrap gap-2">
                                                  <span className="text-xs text-slate-500">
                                                    Analyze schema for {selectedTablesForExecution.join(", ")} to generate 3 query angles:
                                                  </span>
                                                  <Button
                                                    type="primary"
                                                    size="small"
                                                    onClick={() => handleFetchRephrasings(selectedTablesForExecution)}
                                                    style={{ backgroundColor: "#0d6e65", borderColor: "#0d6e65", borderRadius: 6, fontSize: 11 }}
                                                  >
                                                    ✨ Generate 3 Angles
                                                  </Button>
                                                </div>
                                              ) : (
                                                <div>
                                                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3 mb-3.5">
                                                    {rephraseOptions.map((opt) => {
                                                      const isSelected = selectedOptionId === opt.id;
                                                      return (
                                                        <div
                                                          key={opt.id}
                                                          onClick={() => handleSelectRephraseOption(opt)}
                                                          style={{
                                                            cursor: "pointer",
                                                            padding: "12px 14px",
                                                            borderRadius: 8,
                                                            backgroundColor: isSelected ? "#ffffff" : "rgba(255, 255, 255, 0.75)",
                                                            border: isSelected ? "2px solid #0d6e65" : "1px solid #cbd5e1",
                                                            boxShadow: isSelected
                                                              ? "0 3px 10px rgba(13, 110, 101, 0.15)"
                                                              : "0 1px 2px rgba(0,0,0,0.03)",
                                                            transition: "all 0.15s ease",
                                                            display: "flex",
                                                            flexDirection: "column",
                                                            justifyContent: "space-between",
                                                          }}
                                                          className={`hover:border-teal-500 hover:bg-white hover:shadow-sm ${isSelected ? "ring-2 ring-teal-200" : ""
                                                            }`}
                                                        >
                                                          <div>
                                                            <div className="flex items-center justify-between mb-1.5">
                                                              <Tag
                                                                color={
                                                                  opt.tag.toLowerCase().includes("aggregat")
                                                                    ? "purple"
                                                                    : opt.tag.toLowerCase().includes("detail")
                                                                      ? "blue"
                                                                      : "cyan"
                                                                }
                                                                style={{ fontSize: 10, fontWeight: 700, borderRadius: 4, margin: 0 }}
                                                              >
                                                                {opt.tag}
                                                              </Tag>
                                                              {isSelected && (
                                                                <span className="flex items-center gap-1" style={{ fontSize: 11, fontWeight: 700, color: "#0d6e65" }}>
                                                                  <CheckCircleOutlined /> Selected
                                                                </span>
                                                              )}
                                                            </div>
                                                            <div style={{ fontSize: 12, fontWeight: 700, color: "#0f172a", marginBottom: 4 }}>
                                                              {opt.title}
                                                            </div>
                                                            <div
                                                              style={{
                                                                fontSize: 11.5,
                                                                fontWeight: 600,
                                                                color: "#1e293b",
                                                                backgroundColor: isSelected ? "#f0fdf4" : "#f8fafc",
                                                                padding: "6px 8px",
                                                                borderRadius: 6,
                                                                border: "1px dashed #cbd5e1",
                                                                marginBottom: 6,
                                                                lineHeight: 1.35,
                                                              }}
                                                            >
                                                              &quot;{opt.rephrased_query}&quot;
                                                            </div>
                                                          </div>
                                                          <div style={{ fontSize: 10.5, color: "#64748b", lineHeight: 1.3 }}>
                                                            {opt.description}
                                                          </div>
                                                        </div>
                                                      );
                                                    })}
                                                  </div>

                                                  {/* Editable Query Box */}
                                                  <div
                                                    style={{
                                                      padding: "12px 14px",
                                                      borderRadius: 8,
                                                      backgroundColor: "#ffffff",
                                                      border: "1.5px solid #94a3b8",
                                                    }}
                                                  >
                                                    <div className="flex items-center justify-between mb-1.5">
                                                      <div className="flex items-center gap-1.5" style={{ fontSize: 11.5, fontWeight: 700, color: "#334155" }}>
                                                        <EditOutlined style={{ color: "#0d6e65" }} />
                                                        <span>Edit Rephrased Query (Customize before executing on {selectedTablesForExecution.join(", ")}):</span>
                                                      </div>
                                                      <span style={{ fontSize: 10.5, color: "#94a3b8" }}>
                                                        Editable — tweak columns or filters
                                                      </span>
                                                    </div>

                                                    <Input.TextArea
                                                      value={editableRephrasedQuery}
                                                      onChange={(e) => setEditableRephrasedQuery(e.target.value)}
                                                      rows={2}
                                                      style={{
                                                        fontSize: 12.5,
                                                        fontWeight: 500,
                                                        fontFamily: "var(--font-mono, monospace)",
                                                        color: "#0f172a",
                                                        borderRadius: 6,
                                                        borderColor: "#cbd5e1",
                                                      }}
                                                      placeholder="Edit your query here..."
                                                    />
                                                  </div>
                                                </div>
                                              )}
                                            </div>
                                          )}

                                          {/* Action Execution Buttons */}
                                          <div className="flex items-center gap-2 pt-2 border-t border-teal-200/60 dark:border-teal-900/60 flex-wrap">
                                            {isRephraseEnabled ? (
                                              <>
                                                <Button
                                                  type="primary"
                                                  size="middle"
                                                  disabled={selectedTablesForExecution.length === 0}
                                                  style={{
                                                    borderRadius: 8,
                                                    fontWeight: 700,
                                                    backgroundColor: selectedTablesForExecution.length > 0 ? "#0d6e65" : undefined,
                                                    borderColor: selectedTablesForExecution.length > 0 ? "#0d6e65" : undefined,
                                                  }}
                                                  onClick={() => {
                                                    const sel = [...selectedTablesForExecution];
                                                    const strat = sel.length > 1 ? multiTableStrategy : undefined;
                                                    handleExecuteRephrasedQuery(sel, strat);
                                                  }}
                                                >
                                                  Execute Rephrased Query on {selectedTablesForExecution.length} Selected Table{selectedTablesForExecution.length === 1 ? "" : "s"}
                                                  {selectedTablesForExecution.length > 1 ? (multiTableStrategy === "separate" ? " (Separate)" : " (Union)") : ""}
                                                </Button>

                                                <Button
                                                  size="middle"
                                                  disabled={selectedTablesForExecution.length === 0}
                                                  style={{ borderRadius: 8, fontSize: 12 }}
                                                  onClick={() => {
                                                    const sel = [...selectedTablesForExecution];
                                                    const strat = sel.length > 1 ? multiTableStrategy : undefined;
                                                    const origQ = activePendingQuery || userQuery;
                                                    setDisambiguationData(null);
                                                    setSelectedTablesForExecution([]);
                                                    setTableSearchFilter("");
                                                    handleRunQuery(origQ, undefined, sel, strat);
                                                  }}
                                                >
                                                  Execute Original Query (&quot;{(activePendingQuery || userQuery).length > 25 ? (activePendingQuery || userQuery).slice(0, 25) + "..." : (activePendingQuery || userQuery)}&quot;)
                                                </Button>
                                              </>
                                            ) : (
                                              <Button
                                                type="primary"
                                                size="middle"
                                                disabled={selectedTablesForExecution.length === 0}
                                                style={{
                                                  borderRadius: 8,
                                                  fontWeight: 700,
                                                  backgroundColor: selectedTablesForExecution.length > 0 ? "#0d6e65" : undefined,
                                                  borderColor: selectedTablesForExecution.length > 0 ? "#0d6e65" : undefined,
                                                }}
                                                onClick={() => {
                                                  const sel = [...selectedTablesForExecution];
                                                  const strat = sel.length > 1 ? multiTableStrategy : undefined;
                                                  const origQ = activePendingQuery || userQuery;
                                                  setDisambiguationData(null);
                                                  setSelectedTablesForExecution([]);
                                                  setTableSearchFilter("");
                                                  handleRunQuery(origQ, undefined, sel, strat);
                                                }}
                                              >
                                                Execute on {selectedTablesForExecution.length} Selected Table{selectedTablesForExecution.length === 1 ? "" : "s"}
                                                {selectedTablesForExecution.length > 1 ? (multiTableStrategy === "separate" ? " (Separate)" : " (Union)") : ""}
                                              </Button>
                                            )}

                                            <Button
                                              type="text"
                                              danger
                                              size="small"
                                              onClick={() => {
                                                setDisambiguationData(null);
                                                setActivePendingQuery(null);
                                                setStreamEvents([]);
                                                setSelectedTablesForExecution([]);
                                                setActiveSelectedTables([]);
                                                setActiveExecutionStrategy(undefined);
                                                setActiveResolvedEntities([]);
                                                setTableSearchFilter("");
                                              }}
                                            >
                                              Cancel
                                            </Button>
                                          </div>
                                        </div>
                                      );
                                    })()}
                                  </div>
                                ) : (
                                  <div>
                                    <p className="text-xs text-gray-500 dark:text-gray-400 mt-1 mb-4">
                                      {disambiguationData.entity_type === "column"
                                        ? "Multiple columns matched equally well. Pick one below — your choice will be saved as a synonym for future questions:"
                                        : disambiguationData.entity_type === "value"
                                        ? "Multiple stored values matched. Pick the exact value you meant — your choice will be saved as a synonym for future questions:"
                                        : disambiguationData.entity_type === "column_value"
                                        ? `Close matching values found${disambiguationData.disambiguation_context?.table && disambiguationData.disambiguation_context?.column ? ` in ${disambiguationData.disambiguation_context.table}.${disambiguationData.disambiguation_context.column}` : ""}${disambiguationData.disambiguation_context?.original_term ? ` for "${disambiguationData.disambiguation_context.original_term}"` : ""}. Pick the exact value — it will be cached in KB knowledge for future queries:`
                                        : "Multiple matching records were found in the database. Please select which one you want to inspect, or query all of them:"}
                                    </p>
                                    {activeSelectedTables.length > 0 && disambiguationData.entity_type === "column_value" && (
                                      <div className="mb-3 flex items-center gap-1.5 flex-wrap text-xs text-teal-800 dark:text-teal-300">
                                        <span>Target table(s):</span>
                                        {activeSelectedTables.map((t) => (
                                          <Tag key={t} color="cyan" style={{ margin: 0, borderRadius: 6 }}>{t}</Tag>
                                        ))}
                                      </div>
                                    )}
                                    <div className="flex flex-wrap items-center gap-2.5">
                                      {disambiguationData.options.map((opt: any, idx: number) => {
                                        const isAll = opt.id === "all" || Array.isArray(opt.id);
                                        const probPct = typeof opt.probability === "number" ? Math.round(opt.probability * 100) : null;
                                        return (
                                          <Button
                                            key={idx}
                                            type={isAll ? "default" : "primary"}
                                            style={{
                                              borderRadius: 8,
                                              fontWeight: 600,
                                              borderColor: isAll ? "#d97706" : "#0d6e65",
                                              color: isAll ? "#d97706" : "#ffffff",
                                              backgroundColor: isAll ? "#ffffff" : "#0d6e65",
                                              boxShadow: "0 2px 4px rgba(0,0,0,0.08)",
                                            }}
                                            onClick={() => handleSelectDisambiguation(opt)}
                                          >
                                            <span>{opt.value || opt.label || opt.name}</span>
                                            {probPct !== null && (
                                              <span className="ml-1.5 text-[10px] px-1.5 py-0.5 rounded bg-white/20">
                                                {probPct}%
                                              </span>
                                            )}
                                          </Button>
                                        );
                                      })}
                                      <Button
                                        type="text"
                                        danger
                                        size="small"
                                        onClick={() => {
                                          setDisambiguationData(null);
                                          setActivePendingQuery(null);
                                          setStreamEvents([]);
                                          setActiveSelectedTables([]);
                                          setActiveExecutionStrategy(undefined);
                                          setActiveResolvedEntities([]);
                                        }}
                                      >
                                        Cancel
                                      </Button>
                                    </div>
                                  </div>
                                )}
                              </div>
                            </div>
                          </div>
                        )}

                        {/* Active Pending Turn: Always show user bubble above pipeline progress during streaming / error / cancel / disambiguation */}
                        {(queryLoading || streamError || isCancelled || (disambiguationData && activePendingQuery)) && (
                          <div className="flex flex-col gap-3 mt-1">
                            {activePendingQuery && (
                              <div className="flex items-start justify-end gap-2.5">
                                <div className="flex flex-col items-end gap-1 max-w-2xl">
                                  <div className="bg-teal-600 text-white px-4 py-2.5 rounded-2xl rounded-tr-sm text-sm font-medium shadow-sm break-words whitespace-pre-wrap">
                                    {activePendingQuery}
                                  </div>
                                </div>
                                <div className="w-8 h-8 rounded-full bg-gradient-to-br from-[#0fb5a1] to-[#0a8576] text-white font-bold text-xs flex items-center justify-center shrink-0 mt-1 shadow-sm">
                                  {userInitials}
                                </div>
                              </div>
                            )}

                            {(queryLoading || streamError || isCancelled) && (
                              <div className="pl-0 md:pl-10">
                                <DatabasePipelineProgress
                                  forceShow={false}
                                  events={streamEvents}
                                  isStreaming={queryLoading}
                                  onCancel={handleCancelQuery}
                                  error={streamError}
                                  cancelled={isCancelled}
                                />
                              </div>
                            )}
                          </div>
                        )}

                        <div ref={bottomRef} />
                          </div>
                          </div>
                        </div>

                        {/* Shared Full Cell Detail Modal */}
                        <Modal
                          open={!!detailModalData}
                          onCancel={() => setDetailModalData(null)}
                          footer={[
                            <Button key="close" type="primary" onClick={() => setDetailModalData(null)}>
                              Close
                            </Button>,
                          ]}
                          title={
                            <div className="flex items-center gap-2">
                              <FileTextOutlined className="text-teal-500" />
                              <span className="text-sm font-semibold text-[var(--app-text)]">
                                {detailModalData?.title || "Field Content"}
                              </span>
                            </div>
                          }
                          width={680}
                          centered
                        >
                          <div className="max-h-[60vh] overflow-y-auto p-4 rounded-xl bg-[var(--app-surface-muted)] border border-[var(--app-border)] font-sans text-xs leading-relaxed text-[var(--app-text)] whitespace-pre-wrap select-text custom-scrollbar mt-3">
                            {detailModalData?.content}
                          </div>
                        </Modal>
                      </div>
                    ),
                  },
                  {
                    key: "telemetry",
                    label: (
                      <span className="flex items-center gap-1">
                        <ThunderboltOutlined /> Operations & Telemetry
                      </span>
                    ),
                    children: (
                      <div className="flex flex-col gap-4">
                        {/* Health & Diagnostic Probe Card */}
                        <div
                          style={{
                            backgroundColor: "#ffffff",
                            border: "1px solid #e2e8f0",
                            borderRadius: 16,
                            padding: "20px 22px",
                            boxShadow: "0 2px 10px rgba(0, 0, 0, 0.03)",
                          }}
                        >
                          {/* Header */}
                          <div className="flex items-center justify-between pb-4 border-b border-slate-100">
                            <div className="flex items-center gap-2.5">
                              <div
                                style={{
                                  width: 36,
                                  height: 36,
                                  borderRadius: 10,
                                  backgroundColor: "#f0fdfa",
                                  border: "1px solid #99f6e4",
                                  color: "#0d9488",
                                  display: "flex",
                                  alignItems: "center",
                                  justifyContent: "center",
                                }}
                              >
                                <SafetyCertificateOutlined style={{ fontSize: 18 }} />
                              </div>
                              <div>
                                <h3 style={{ margin: 0, fontSize: 15, fontWeight: 750, color: "#0f172a" }}>
                                  Subsystem Health & Diagnostics Probe
                                </h3>
                                <p style={{ margin: 0, fontSize: 11.5, color: "#64748b", marginTop: 2 }}>
                                  Live connection probe and runtime security posture
                                </p>
                              </div>
                            </div>

                            <Button
                              size="small"
                              icon={<SyncOutlined spin={metricsLoading} style={{ fontSize: 11 }} />}
                              onClick={() => fetchMetricsAndHealth(selectedKb.id)}
                              style={{
                                borderRadius: 8,
                                fontSize: 12,
                                fontWeight: 600,
                                borderColor: "#cbd5e1",
                                color: "#334155",
                                height: 32,
                                paddingLeft: 12,
                                paddingRight: 12,
                              }}
                              className="hover:border-teal-500 hover:text-teal-600"
                            >
                              Run Diagnostics
                            </Button>
                          </div>

                          {/* 4 Health Status Cards */}
                          <div className="grid grid-cols-2 sm:grid-cols-2 xl:grid-cols-4 gap-3.5 mt-4">
                            {/* 1. Connectivity */}
                            <div
                              style={{
                                padding: "14px 16px",
                                borderRadius: 12,
                                backgroundColor: healthData?.status === "HEALTHY" ? "#f0fdf4" : "#fef2f2",
                                border: healthData?.status === "HEALTHY" ? "1px solid #bbf7d0" : "1px solid #fecaca",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 90,
                              }}
                            >
                              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                                <span style={{ fontSize: 12, fontWeight: 700, color: "#475569" }}>
                                  Connectivity
                                </span>
                                <span
                                  style={{
                                    width: 7,
                                    height: 7,
                                    borderRadius: "50%",
                                    backgroundColor: healthData?.status === "HEALTHY" ? "#10b981" : "#ef4444",
                                  }}
                                />
                              </div>
                              <div style={{ marginTop: 8 }}>
                                <span
                                  style={{
                                    fontSize: 11.5,
                                    fontWeight: 800,
                                    padding: "3px 9px",
                                    borderRadius: 9999,
                                    backgroundColor: healthData?.status === "HEALTHY" ? "#dcfce7" : "#fee2e2",
                                    color: healthData?.status === "HEALTHY" ? "#15803d" : "#b91c1c",
                                    border: healthData?.status === "HEALTHY" ? "1px solid #86efac" : "1px solid #fca5a5",
                                    display: "inline-flex",
                                    alignItems: "center",
                                    gap: 5,
                                    whiteSpace: "nowrap",
                                  }}
                                >
                                  {healthData?.status === "HEALTHY" ? "✓ HEALTHY" : (healthData?.status || "UNKNOWN")}
                                </span>
                              </div>
                            </div>

                            {/* 2. Target DB Ping */}
                            <div
                              style={{
                                padding: "14px 16px",
                                borderRadius: 12,
                                backgroundColor: "#f8fafc",
                                border: "1px solid #e2e8f0",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 90,
                              }}
                            >
                              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                                <span style={{ fontSize: 12, fontWeight: 700, color: "#475569" }}>
                                  Target DB Ping
                                </span>
                                <span style={{ fontSize: 13, color: "#0d9488" }}>⚡</span>
                              </div>
                              <div style={{ marginTop: 8, display: "flex", alignItems: "baseline", gap: 3 }}>
                                <span style={{ fontSize: 20, fontWeight: 850, fontFamily: "ui-monospace, monospace", color: "#0f766e" }}>
                                  {healthData?.database_ping_ms !== undefined ? healthData.database_ping_ms : "N/A"}
                                </span>
                                {healthData?.database_ping_ms !== undefined && (
                                  <span style={{ fontSize: 11.5, fontWeight: 600, color: "#64748b" }}>ms</span>
                                )}
                              </div>
                            </div>

                            {/* 3. Read-Only Policy */}
                            <div
                              style={{
                                padding: "14px 16px",
                                borderRadius: 12,
                                backgroundColor: "#f0f9ff",
                                border: "1px solid #bae6fd",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 90,
                              }}
                            >
                              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                                <span style={{ fontSize: 12, fontWeight: 700, color: "#0369a1" }}>
                                  Read-Only Policy
                                </span>
                                <span style={{ fontSize: 12, color: "#0284c7" }}>🔒</span>
                              </div>
                              <div style={{ marginTop: 8 }}>
                                <span
                                  style={{
                                    fontSize: 11,
                                    fontWeight: 750,
                                    padding: "3px 8px",
                                    borderRadius: 9999,
                                    backgroundColor: "#e0f2fe",
                                    color: "#0369a1",
                                    border: "1px solid #7dd3fc",
                                    display: "inline-block",
                                    whiteSpace: "nowrap",
                                  }}
                                >
                                  READ-ONLY (SELECT)
                                </span>
                              </div>
                            </div>

                            {/* 4. Schema State */}
                            <div
                              style={{
                                padding: "14px 16px",
                                borderRadius: 12,
                                backgroundColor: "#f5f3ff",
                                border: "1px solid #ddd6fe",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 90,
                              }}
                            >
                              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                                <span style={{ fontSize: 12, fontWeight: 700, color: "#6d28d9" }}>
                                  Schema State
                                </span>
                                <span style={{ fontSize: 12, color: "#7c3aed" }}>📊</span>
                              </div>
                              <div style={{ marginTop: 8 }}>
                                <span
                                  style={{
                                    fontSize: 11,
                                    fontWeight: 750,
                                    padding: "3px 8px",
                                    borderRadius: 9999,
                                    backgroundColor: "#ede9fe",
                                    color: "#6d28d9",
                                    border: "1px solid #c4b5fd",
                                    display: "inline-block",
                                  }}
                                >
                                  {healthData?.schema_freshness_status || "CURRENT"}
                                </span>
                              </div>
                            </div>
                          </div>
                        </div>

                        {/* Operational KPIs Card */}
                        <div
                          style={{
                            backgroundColor: "#ffffff",
                            border: "1px solid #e2e8f0",
                            borderRadius: 16,
                            padding: "20px 22px",
                            boxShadow: "0 2px 10px rgba(0, 0, 0, 0.03)",
                          }}
                        >
                          <div className="pb-3 border-b border-slate-100 flex items-center justify-between">
                            <h3 style={{ margin: 0, fontSize: 15, fontWeight: 750, color: "#0f172a" }}>
                              Production Operational Metrics
                            </h3>
                            <span style={{ fontSize: 11.5, color: "#64748b", fontWeight: 500 }}>
                              Rolling telemetry & driver performance
                            </span>
                          </div>

                          <div className="grid grid-cols-2 sm:grid-cols-3 gap-3.5 mt-4">
                            {/* 1. Success Rate */}
                            <div
                              style={{
                                padding: "15px 16px",
                                borderRadius: 14,
                                backgroundColor: "#ffffff",
                                border: "1px solid #e2e8f0",
                                boxShadow: "0 1px 3px rgba(0,0,0,0.02)",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 96,
                              }}
                              className="hover:border-slate-300 hover:shadow-xs transition-all"
                            >
                              <div className="flex items-center justify-between gap-1">
                                <span style={{ fontSize: 12.5, fontWeight: 650, color: "#64748b" }} title="Success Rate">
                                  Success Rate
                                </span>
                                <span style={{ fontSize: 13, color: "#059669" }}>✓</span>
                              </div>
                              <div style={{ marginTop: 8, display: "flex", alignItems: "baseline", gap: 3 }}>
                                <span style={{ fontSize: 22, fontWeight: 800, color: "#059669", fontFamily: "ui-monospace, monospace", lineHeight: 1 }}>
                                  {metricsData ? (metricsData.rates.query_success_rate * 100).toFixed(1) : "100.0"}
                                </span>
                                <span style={{ fontSize: 12, fontWeight: 600, color: "#059669" }}>%</span>
                              </div>
                            </div>

                            {/* 2. Total Queries */}
                            <div
                              style={{
                                padding: "15px 16px",
                                borderRadius: 14,
                                backgroundColor: "#ffffff",
                                border: "1px solid #e2e8f0",
                                boxShadow: "0 1px 3px rgba(0,0,0,0.02)",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 96,
                              }}
                              className="hover:border-slate-300 hover:shadow-xs transition-all"
                            >
                              <div className="flex items-center justify-between gap-1">
                                <span style={{ fontSize: 12.5, fontWeight: 650, color: "#64748b" }} title="Total Queries">
                                  Total Queries
                                </span>
                                <span style={{ fontSize: 13, color: "#64748b" }}>📊</span>
                              </div>
                              <div style={{ marginTop: 8, display: "flex", alignItems: "baseline", gap: 2 }}>
                                <span style={{ fontSize: 22, fontWeight: 800, color: "#1e293b", fontFamily: "ui-monospace, monospace", lineHeight: 1 }}>
                                  {metricsData?.counts.total_queries || 0}
                                </span>
                              </div>
                            </div>

                            {/* 3. P95 Latency */}
                            <div
                              style={{
                                padding: "15px 16px",
                                borderRadius: 14,
                                backgroundColor: "#ffffff",
                                border: "1px solid #e2e8f0",
                                boxShadow: "0 1px 3px rgba(0,0,0,0.02)",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 96,
                              }}
                              className="hover:border-slate-300 hover:shadow-xs transition-all"
                            >
                              <div className="flex items-center justify-between gap-1">
                                <span style={{ fontSize: 12.5, fontWeight: 650, color: "#64748b" }} title="P95 Latency">
                                  P95 Latency
                                </span>
                                <span style={{ fontSize: 13, color: "#0284c7" }}>⚡</span>
                              </div>
                              <div style={{ marginTop: 8, display: "flex", alignItems: "baseline", gap: 3 }}>
                                <span style={{ fontSize: 22, fontWeight: 800, color: "#0284c7", fontFamily: "ui-monospace, monospace", lineHeight: 1 }}>
                                  {metricsData?.latencies_ms.total.p95 ? metricsData.latencies_ms.total.p95.toFixed(0) : "0"}
                                </span>
                                <span style={{ fontSize: 12, fontWeight: 600, color: "#64748b" }}>ms</span>
                              </div>
                            </div>

                            {/* 4. DB Driver Avg */}
                            <div
                              style={{
                                padding: "15px 16px",
                                borderRadius: 14,
                                backgroundColor: "#ffffff",
                                border: "1px solid #e2e8f0",
                                boxShadow: "0 1px 3px rgba(0,0,0,0.02)",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 96,
                              }}
                              className="hover:border-slate-300 hover:shadow-xs transition-all"
                            >
                              <div className="flex items-center justify-between gap-1">
                                <span style={{ fontSize: 12.5, fontWeight: 650, color: "#64748b" }} title="DB Driver Avg">
                                  DB Driver Avg
                                </span>
                                <span style={{ fontSize: 13, color: "#7c3aed" }}>⏱️</span>
                              </div>
                              <div style={{ marginTop: 8, display: "flex", alignItems: "baseline", gap: 3 }}>
                                <span style={{ fontSize: 22, fontWeight: 800, color: "#7c3aed", fontFamily: "ui-monospace, monospace", lineHeight: 1 }}>
                                  {metricsData?.latencies_ms.database_execution.avg ? metricsData.latencies_ms.database_execution.avg.toFixed(1) : "0"}
                                </span>
                                <span style={{ fontSize: 12, fontWeight: 600, color: "#64748b" }}>ms</span>
                              </div>
                            </div>

                            {/* 5. Security Rejections */}
                            <div
                              style={{
                                padding: "15px 16px",
                                borderRadius: 14,
                                backgroundColor: "#ffffff",
                                border: "1px solid #e2e8f0",
                                boxShadow: "0 1px 3px rgba(0,0,0,0.02)",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 96,
                              }}
                              className="hover:border-slate-300 hover:shadow-xs transition-all"
                            >
                              <div className="flex items-center justify-between gap-1">
                                <span style={{ fontSize: 12.5, fontWeight: 650, color: "#64748b" }} title="Security Rejections">
                                  Security Rejections
                                </span>
                                <span style={{ fontSize: 13, color: metricsData?.counts.security_rejections ? "#e11d48" : "#059669" }}>🛡️</span>
                              </div>
                              <div style={{ marginTop: 8, display: "flex", alignItems: "baseline", gap: 2 }}>
                                <span
                                  style={{
                                    fontSize: 22,
                                    fontWeight: 800,
                                    color: metricsData?.counts.security_rejections ? "#e11d48" : "#059669",
                                    fontFamily: "ui-monospace, monospace",
                                    lineHeight: 1,
                                  }}
                                >
                                  {metricsData?.counts.security_rejections || 0}
                                </span>
                              </div>
                            </div>

                            {/* 6. Fallback Rate */}
                            <div
                              style={{
                                padding: "15px 16px",
                                borderRadius: 14,
                                backgroundColor: "#ffffff",
                                border: "1px solid #e2e8f0",
                                boxShadow: "0 1px 3px rgba(0,0,0,0.02)",
                                display: "flex",
                                flexDirection: "column",
                                justifyContent: "space-between",
                                minHeight: 96,
                              }}
                              className="hover:border-slate-300 hover:shadow-xs transition-all"
                            >
                              <div className="flex items-center justify-between gap-1">
                                <span style={{ fontSize: 12.5, fontWeight: 650, color: "#64748b" }} title="Fallback Rate">
                                  Fallback Rate
                                </span>
                                <span style={{ fontSize: 13, color: "#d97706" }}>🔄</span>
                              </div>
                              <div style={{ marginTop: 8, display: "flex", alignItems: "baseline", gap: 3 }}>
                                <span style={{ fontSize: 22, fontWeight: 800, color: "#d97706", fontFamily: "ui-monospace, monospace", lineHeight: 1 }}>
                                  {metricsData ? (metricsData.rates.fallback_rate * 100).toFixed(1) : "0.0"}
                                </span>
                                <span style={{ fontSize: 12, fontWeight: 600, color: "#d97706" }}>%</span>
                              </div>
                            </div>
                          </div>
                        </div>

                        {/* Pipeline Stage Latencies Breakdown */}
                        <div
                          style={{
                            backgroundColor: "#ffffff",
                            border: "1px solid #e2e8f0",
                            borderRadius: 16,
                            padding: "20px 22px",
                            boxShadow: "0 2px 10px rgba(0, 0, 0, 0.03)",
                          }}
                        >
                          <div className="pb-3 border-b border-slate-100 flex items-center justify-between">
                            <h3 style={{ margin: 0, fontSize: 15, fontWeight: 750, color: "#0f172a" }}>
                              Stage Latency Breakdown & Observability Overview
                            </h3>
                            <span style={{ fontSize: 11.5, color: "#64748b", fontWeight: 500 }}>
                              5-stage query execution pipeline
                            </span>
                          </div>

                          <div className="flex flex-col divide-y divide-slate-100 mt-2">
                            {[
                              {
                                step: "1",
                                title: "Schema Retrieval (Phase 2A)",
                                desc: "Semantic cosine ranking & join graph discovery",
                              },
                              {
                                step: "2",
                                title: "Query Planning (Phase 2B)",
                                desc: "QueryPlanIR schema validation & join safety",
                              },
                              {
                                step: "3",
                                title: "Candidate SQL Generation & AST Policy (Phase 2B)",
                                desc: "Parameterization & strict read-only AST boundary",
                              },
                              {
                                step: "4",
                                title: "Safe Driver Execution (Phase 2C)",
                                desc: "asyncpg read-only session with strict timeouts",
                              },
                              {
                                step: "5",
                                title: "Grounded Synthesis & Verification (Phase 2D)",
                                desc: "Deterministic fast-path & entity anti-hallucination verification",
                              },
                            ].map((stage, idx) => (
                              <div key={idx} className="flex flex-col sm:flex-row sm:items-center justify-between py-2.5 gap-2">
                                <div className="flex items-center gap-2.5">
                                  <span
                                    style={{
                                      width: 22,
                                      height: 22,
                                      borderRadius: "50%",
                                      backgroundColor: "#f0fdfa",
                                      color: "#0f766e",
                                      border: "1px solid #99f6e4",
                                      display: "flex",
                                      alignItems: "center",
                                      justifyContent: "center",
                                      fontSize: 11,
                                      fontWeight: 800,
                                    }}
                                  >
                                    {stage.step}
                                  </span>
                                  <span style={{ fontSize: 12.5, fontWeight: 650, color: "#334155" }}>
                                    {stage.title}
                                  </span>
                                </div>
                                <span
                                  style={{
                                    fontSize: 12,
                                    fontFamily: "ui-monospace, monospace",
                                    fontWeight: 500,
                                    color: "#0f766e",
                                    backgroundColor: "#f8fafc",
                                    padding: "2px 8px",
                                    borderRadius: 6,
                                    border: "1px solid #e2e8f0",
                                  }}
                                >
                                  {stage.desc}
                                </span>
                              </div>
                            ))}
                          </div>
                        </div>
                      </div>
                    ),
                  },
                  {
                    key: "audit",
                    label: (
                      <span className="flex items-center gap-1">
                        <SafetyCertificateOutlined /> Audit Trail & Compliance
                      </span>
                    ),
                    children: (
                      <Card
                        title={
                          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                            <span>Historical Query Execution Audit Trail</span>
                            <Space>
                              <Select
                                value={auditStatusFilter}
                                onChange={(val) => {
                                  setAuditStatusFilter(val);
                                  if (selectedKb) fetchAuditLogs(selectedKb.id, 1, val);
                                }}
                                style={{ width: 160 }}
                                options={[
                                  { value: "ALL", label: "All Statuses" },
                                  { value: "SUCCESS", label: "SUCCESS" },
                                  { value: "SECURITY_REJECTED", label: "SECURITY_REJECTED" },
                                  { value: "QUERY_FAILED", label: "QUERY_FAILED" },
                                ]}
                              />
                              <Button
                                icon={<SyncOutlined spin={auditLoading} />}
                                onClick={() => selectedKb && fetchAuditLogs(selectedKb.id, auditPage, auditStatusFilter)}
                              >
                                Refresh
                              </Button>
                            </Space>
                          </div>
                        }
                        style={{
                          background: "var(--app-surface)",
                          borderColor: "var(--app-border)",
                          borderRadius: 12,
                        }}
                      >
                        <div className="mb-3 text-xs text-gray-400">
                          <Tag color="cyan">Zero-Data Leakage Enforced</Tag>
                          SQL parameter values are type-abstracted and database row contents are never logged.
                        </div>
                        <Table
                          size="small"
                          loading={auditLoading}
                          dataSource={auditLogs.map((item) => ({ ...item, key: item.id }))}
                          columns={[
                            {
                              title: "Timestamp",
                              dataIndex: "request_timestamp",
                              key: "time",
                              render: (ts: string) => new Date(ts).toLocaleTimeString(),
                              width: 100,
                            },
                            {
                              title: "Sanitized Question",
                              dataIndex: "sanitized_user_query",
                              key: "query",
                              ellipsis: true,
                            },
                            {
                              title: "Status",
                              dataIndex: "final_status",
                              key: "status",
                              width: 140,
                              render: (st: string) => {
                                let color = "green";
                                if (st === "SECURITY_REJECTED") color = "red";
                                if (st === "QUERY_FAILED") color = "orange";
                                return <Tag color={color}>{st}</Tag>;
                              },
                            },
                            {
                              title: "Latency",
                              dataIndex: "total_latency_ms",
                              key: "latency",
                              width: 100,
                              render: (ms: number) => `${ms.toFixed(1)} ms`,
                            },
                            {
                              title: "Rows",
                              dataIndex: "row_count",
                              key: "rows",
                              width: 70,
                            },
                            {
                              title: "Action",
                              key: "action",
                              width: 90,
                              render: (_: any, record: AuditLogEntry) => (
                                <Button
                                  size="small"
                                  type="link"
                                  onClick={() => {
                                    setInspectedTrace(record);
                                    setObservabilityOpen(true);
                                  }}
                                >
                                  Inspect
                                </Button>
                              ),
                            },
                          ]}
                          pagination={{
                            current: auditPage,
                            pageSize: 20,
                            total: auditTotal,
                            onChange: (p) => selectedKb && fetchAuditLogs(selectedKb.id, p, auditStatusFilter),
                          }}
                          scroll={{ x: "max-content" }}
                        />
                      </Card>
                    ),
                  },
                  {
                    key: "sync",
                    label: (
                      <span style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 650, fontSize: 13 }}>
                        <SyncOutlined style={{ color: activeTab === "sync" ? "#0d6e65" : "#94a3b8" }} />
                        Live Sync & Profiles
                      </span>
                    ),
                    children: (
                      <div className="flex flex-col gap-4">
                        <Card
                          size="small"
                          style={{ borderRadius: 12 }}
                          title={
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <span className="font-bold text-slate-800">Live Structured Record Sync & Reconciliation</span>
                              <Space wrap>
                                <Button
                                  size="small"
                                  icon={<SyncOutlined />}
                                  loading={triggerSyncLoading === "incremental"}
                                  onClick={() => handleTriggerRecordSync("incremental")}
                                >
                                  Incremental Sync
                                </Button>
                                <Button
                                  size="small"
                                  icon={<DatabaseOutlined />}
                                  loading={triggerSyncLoading === "initial"}
                                  onClick={() => handleTriggerRecordSync("initial")}
                                >
                                  Full Backfill
                                </Button>
                                <Button
                                  size="small"
                                  type="primary"
                                  style={{ backgroundColor: "#0d6e65", borderColor: "#0d6e65" }}
                                  loading={triggerSyncLoading === "reconcile"}
                                  onClick={() => handleTriggerRecordSync("reconcile")}
                                >
                                  Snapshot Reconcile
                                </Button>
                              </Space>
                            </div>
                          }
                        >
                          {syncPanelLoading && !syncStatusData ? (
                            <Spin />
                          ) : (
                            <div className="flex flex-col gap-4">
                              {syncStatusData?.checkpoints && syncStatusData.checkpoints.length > 0 ? (
                                <Table
                                  size="small"
                                  rowKey={(r) => `${r.schema_name}.${r.table_name}`}
                                  pagination={false}
                                  dataSource={syncStatusData.checkpoints}
                                  columns={[
                                    {
                                      title: "Entity Table",
                                      key: "table",
                                      render: (_, r) => <Tag color="cyan">{`${r.schema_name}.${r.table_name}`}</Tag>,
                                    },
                                    {
                                      title: "Status",
                                      dataIndex: "active_status",
                                      key: "active_status",
                                      render: (st) => (
                                        <Tag color={st === "IDLE" ? "green" : st === "ERROR" ? "red" : "blue"}>
                                          {st || "IDLE"}
                                        </Tag>
                                      ),
                                    },
                                    {
                                      title: "Lag (sec)",
                                      dataIndex: "sync_lag_seconds",
                                      key: "lag",
                                      render: (v) => (v !== null && v !== undefined ? `${Number(v).toFixed(1)}s` : "—"),
                                    },
                                    {
                                      title: "Last Cursor",
                                      key: "cursor",
                                      render: (_, r) => (
                                        <span className="font-mono text-[11px] text-slate-600">
                                          {r.watermark_ts ? `${r.watermark_ts} (${r.watermark_pk || ""})` : "Not synced yet"}
                                        </span>
                                      ),
                                    },
                                    {
                                      title: "Last Reconciled",
                                      dataIndex: "last_reconciliation_at",
                                      key: "reconcile",
                                      render: (v) => (v ? new Date(v).toLocaleString() : "Never"),
                                    },
                                  ]}
                                />
                              ) : (
                                <Alert
                                  type="info"
                                  showIcon
                                  title="No sync checkpoints yet. Configure an Entity Profile below and trigger a Full Backfill."
                                />
                              )}

                              {syncStatusData?.recent_runs && syncStatusData.recent_runs.length > 0 && (
                                <div>
                                  <Text strong className="text-xs text-slate-600 block mb-2">Recent Sync Runs</Text>
                                  <Table
                                    size="small"
                                    rowKey="id"
                                    pagination={false}
                                    dataSource={syncStatusData.recent_runs.slice(0, 8)}
                                    columns={[
                                      { title: "Mode", dataIndex: "mode", key: "mode", render: (v) => <Tag>{v}</Tag> },
                                      {
                                        title: "Status",
                                        dataIndex: "status",
                                        key: "status",
                                        render: (v) => (
                                          <Tag color={v === "SUCCESS" || v === "completed" || v === "success" ? "green" : v === "FAILED" || v === "failed" ? "red" : "blue"}>
                                            {v}
                                          </Tag>
                                        ),
                                      },
                                      { title: "Scanned", dataIndex: "rows_scanned", key: "rows_scanned" },
                                      { title: "Inserted", dataIndex: "rows_inserted", key: "rows_inserted" },
                                      { title: "Updated", dataIndex: "rows_updated", key: "rows_updated" },
                                      { title: "Embedded", dataIndex: "rows_reembedded", key: "rows_reembedded" },
                                      { title: "Deleted", dataIndex: "rows_marked_deleted", key: "rows_marked_deleted" },
                                    ]}
                                  />
                                </div>
                              )}
                            </div>
                          )}
                        </Card>

                        <Card
                          size="small"
                          style={{ borderRadius: 12 }}
                          title={
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <span className="font-bold text-slate-800">Configured Structured Entity Profiles</span>
                              <Button
                                size="small"
                                type="primary"
                                icon={<PlusOutlined />}
                                style={{ backgroundColor: "#0d6e65", borderColor: "#0d6e65" }}
                                onClick={() => setProfileModalOpen(true)}
                              >
                                Configure Entity Profile
                              </Button>
                            </div>
                          }
                        >
                          {structuredProfiles.length > 0 ? (
                            <Table
                              size="small"
                              rowKey={(p) => `${p.schema_name}.${p.table_name}`}
                              pagination={false}
                              dataSource={structuredProfiles}
                              columns={[
                                {
                                  title: "Table",
                                  key: "table",
                                  render: (_, p) => <Tag color="teal">{`${p.schema_name}.${p.table_name}`}</Tag>,
                                },
                                {
                                  title: "PK / Business Key",
                                  key: "keys",
                                  render: (_, p) => (
                                    <span className="font-mono text-xs">
                                      {p.primary_key} / {p.business_key || p.primary_key}
                                    </span>
                                  ),
                                },
                                {
                                  title: "Status Col",
                                  dataIndex: "status_column",
                                  key: "status_column",
                                  render: (v) => <span className="font-mono text-xs">{v || "—"}</span>,
                                },
                                {
                                  title: "PII Blocked",
                                  dataIndex: "pii_blocked_columns",
                                  key: "pii",
                                  render: (cols: string[] = []) => (
                                    <span className="text-xs text-slate-600">{cols.length} protected</span>
                                  ),
                                },
                                {
                                  title: "Status Mapping",
                                  key: "actions",
                                  render: (_, p) => (
                                    <Button
                                      size="small"
                                      icon={<EditOutlined />}
                                      onClick={() => {
                                        setStatusMapTargetSchema(p.schema_name || "public");
                                        setStatusMapTargetTable(p.table_name);
                                        setStatusMapVersion(p.status_mapping_version || "v1");
                                        setStatusMapJson(JSON.stringify(p.status_mapping || {}, null, 2));
                                        setStatusMapModalOpen(true);
                                      }}
                                    >
                                      Status Mapping ({p.status_mapping_version || "v1"})
                                    </Button>
                                  ),
                                },
                              ]}
                            />
                          ) : (
                            <Empty description="No Structured Entity Profile configured yet (click Configure Entity Profile for ticket or custom operational tables)." />
                          )}
                        </Card>
                      </div>
                    ),
                  },
                  {
                    key: "duckdb",
                    label: (
                      <span style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 650, fontSize: 13 }}>
                        <TableOutlined style={{ color: activeTab === "duckdb" ? "#0d6e65" : "#94a3b8" }} />
                        DuckDB Table Knowledgebase ({duckdbTables.length})
                      </span>
                    ),
                    children: (
                      <div className="flex flex-col gap-4">
                        <Card
                          size="small"
                          style={{ borderRadius: 12 }}
                          title={<span className="font-bold text-slate-800">1. Select Table & Load Full Dataset into Agent DuckDB Store</span>}
                        >
                          <div className="grid grid-cols-1 md:grid-cols-12 gap-3 items-end">
                            <div className="md:col-span-4">
                              <Text strong className="text-xs block mb-1">Target AI Agent (Exclusive Isolation)</Text>
                              <Select
                                allowClear
                                showSearch
                                optionFilterProp="label"
                                placeholder="Select Agent owning this table"
                                value={duckdbTargetAgentId}
                                onChange={(val) => setDuckdbTargetAgentId(val)}
                                className="w-full"
                                options={agentsList.map((a) => ({ label: a.name, value: a.id }))}
                              />
                            </div>
                            <div className="md:col-span-5">
                              <Text strong className="text-xs block mb-1">
                                Source Table ({sourceTables.length} discovered)
                              </Text>
                              <Select
                                showSearch
                                optionFilterProp="label"
                                placeholder="Search & pick table (e.g. sftb_ticket)"
                                value={selectedSourceTableKey}
                                onChange={(val) => setSelectedSourceTableKey(val)}
                                className="w-full"
                                loading={duckdbLoading}
                                options={sourceTables.map((t) => ({
                                  label: `${t.schema_name}.${t.table_name} (${t.column_count} cols${t.primary_key_columns.length ? ` • PK: ${t.primary_key_columns.join(",")}` : ""})`,
                                  value: `${t.schema_name}.${t.table_name}`,
                                }))}
                              />
                            </div>
                            <div className="md:col-span-3 flex items-center justify-between gap-2">
                              <div className="flex flex-col">
                                <span className="text-[11px] font-semibold text-slate-600">Enable Sync</span>
                                <Switch
                                  size="small"
                                  checked={duckdbInitialSyncEnabled}
                                  onChange={(v) => setDuckdbInitialSyncEnabled(v)}
                                />
                              </div>
                              <Button
                                type="primary"
                                loading={duckdbLoadBusy}
                                icon={<DatabaseOutlined />}
                                style={{ backgroundColor: "#0d6e65", borderColor: "#0d6e65", fontWeight: 700 }}
                                onClick={handleLoadTableToDuckDB}
                              >
                                Load Full Table
                              </Button>
                            </div>
                          </div>
                        </Card>

                        <Card
                          size="small"
                          style={{ borderRadius: 12 }}
                          title={
                            <div className="flex items-center justify-between">
                              <span className="font-bold text-slate-800">2. Agent-Isolated DuckDB Tables & Optional Sync</span>
                              <Button size="small" icon={<SyncOutlined />} onClick={() => selectedKb && fetchSourceTablesAndDuckDB(selectedKb.id)}>
                                Refresh
                              </Button>
                            </div>
                          }
                        >
                          {duckdbTables.length > 0 ? (
                            <Table
                              size="small"
                              rowKey="id"
                              pagination={false}
                              dataSource={duckdbTables}
                              scroll={{ x: "max-content" }}
                              columns={[
                                {
                                  title: "Source Table",
                                  key: "table",
                                  render: (_, r) => <Tag color="teal">{`${r.schema_name}.${r.table_name}`}</Tag>,
                                },
                                {
                                  title: "Exclusive Agent",
                                  dataIndex: "agent_id",
                                  key: "agent_id",
                                  render: (aid) => (
                                    <Tag color="geekblue">{agentsList.find((a) => a.id === aid)?.name || aid}</Tag>
                                  ),
                                },
                                {
                                  title: "Rows / Cols",
                                  key: "counts",
                                  render: (_, r) => (
                                    <span className="font-mono text-xs font-semibold">
                                      {r.row_count.toLocaleString()} rows • {(r.column_schema || []).length} cols
                                    </span>
                                  ),
                                },
                                {
                                  title: "Sync Status",
                                  dataIndex: "sync_status",
                                  key: "sync_status",
                                  render: (st, r) => (
                                    <div className="flex flex-col gap-0.5">
                                      <Tag color={st === "synced" ? "green" : st === "error" ? "red" : "blue"}>
                                        {st?.toUpperCase()}
                                      </Tag>
                                      {r.last_error && (
                                        <span className="text-[10px] text-red-500 max-w-[160px] truncate" title={r.last_error}>
                                          {r.last_error}
                                        </span>
                                      )}
                                    </div>
                                  ),
                                },
                                {
                                  title: "Last Sync / Delta",
                                  key: "sync_meta",
                                  render: (_, r) => (
                                    <div className="text-[11px] text-slate-600">
                                      <div>
                                        {r.last_synced_at
                                          ? `Synced: ${new Date(r.last_synced_at).toLocaleString()}`
                                          : r.last_loaded_at
                                            ? `Loaded: ${new Date(r.last_loaded_at).toLocaleString()}`
                                            : "—"}
                                      </div>
                                      <div className="font-mono text-[10px] text-slate-500">
                                        +{r.last_sync_inserted} / ~{r.last_sync_updated} / -{r.last_sync_deleted}
                                      </div>
                                    </div>
                                  ),
                                },
                                {
                                  title: "Enable Sync",
                                  key: "sync_enabled",
                                  render: (_, r) => (
                                    <Switch
                                      size="small"
                                      checked={Boolean(r.sync_enabled)}
                                      loading={duckdbSyncBusyId === r.id}
                                      onChange={(chk) => handleToggleDuckDBSync(r.id, chk)}
                                    />
                                  ),
                                },
                                {
                                  title: "Actions",
                                  key: "actions",
                                  render: (_, r) => (
                                    <Space size="small">
                                      <Button
                                        size="small"
                                        icon={<EyeOutlined />}
                                        onClick={() => selectedKb && handlePreviewDuckDBTable(selectedKb.id, r.id, 0)}
                                      >
                                        Preview
                                      </Button>
                                      <Button
                                        size="small"
                                        type="primary"
                                        style={{ backgroundColor: "#0d6e65", borderColor: "#0d6e65" }}
                                        icon={<SyncOutlined spin={duckdbSyncBusyId === r.id} />}
                                        loading={duckdbSyncBusyId === r.id}
                                        onClick={() => handleSyncDuckDBNow(r.id)}
                                      >
                                        Sync Now
                                      </Button>
                                      <Popconfirm
                                        title="Delete this DuckDB table snapshot?"
                                        onConfirm={() => handleDeleteDuckDBTable(r.id)}
                                      >
                                        <Button size="small" danger icon={<DeleteOutlined />} />
                                      </Popconfirm>
                                    </Space>
                                  ),
                                },
                              ]}
                            />
                          ) : (
                            <Empty description="No tables loaded into DuckDB yet. Pick an Agent and a Source Table above to load full table data." />
                          )}
                        </Card>

                        {duckdbPreview && (() => {
                          const priorityColOrder = [
                            "ticket_num",
                            "ticket_code",
                            "subject",
                            "status_code",
                            "action_taken_resolution",
                            "description",
                            "description_plain_text",
                            "desc_text",
                          ];
                          const priorityColSet = new Set([
                            "action_taken_resolution",
                            "subject",
                            "description",
                            "description_plain_text",
                            "desc_text",
                            "ticket_num",
                            "ticket_code",
                          ]);
                          const colSearchQ = duckdbColumnSearch.trim().toLowerCase();
                          const matchedCols = colSearchQ
                            ? duckdbPreview.columns.filter(
                              (c) =>
                                c.name.toLowerCase().includes(colSearchQ) ||
                                c.type.toLowerCase().includes(colSearchQ)
                            )
                            : duckdbPreview.columns;
                          const filteredCols = duckdbPriorityFirst
                            ? [...matchedCols].sort((a, b) => {
                              const aPri = priorityColSet.has(a.name.toLowerCase());
                              const bPri = priorityColSet.has(b.name.toLowerCase());
                              if (aPri && !bPri) return -1;
                              if (!aPri && bPri) return 1;
                              if (aPri && bPri) {
                                const ai = priorityColOrder.indexOf(a.name.toLowerCase());
                                const bi = priorityColOrder.indexOf(b.name.toLowerCase());
                                if (ai !== -1 && bi !== -1) return ai - bi;
                              }
                              return 0;
                            })
                            : matchedCols;
                          const currentPage = Math.floor(duckdbPreviewOffset / duckdbPreviewLimit) + 1;
                          const previewRowsWithKey = duckdbPreview.sample_rows.map((r, i) => ({
                            ...r,
                            __previewRowIndex: duckdbPreview.offset + i + 1,
                            __previewRowKey: `${duckdbPreview.offset + i}:${String(r.id ?? r.ticket_num ?? "")}`,
                          }));

                          return (
                            <Card
                              size="small"
                              style={{ borderRadius: 12 }}
                              title={
                                <div className="flex flex-wrap items-center justify-between gap-2">
                                  <span className="font-bold text-slate-800">
                                    3. DuckDB Complete Data Preview — {duckdbPreview.schema_name}.{duckdbPreview.table_name} ({duckdbPreview.total_rows.toLocaleString()} total records, {duckdbPreview.columns.length} columns)
                                  </span>
                                  <Space wrap>
                                    <Tag color="geekblue">
                                      Agent: {agentsList.find((a) => a.id === duckdbPreview.agent_id)?.name || duckdbPreview.agent_id}
                                    </Tag>
                                    <Tag color={duckdbPreview.sync_enabled ? "green" : "default"}>
                                      {duckdbPreview.sync_enabled ? "SYNC ENABLED" : "MANUAL SNAPSHOT"}
                                    </Tag>
                                  </Space>
                                </div>
                              }
                            >
                              {duckdbPreviewLoading ? (
                                <Spin />
                              ) : (
                                <div className="flex flex-col gap-4">
                                  {/* Column Search + Priority First Toggle */}
                                  <div className="flex flex-wrap items-center justify-between gap-3">
                                    <Input
                                      prefix={<SearchOutlined style={{ color: "#94a3b8" }} />}
                                      allowClear
                                      placeholder="Search columns by name or type (e.g. action_taken_resolution, subject, description, ticket_num)..."
                                      value={duckdbColumnSearch}
                                      onChange={(e) => setDuckdbColumnSearch(e.target.value)}
                                      style={{ maxWidth: 480 }}
                                    />
                                    <Space size="middle" wrap>
                                      <label className="flex items-center gap-2 text-xs font-semibold text-teal-800 cursor-pointer select-none">
                                        <Switch
                                          size="small"
                                          checked={duckdbPriorityFirst}
                                          onChange={(checked) => setDuckdbPriorityFirst(checked)}
                                        />
                                        <span>★ Priority Columns First</span>
                                      </label>
                                      <span className="text-xs font-semibold text-slate-600">
                                        Showing {filteredCols.length} of {duckdbPreview.columns.length} columns
                                      </span>
                                    </Space>
                                  </div>

                                  <div>
                                    <Text strong className="text-xs text-slate-600 block mb-2">
                                      Loaded Schema & Data Types (Critical ticket fields highlighted in teal — click a field to filter)
                                    </Text>
                                    <div className="flex flex-wrap gap-1.5 max-h-40 overflow-y-auto p-2 rounded-lg bg-slate-50 border border-slate-200">
                                      {filteredCols.map((c) => {
                                        const isPriority = priorityColSet.has(c.name.toLowerCase());
                                        return (
                                          <Tag
                                            key={c.name}
                                            color={isPriority ? "teal" : "cyan"}
                                            onClick={() =>
                                              setDuckdbColumnSearch((prev) =>
                                                prev.toLowerCase() === c.name.toLowerCase() ? "" : c.name
                                              )
                                            }
                                            style={{
                                              cursor: "pointer",
                                              fontSize: 11,
                                              fontFamily: "ui-monospace, monospace",
                                              fontWeight: isPriority ? 700 : 500,
                                              border: isPriority ? "1px solid #0d9488" : undefined,
                                            }}
                                          >
                                            {isPriority ? "★ " : ""}
                                            {c.name}: <b>{c.type}</b>
                                          </Tag>
                                        );
                                      })}
                                      {filteredCols.length === 0 && (
                                        <span className="text-xs text-slate-400 italic">No columns match &quot;{duckdbColumnSearch}&quot;</span>
                                      )}
                                    </div>
                                  </div>

                                  <div>
                                    <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
                                      <Space size="small" wrap>
                                        <Text strong className="text-xs text-slate-600">
                                          Records ({duckdbPreview.total_rows === 0 ? 0 : duckdbPreview.offset + 1}–{Math.min(duckdbPreview.offset + duckdbPreview.sample_rows.length, duckdbPreview.total_rows)} of {duckdbPreview.total_rows.toLocaleString()} total records)
                                        </Text>
                                        <Tag color="default" style={{ fontSize: 11 }}>
                                          Click any row to highlight &amp; view all {duckdbPreview.columns.length} columns
                                        </Tag>
                                      </Space>
                                      <Pagination
                                        size="small"
                                        current={currentPage}
                                        pageSize={duckdbPreviewLimit}
                                        total={duckdbPreview.total_rows}
                                        showSizeChanger
                                        pageSizeOptions={["10", "25", "50", "100"]}
                                        showTotal={(tot, range) => `${range[0]}-${range[1]} of ${tot}`}
                                        onChange={(page, pageSize) => {
                                          if (!selectedKb) return;
                                          const newLimit = pageSize || duckdbPreviewLimit;
                                          const nextPage = newLimit !== duckdbPreviewLimit ? 1 : page;
                                          const nextOffset = (nextPage - 1) * newLimit;
                                          handlePreviewDuckDBTable(selectedKb.id, duckdbPreview.id, nextOffset, newLimit);
                                        }}
                                      />
                                    </div>

                                    <div className="overflow-x-auto border border-slate-200 rounded-lg max-h-[480px]">
                                      <Table
                                        size="small"
                                        pagination={false}
                                        rowKey={(rec) => String((rec as Record<string, unknown>).__previewRowKey)}
                                        dataSource={previewRowsWithKey}
                                        scroll={{ x: "max-content" }}
                                        onRow={(record) => {
                                          const rk = String((record as Record<string, unknown>).__previewRowKey);
                                          const isRowSelected = selectedDuckdbRowKey === rk;
                                          return {
                                            onClick: () => {
                                              if (isRowSelected) {
                                                setSelectedDuckdbRowKey(null);
                                                setSelectedDuckdbRowRecord(null);
                                              } else {
                                                setSelectedDuckdbRowKey(rk);
                                                setSelectedDuckdbRowRecord(record as Record<string, any>);
                                              }
                                            },
                                            style: {
                                              cursor: "pointer",
                                              backgroundColor: isRowSelected ? "#ccfbf1" : undefined,
                                              boxShadow: isRowSelected
                                                ? "inset 0 2px 0 #0d9488, inset 0 -2px 0 #0d9488"
                                                : undefined,
                                            },
                                          };
                                        }}
                                        columns={filteredCols.map((c) => {
                                          const isPriority = priorityColSet.has(c.name.toLowerCase());
                                          return {
                                            title: (
                                              <div className="text-[11px] font-mono">
                                                <div className="flex items-center gap-1.5">
                                                  <span className={isPriority ? "text-teal-900 font-extrabold" : "text-slate-800 font-semibold"}>
                                                    {isPriority ? "★ " : ""}
                                                    {c.name}
                                                  </span>
                                                  {isPriority && (
                                                    <span className="px-1.5 py-0.2 rounded bg-teal-600 text-white text-[9px] font-bold tracking-wide">
                                                      PRIORITY
                                                    </span>
                                                  )}
                                                </div>
                                                <div className={`text-[9px] font-normal mt-0.5 ${isPriority ? "text-teal-800 font-semibold" : "text-slate-500"}`}>
                                                  {c.type}
                                                </div>
                                              </div>
                                            ),
                                            dataIndex: c.name,
                                            key: c.name,
                                            width: isPriority ? 280 : 180,
                                            onHeaderCell: () => ({
                                              style: isPriority
                                                ? {
                                                  backgroundColor: "#d9f5ef",
                                                  borderBottom: "2px solid #0d9488",
                                                  borderLeft: "1px solid #99f6e4",
                                                  borderRight: "1px solid #99f6e4",
                                                }
                                                : undefined,
                                            }),
                                            onCell: (record: Record<string, any>) => {
                                              const isRowSelected =
                                                selectedDuckdbRowKey !== null &&
                                                String(record.__previewRowKey) === selectedDuckdbRowKey;
                                              if (isRowSelected) {
                                                return {
                                                  style: {
                                                    backgroundColor: isPriority ? "#b5f0e5" : "#ccfbf1",
                                                    borderTop: "2px solid #0d9488",
                                                    borderBottom: "2px solid #0d9488",
                                                    fontWeight: 600,
                                                  },
                                                };
                                              }
                                              return {
                                                style: isPriority
                                                  ? {
                                                    backgroundColor: "#f0fdfa",
                                                    borderLeft: "1px solid #ccfbf1",
                                                    borderRight: "1px solid #ccfbf1",
                                                  }
                                                  : undefined,
                                              };
                                            },
                                            render: (val: any) =>
                                              val === null || val === undefined ? (
                                                <Tag color="default" style={{ fontSize: 10 }}>NULL</Tag>
                                              ) : (
                                                <span
                                                  className={`text-xs font-mono break-all line-clamp-3 ${isPriority ? "text-slate-900 font-medium" : "text-slate-700"}`}
                                                  title={String(val)}
                                                >
                                                  {String(val)}
                                                </span>
                                              ),
                                          };
                                        })}
                                      />
                                    </div>
                                  </div>

                                  {/* Expanded Full-Row View for Selected Record */}
                                  {selectedDuckdbRowRecord && (() => {
                                    const rowSearchQ = duckdbRowDetailSearch.trim().toLowerCase();
                                    const priorityDetailsCols = filteredCols.filter((c) =>
                                      priorityColSet.has(c.name.toLowerCase())
                                    );
                                    const detailCols = duckdbPreview.columns.filter(
                                      (c) =>
                                        !rowSearchQ ||
                                        c.name.toLowerCase().includes(rowSearchQ) ||
                                        c.type.toLowerCase().includes(rowSearchQ) ||
                                        String(selectedDuckdbRowRecord[c.name] ?? "").toLowerCase().includes(rowSearchQ)
                                    );
                                    const rowNum = selectedDuckdbRowRecord.__previewRowIndex;
                                    const refTicket =
                                      selectedDuckdbRowRecord.ticket_num ||
                                      selectedDuckdbRowRecord.ticket_code ||
                                      selectedDuckdbRowRecord.id;

                                    const formatFullValue = (v: any) => {
                                      if (v === null || v === undefined || v === "") return null;
                                      if (typeof v === "object") {
                                        try {
                                          return JSON.stringify(v, null, 2);
                                        } catch {
                                          return String(v);
                                        }
                                      }
                                      return String(v);
                                    };

                                    return (
                                      <Card
                                        size="small"
                                        style={{
                                          borderRadius: 12,
                                          borderColor: "#0d9488",
                                          backgroundColor: "#f8fffd",
                                        }}
                                        title={
                                          <div className="flex flex-wrap items-center justify-between gap-2">
                                            <Space wrap>
                                              <Tag color="teal" style={{ fontWeight: 700, fontSize: 12 }}>
                                                Selected Row #{rowNum}
                                              </Tag>
                                              {refTicket && (
                                                <span className="font-mono font-bold text-slate-800 text-xs">
                                                  {String(refTicket)}
                                                </span>
                                              )}
                                              <span className="text-xs text-slate-500">
                                                — Full Record View ({duckdbPreview.columns.length} columns)
                                              </span>
                                            </Space>
                                            <Space wrap>
                                              <Input
                                                size="small"
                                                prefix={<SearchOutlined style={{ color: "#94a3b8" }} />}
                                                allowClear
                                                placeholder="Filter fields or values in this row..."
                                                value={duckdbRowDetailSearch}
                                                onChange={(e) => setDuckdbRowDetailSearch(e.target.value)}
                                                style={{ width: 250 }}
                                              />
                                              <Button
                                                size="small"
                                                onClick={() => {
                                                  setSelectedDuckdbRowKey(null);
                                                  setSelectedDuckdbRowRecord(null);
                                                  setDuckdbRowDetailSearch("");
                                                }}
                                              >
                                                Close Expanded View
                                              </Button>
                                            </Space>
                                          </div>
                                        }
                                      >
                                        <div className="flex flex-col gap-4">
                                          {!rowSearchQ && priorityDetailsCols.length > 0 && (
                                            <div>
                                              <Text strong className="text-xs text-teal-900 block mb-2">
                                                ★ Priority Columns Summary
                                              </Text>
                                              <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
                                                {priorityDetailsCols.map((c) => {
                                                  const fullVal = formatFullValue(selectedDuckdbRowRecord[c.name]);
                                                  return (
                                                    <div
                                                      key={c.name}
                                                      className="p-2.5 rounded-lg border border-teal-200 bg-white shadow-xs"
                                                    >
                                                      <div className="flex items-center justify-between gap-2 mb-1">
                                                        <span className="text-xs font-mono font-bold text-teal-800">
                                                          ★ {c.name}
                                                        </span>
                                                        <Tag color="teal" style={{ fontSize: 10, margin: 0 }}>
                                                          {c.type}
                                                        </Tag>
                                                      </div>
                                                      {fullVal === null ? (
                                                        <Tag color="default" style={{ fontSize: 10 }}>NULL</Tag>
                                                      ) : (
                                                        <div className="text-xs font-mono text-slate-800 whitespace-pre-wrap break-words max-h-40 overflow-y-auto">
                                                          {fullVal}
                                                        </div>
                                                      )}
                                                    </div>
                                                  );
                                                })}
                                              </div>
                                            </div>
                                          )}

                                          <div>
                                            <Text strong className="text-xs text-slate-700 block mb-2">
                                              All Columns &amp; Values ({detailCols.length} of {duckdbPreview.columns.length} fields)
                                            </Text>
                                            <div className="max-h-[420px] overflow-y-auto border border-slate-200 rounded-lg bg-white divide-y divide-slate-100">
                                              {detailCols.map((c) => {
                                                const isPriority = priorityColSet.has(c.name.toLowerCase());
                                                const fullVal = formatFullValue(selectedDuckdbRowRecord[c.name]);
                                                return (
                                                  <div
                                                    key={c.name}
                                                    className={`grid grid-cols-1 sm:grid-cols-12 gap-2 px-3 py-2 text-xs ${isPriority ? "bg-teal-50/70" : ""
                                                      }`}
                                                  >
                                                    <div className="sm:col-span-4 flex items-start justify-between gap-2">
                                                      <span
                                                        className={`font-mono break-all ${isPriority
                                                          ? "text-teal-900 font-bold"
                                                          : "text-slate-700 font-semibold"
                                                          }`}
                                                      >
                                                        {isPriority ? "★ " : ""}
                                                        {c.name}
                                                      </span>
                                                      <Tag
                                                        color={isPriority ? "teal" : "default"}
                                                        style={{ fontSize: 10, flexShrink: 0 }}
                                                      >
                                                        {c.type}
                                                      </Tag>
                                                    </div>
                                                    <div className="sm:col-span-8">
                                                      {fullVal === null ? (
                                                        <Tag color="default" style={{ fontSize: 10 }}>NULL</Tag>
                                                      ) : (
                                                        <div className="font-mono text-slate-800 whitespace-pre-wrap break-words">
                                                          {fullVal}
                                                        </div>
                                                      )}
                                                    </div>
                                                  </div>
                                                );
                                              })}
                                              {detailCols.length === 0 && (
                                                <div className="p-4 text-center text-xs text-slate-400 italic">
                                                  No fields or values match &quot;{duckdbRowDetailSearch}&quot;
                                                </div>
                                              )}
                                            </div>
                                          </div>
                                        </div>
                                      </Card>
                                    );
                                  })()}
                                </div>
                              )}
                            </Card>
                          );
                        })()}
                      </div>
                    ),
                  },
                ]}
              />
            </>
          ) : (
            <Card
              style={{
                background: "var(--app-surface)",
                borderColor: "var(--app-border)",
                textAlign: "center",
                padding: "60px 20px",
                borderRadius: 12,
              }}
            >
              <DatabaseOutlined style={{ fontSize: 48, color: "#8c8c8c", marginBottom: 16 }} />
              <Title level={4} style={{ color: "var(--app-text)" }}>Select a Database Knowledgebase</Title>
              <Paragraph style={{ color: "#8c8c8c" }}>
                Choose a connected database on the left or register a new one to start querying.
              </Paragraph>
            </Card>
          )}
        </div>
      </div>
        </>
      )}

      {/* Connect Database Modal */}
      <Modal
        title={
          <div className="flex items-center gap-2">
            <DatabaseOutlined style={{ color: "var(--app-primary)" }} />
            <span>Connect Relational Database Knowledgebase</span>
          </div>
        }
        open={modalOpen}
        onCancel={() => setModalOpen(false)}
        footer={null}
        width={680}
      >
        <div className="flex flex-col gap-4 pt-4">
          <div>
            <Text strong>Knowledgebase Name</Text>
            <Input
              value={formName}
              onChange={(e) => setFormName(e.target.value)}
              placeholder="e.g. Production Enterprise Database"
              className="mt-1"
            />
          </div>

          <div>
            <Text strong>Description</Text>
            <TextArea
              rows={2}
              value={formDesc}
              onChange={(e) => setFormDesc(e.target.value)}
              placeholder="Optional description of this relational database source"
              className="mt-1"
            />
          </div>

          <div>
            <Text strong>Bind to AI Agent (Optional)</Text>
            <Select
              allowClear
              placeholder="Select an AI Agent to attach this database (recommended for hybrid RAG)"
              value={formAgentId}
              onChange={(val) => setFormAgentId(val)}
              className="w-full mt-1"
              options={agentsList.map((a) => ({ label: a.name, value: a.id }))}
            />
          </div>

          <div className="grid grid-cols-2 gap-4">
            <div>
              <Text strong>Database Engine</Text>
              <Select
                value={formDbType}
                onChange={handleDbTypeChange}
                className="w-full mt-1"
                options={[
                  { label: "PostgreSQL", value: "postgresql" },
                  { label: "Microsoft SQL Server", value: "sqlserver" },
                  { label: "MariaDB", value: "mariadb" },
                  { label: "MySQL", value: "mysql" },
                ]}
              />
            </div>
            <div>
              <Text strong>SSL Mode</Text>
              <Select
                value={formSsl}
                onChange={(v) => setFormSsl(v)}
                className="w-full mt-1"
                options={[
                  { label: "Disable (Local / Internal)", value: "disable" },
                  { label: "Prefer (Opportunistic TLS)", value: "prefer" },
                  { label: "Require (Strict TLS)", value: "require" },
                ]}
              />
            </div>
          </div>

          <div className="grid grid-cols-3 gap-4">
            <div className="col-span-1">
              <Text strong>Host</Text>
              <Input
                value={formHost}
                onChange={(e) => setFormHost(e.target.value)}
                placeholder="localhost"
                className="mt-1"
              />
            </div>
            <div>
              <Text strong>Port</Text>
              <InputNumber
                value={formPort}
                onChange={(v) => setFormPort(v || (formDbType === "postgresql" ? 5432 : formDbType === "sqlserver" ? 1433 : 3306))}
                className="w-full mt-1"
              />
            </div>
            <div>
              <Text strong>Timeout (sec, 0=No Limit)</Text>
              <InputNumber
                min={0}
                max={600}
                value={formTimeout}
                onChange={(v) => setFormTimeout(v === null || v === undefined ? 30 : v)}
                className="w-full mt-1"
              />
            </div>
          </div>

          <div>
            <Text strong>Database Name</Text>
            <Input
              value={formDbName}
              onChange={(e) => setFormDbName(e.target.value)}
              placeholder="e.g. my_database"
              className="mt-1"
            />
          </div>

          <div className="grid grid-cols-2 gap-4">
            <div>
              <Text strong>Username</Text>
              <Input
                value={formUser}
                onChange={(e) => setFormUser(e.target.value)}
                placeholder="test_ro_user"
                className="mt-1"
              />
            </div>
            <div>
              <Text strong>Password</Text>
              <Input.Password
                value={formPassword}
                onChange={(e) => setFormPassword(e.target.value)}
                placeholder="Database password"
                className="mt-1"
              />
            </div>
          </div>

          {/* Test Connection Result Alert */}
          {testResult && (
            <Alert
              type={testResult.success ? "success" : "error"}
              showIcon
              title={testResult.success ? "Connection Succeeded" : "Connection Failed"}
              description={testResult.message}
            />
          )}

          {/* Action Buttons */}
          <div className="flex items-center justify-between pt-4 border-t border-[var(--app-border)]">
            <Button
              icon={<ThunderboltOutlined />}
              loading={testLoading}
              onClick={handleTestConnection}
            >
              Test Connection
            </Button>
            <Space>
              <Button onClick={() => setModalOpen(false)}>Cancel</Button>
              <Button
                type="primary"
                loading={saveLoading}
                onClick={handleSaveConnection}
                style={{ backgroundColor: "var(--app-primary)", borderColor: "var(--app-primary)" }}
              >
                Save & Connect
              </Button>
            </Space>
          </div>
        </div>
      </Modal>

      {/* Schema Explorer Modal */}
      <Modal
        title={
          !isDiagramHeaderHidden ? (
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pr-4 w-full">
              <div className="flex items-center gap-3 flex-wrap">
                {/* 3D Network Node Logo */}
                <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-teal-500/10 to-teal-500/20 flex items-center justify-center border border-teal-500/30 shadow-sm">
                  <svg width="24" height="24" viewBox="0 0 24 24" fill="none">
                    <circle cx="5" cy="12" r="3" fill="#0d9488" stroke="#ffffff" strokeWidth="1.5" />
                    <circle cx="12" cy="5" r="3" fill="#0284c7" stroke="#ffffff" strokeWidth="1.5" />
                    <circle cx="19" cy="12" r="3" fill="#0d9488" stroke="#ffffff" strokeWidth="1.5" />
                    <circle cx="12" cy="19" r="3" fill="#10b981" stroke="#ffffff" strokeWidth="1.5" />
                    <circle cx="12" cy="12" r="2.5" fill="#1e293b" />
                    <line x1="7.5" y1="10.5" x2="10" y2="7" stroke="#0f766e" strokeWidth="1.5" />
                    <line x1="14" y1="7" x2="16.5" y2="10.5" stroke="#0f766e" strokeWidth="1.5" />
                    <line x1="16.5" y1="13.5" x2="14" y2="17" stroke="#0f766e" strokeWidth="1.5" />
                    <line x1="10" y1="17" x2="7.5" y2="13.5" stroke="#0f766e" strokeWidth="1.5" />
                    <line x1="5" y1="12" x2="9.5" y2="12" stroke="#0d9488" strokeWidth="1.5" />
                    <line x1="14.5" y1="12" x2="19" y2="12" stroke="#0d9488" strokeWidth="1.5" />
                  </svg>
                </div>

                {/* Title & Badges */}
                <div className="flex items-center gap-2.5 flex-wrap">
                  <span className="font-extrabold text-lg text-slate-800 dark:text-slate-100 tracking-tight">
                    Canonical Schema Intelligence
                  </span>

                  {/* Engine & Status Badge */}
                  <div className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-semibold bg-sky-50 dark:bg-sky-950/40 text-sky-700 dark:text-sky-300 border border-sky-200 dark:border-sky-800">
                    <DatabaseOutlined style={{ fontSize: 12, color: "#0284c7" }} />
                    <span>{selectedKb?.database_type || "PostgreSQL"}</span>
                    <span className="text-sky-300">|</span>
                    <span className="text-emerald-600 dark:text-emerald-400 font-bold">Introspected</span>
                  </div>

                  {/* Fingerprint Badge with Reveal / Copy */}
                  {schemaData?.fingerprint && (
                    <div
                      onClick={() => {
                        navigator.clipboard.writeText(schemaData.fingerprint);
                        toast.success("Fingerprint copied to clipboard!");
                      }}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-mono bg-slate-100 dark:bg-slate-800 text-slate-600 dark:text-slate-300 border border-slate-200 dark:border-slate-700 cursor-pointer hover:bg-slate-200 transition-colors"
                      title="Click to copy full fingerprint"
                    >
                      <span>🔒</span>
                      <span>{schemaData.fingerprint.substring(0, 11)}...</span>
                      <span className="text-blue-500 font-sans font-semibold text-[11px] underline">Reveal</span>
                    </div>
                  )}
                </div>
              </div>

              {/* Right Side Header Controls */}
              <div className="flex items-center gap-2.5 flex-wrap">
                <Segmented
                  value={schemaViewMode}
                  onChange={(val) => setSchemaViewMode(val as "list" | "diagram" | "metrics" | "joins" | "unmatched")}
                  options={[
                    {
                      label: "ER Diagram",
                      value: "diagram",
                      icon: <ApartmentOutlined />,
                    },
                    {
                      label: "Data Dictionary",
                      value: "list",
                      icon: <TableOutlined />,
                    },
                  ]}
                  className="bg-slate-100 dark:bg-slate-800 font-semibold text-xs"
                />

                {schemaData && (
                  <Dropdown
                    menu={{
                      items: [
                        {
                          key: "json",
                          label: "Download Schema as JSON (.json)",
                          icon: <FileTextOutlined />,
                          onClick: () => handleDownloadSchema("json"),
                        },
                        {
                          key: "sql",
                          label: "Download Schema as SQL DDL (.sql)",
                          icon: <CodeOutlined />,
                          onClick: () => handleDownloadSchema("sql"),
                        },
                      ],
                    }}
                  >
                    <Button
                      type="primary"
                      icon={<DownloadOutlined />}
                      style={{
                        backgroundColor: "#0d6e65",
                        borderColor: "#0d6e65",
                        borderRadius: 10,
                        fontWeight: 700,
                        fontSize: 13,
                        padding: "6px 16px",
                        display: "flex",
                        alignItems: "center",
                        gap: 4,
                        boxShadow: "0 2px 8px rgba(13, 110, 101, 0.35)",
                      }}
                    >
                      Export <DownOutlined style={{ fontSize: 10 }} />
                    </Button>
                  </Dropdown>
                )}

                <Button
                  icon={schemaFullscreen ? <FullscreenExitOutlined /> : <FullscreenOutlined />}
                  onClick={() => setSchemaFullscreen(!schemaFullscreen)}
                  title={schemaFullscreen ? "Exit Fullscreen" : "Fullscreen"}
                  style={{ borderRadius: 10, border: "1px solid #cbd5e1" }}
                />
              </div>
            </div>
          ) : null}
        closable={!isDiagramHeaderHidden}
        open={schemaModalOpen}
        onCancel={() => {
          setSchemaModalOpen(false);
          setSchemaFullscreen(false);
          setSchemaEditMode(false);
        }}
        footer={null}
        width={schemaFullscreen || schemaEditMode ? "100vw" : "min(1440px, 97vw)"}
        style={schemaFullscreen || schemaEditMode ? { top: 0, margin: 0, paddingBottom: 0, maxWidth: "100vw" } : { top: 12 }}
        styles={{
          container: isDiagramHeaderHidden
            ? { borderRadius: 0, height: "100vh", display: "flex", flexDirection: "column", backgroundColor: "#faf9f6", padding: 0 }
            : schemaFullscreen
              ? { borderRadius: 0, height: "100vh", display: "flex", flexDirection: "column", backgroundColor: "#faf9f6" }
              : { borderRadius: 20, backgroundColor: "#faf9f6" },
          body: isDiagramHeaderHidden
            ? { flex: 1, overflowY: "hidden", padding: 0, backgroundColor: "#faf9f6", height: "100vh" }
            : schemaFullscreen
              ? { flex: 1, overflowY: schemaViewMode === "diagram" ? "hidden" : "auto", padding: schemaViewMode === "diagram" ? "12px 16px" : "16px 20px", backgroundColor: "#faf9f6" }
              : { padding: "16px 20px", backgroundColor: "#faf9f6" },
        }}
      >
        {schemaLoading ? (
          <div className="py-20 text-center">
            <Spin size="large" />
            <Paragraph style={{ marginTop: 16, color: "#8c8c8c" }}>
              Introspecting and loading canonical schema snapshot...
            </Paragraph>
          </div>
        ) : schemaData ? (
          <div>
            {/* The 4 Exact Executive Visual Stat Cards */}
            {((!schemaFullscreen && !schemaEditMode) || schemaViewMode !== "diagram") && (
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3.5 mb-4">
                {/* 1. ACTIVE TABLES CARD */}
                <div
                  style={{
                    background: "linear-gradient(135deg, #094a44 0%, #0d6e65 40%, #159384 100%)",
                    borderRadius: 16,
                    padding: "16px 18px",
                    color: "#ffffff",
                    position: "relative",
                    overflow: "hidden",
                    boxShadow: "0 10px 20px -5px rgba(13, 110, 101, 0.3)",
                  }}
                >
                  <div className="flex items-start justify-between">
                    <div>
                      <span style={{ fontSize: 11, fontWeight: 800, letterSpacing: "0.8px", color: "rgba(255,255,255,0.85)", textTransform: "uppercase" }}>
                        ACTIVE TABLES
                      </span>
                      <div style={{ fontSize: 32, fontWeight: 900, lineHeight: 1.15, marginTop: 4, letterSpacing: "-0.5px" }}>
                        {schemaData.summary?.table_count ?? allSchemaTables.length}
                      </div>
                      <span style={{ fontSize: 12, fontWeight: 600, color: "rgba(255,255,255,0.9)", marginTop: 2, display: "block" }}>
                        Core Entities
                      </span>
                    </div>

                    {/* 3D Round Glass Table Badge */}
                    <div className="relative w-16 h-16 flex items-center justify-center flex-shrink-0">
                      <div
                        style={{
                          width: 54,
                          height: 54,
                          borderRadius: "50%",
                          backgroundColor: "rgba(255, 255, 255, 0.2)",
                          border: "2px solid rgba(255, 255, 255, 0.45)",
                          display: "flex",
                          alignItems: "center",
                          justifyContent: "center",
                          boxShadow: "0 6px 16px rgba(0,0,0,0.15)",
                          backdropFilter: "blur(4px)",
                        }}
                      >
                        <svg width="28" height="22" viewBox="0 0 28 22" fill="none">
                          <rect x="1" y="1" width="26" height="20" rx="3" fill="#ffffff" stroke="#10b981" strokeWidth="1.5" />
                          <line x1="1" y1="7" x2="27" y2="7" stroke="#10b981" strokeWidth="1.5" />
                          <line x1="1" y1="14" x2="27" y2="14" stroke="#10b981" strokeWidth="1.5" />
                          <line x1="10" y1="1" x2="10" y2="21" stroke="#10b981" strokeWidth="1.5" />
                          <line x1="19" y1="1" x2="19" y2="21" stroke="#10b981" strokeWidth="1.5" />
                        </svg>
                      </div>
                      {/* Bottom Sparkline */}
                      <svg className="absolute -bottom-1 -right-1 w-14 h-5" viewBox="0 0 50 18" fill="none">
                        <path d="M0 14 Q 15 16, 28 8 T 48 3" stroke="#a7f3d0" strokeWidth="2" fill="none" strokeLinecap="round" />
                        <circle cx="47" cy="3" r="2.5" fill="#ffffff" />
                      </svg>
                    </div>
                  </div>
                </div>

                {/* 2. UNIQUE ATTRIBUTES CARD */}
                <div
                  style={{
                    background: "linear-gradient(135deg, #0e1e2d 0%, #173347 50%, #204b66 100%)",
                    borderRadius: 16,
                    padding: "16px 18px",
                    color: "#ffffff",
                    position: "relative",
                    overflow: "hidden",
                    boxShadow: "0 10px 20px -5px rgba(23, 51, 71, 0.3)",
                  }}
                >
                  <div className="flex items-start justify-between">
                    <div>
                      <span style={{ fontSize: 11, fontWeight: 800, letterSpacing: "0.8px", color: "#94a3b8", textTransform: "uppercase" }}>
                        UNIQUE ATTRIBUTES
                      </span>
                      <div style={{ fontSize: 32, fontWeight: 900, lineHeight: 1.15, marginTop: 4, letterSpacing: "-0.5px" }}>
                        {(schemaData.summary?.column_count ?? 0).toLocaleString()}
                      </div>
                      <span style={{ fontSize: 12, fontWeight: 600, color: "#94a3b8", marginTop: 2, display: "block" }}>
                        Total Columns
                      </span>
                    </div>

                    {/* 3D Stacked Isometric Cubes */}
                    <div className="w-16 h-16 flex items-center justify-center flex-shrink-0">
                      <svg width="54" height="54" viewBox="0 0 54 54" fill="none">
                        {/* Top Cube (Yellow/Orange) */}
                        <polygon points="27,4 37,10 27,16 17,10" fill="#fcd34d" />
                        <polygon points="17,10 27,16 27,27 17,21" fill="#f59e0b" />
                        <polygon points="27,16 37,10 37,21 27,27" fill="#d97706" />

                        {/* Left Cube (Teal/Emerald) */}
                        <polygon points="16,22 26,28 16,34 6,28" fill="#6ee7b7" />
                        <polygon points="6,28 16,34 16,45 6,39" fill="#10b981" />
                        <polygon points="16,34 26,28 26,39 16,45" fill="#047857" />

                        {/* Right Cube (Blue/Indigo) */}
                        <polygon points="38,22 48,28 38,34 28,28" fill="#93c5fd" />
                        <polygon points="28,28 38,34 38,45 28,39" fill="#3b82f6" />
                        <polygon points="38,34 48,28 48,39 38,45" fill="#1d4ed8" />
                      </svg>
                    </div>
                  </div>
                </div>

                {/* 3. LOGICAL CONSTRAINTS CARD */}
                <div
                  style={{
                    background: "linear-gradient(135deg, #fef2d6 0%, #fedfa0 50%, #fed382 100%)",
                    borderRadius: 16,
                    padding: "16px 18px",
                    color: "#683506",
                    border: "1px solid #f6c05d",
                    position: "relative",
                    overflow: "hidden",
                    boxShadow: "0 10px 20px -5px rgba(245, 158, 11, 0.2)",
                  }}
                >
                  <div className="flex items-start justify-between">
                    <div>
                      <span style={{ fontSize: 11, fontWeight: 800, letterSpacing: "0.8px", color: "#78350f", textTransform: "uppercase" }}>
                        LOGICAL CONSTRAINTS
                      </span>
                      <div style={{ fontSize: 32, fontWeight: 900, lineHeight: 1.15, marginTop: 4, letterSpacing: "-0.5px", color: "#78350f" }}>
                        {schemaData.summary?.foreign_key_count ?? 0}
                      </div>
                      <span style={{ fontSize: 12, fontWeight: 600, color: "#92400e", marginTop: 2, display: "block" }}>
                        FK, PK, Graph Join Counts
                      </span>
                    </div>

                    {/* 3D Golden Key & Lock Illustration */}
                    <div className="relative w-16 h-16 flex items-center justify-center flex-shrink-0">
                      <svg width="52" height="48" viewBox="0 0 52 48" fill="none">
                        {/* Golden Key */}
                        <circle cx="16" cy="18" r="9" fill="#f59e0b" stroke="#b45309" strokeWidth="2" />
                        <circle cx="16" cy="18" r="4" fill="#fef3c7" />
                        <rect x="23" y="15" width="22" height="5" rx="1.5" fill="#f59e0b" stroke="#b45309" strokeWidth="1.5" />
                        <rect x="36" y="20" width="4" height="6" rx="1" fill="#f59e0b" stroke="#b45309" strokeWidth="1.5" />
                        <rect x="41" y="20" width="3" height="4" rx="1" fill="#f59e0b" stroke="#b45309" strokeWidth="1.5" />

                        {/* Small Green Padlock */}
                        <rect x="26" y="26" width="18" height="15" rx="3" fill="#10b981" stroke="#047857" strokeWidth="1.5" />
                        <path d="M30 26 V21 C30 18 34 18 34 21 V26" stroke="#047857" strokeWidth="2" fill="none" />
                        <circle cx="35" cy="33" r="1.8" fill="#ffffff" />
                      </svg>

                      {/* Bottom Gold Sparkline */}
                      <svg className="absolute -bottom-1 -right-1 w-14 h-5" viewBox="0 0 50 18" fill="none">
                        <path d="M0 13 Q 15 15, 28 8 T 48 3" stroke="#b45309" strokeWidth="2" fill="none" strokeLinecap="round" />
                        <circle cx="47" cy="3" r="2.5" fill="#b45309" />
                      </svg>
                    </div>
                  </div>
                </div>

                {/* 4. GRAPH RELATIONS CARD */}
                <div
                  style={{
                    background: "linear-gradient(135deg, #24164b 0%, #3e267d 50%, #5733a8 100%)",
                    borderRadius: 16,
                    padding: "16px 18px",
                    color: "#ffffff",
                    position: "relative",
                    overflow: "hidden",
                    boxShadow: "0 10px 20px -5px rgba(62, 38, 125, 0.3)",
                  }}
                >
                  <div className="flex items-start justify-between">
                    <div>
                      <span style={{ fontSize: 11, fontWeight: 800, letterSpacing: "0.8px", color: "#c7d2fe", textTransform: "uppercase" }}>
                        GRAPH RELATIONS
                      </span>
                      <div style={{ fontSize: 32, fontWeight: 900, lineHeight: 1.15, marginTop: 4, letterSpacing: "-0.5px" }}>
                        {schemaData.summary?.relationship_count ?? 0}
                      </div>
                      <span style={{ fontSize: 12, fontWeight: 600, color: "#c7d2fe", marginTop: 2, display: "block" }}>
                        Active Joins & Network Density
                      </span>
                    </div>

                    {/* 3D Glowing Isometric Network Cluster */}
                    <div className="w-16 h-16 flex items-center justify-center flex-shrink-0">
                      <svg width="52" height="52" viewBox="0 0 52 52" fill="none">
                        {/* Connection Lines */}
                        <line x1="26" y1="26" x2="10" y2="12" stroke="#818cf8" strokeWidth="1.5" strokeDasharray="2 2" />
                        <line x1="26" y1="26" x2="42" y2="12" stroke="#a78bfa" strokeWidth="1.5" />
                        <line x1="26" y1="26" x2="10" y2="40" stroke="#818cf8" strokeWidth="1.5" />
                        <line x1="26" y1="26" x2="42" y2="40" stroke="#a78bfa" strokeWidth="1.5" strokeDasharray="2 2" />

                        {/* Outer Nodes */}
                        <circle cx="10" cy="12" r="4.5" fill="#38bdf8" stroke="#ffffff" strokeWidth="1.5" />
                        <circle cx="42" cy="12" r="4.5" fill="#f43f5e" stroke="#ffffff" strokeWidth="1.5" />
                        <circle cx="10" cy="40" r="4.5" fill="#34d399" stroke="#ffffff" strokeWidth="1.5" />
                        <circle cx="42" cy="40" r="4.5" fill="#fbbf24" stroke="#ffffff" strokeWidth="1.5" />

                        {/* Center 3D Isometric Cube */}
                        <polygon points="26,17 33,21 26,25 19,21" fill="#38bdf8" />
                        <polygon points="19,21 26,25 26,33 19,29" fill="#0284c7" />
                        <polygon points="26,25 33,21 33,29 26,33" fill="#0369a1" />
                      </svg>
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* In Table List view, render a dedicated search filter + Column Mapping actions */}
            {schemaViewMode === "list" && (
              <div className="flex flex-col gap-3 mb-4 p-3 rounded-xl bg-white border border-[#e5e7eb] shadow-sm">
                <div className="flex items-center justify-between gap-3 flex-wrap">
                  <div className="flex items-center gap-2.5 flex-wrap">
                    <Input
                      prefix={<SearchOutlined style={{ color: "#8c8c8c" }} />}
                      placeholder="Filter dictionary by table or column name..."
                      value={schemaSearchQuery}
                      onChange={(e) => setSchemaSearchQuery(e.target.value)}
                      allowClear
                      style={{ width: 310, borderRadius: 8 }}
                    />
                    <Button
                      size="small"
                      icon={<ThunderboltOutlined />}
                      loading={draftingTable === "__ALL__"}
                      onClick={() => handleDraftWithAI()}
                      style={{
                        borderRadius: 8,
                        fontWeight: 600,
                        fontSize: 12,
                        borderColor: "#0d9488",
                        color: "#0d9488",
                      }}
                    >
                      Draft All with AI
                    </Button>
                    <Popconfirm
                      title="Remove all AI-drafted alternative names?"
                      description="This will remove all AI-generated synonyms across your tables."
                      onConfirm={() => handleRemoveAiDrafts()}
                      okText="Remove"
                      cancelText="Cancel"
                      okButtonProps={{ danger: true }}
                    >
                      <Button
                        size="small"
                        danger
                        icon={<DeleteOutlined />}
                        loading={removingAiDrafts === "__ALL__"}
                        style={{
                          borderRadius: 8,
                          fontWeight: 600,
                          fontSize: 12,
                        }}
                      >
                        Remove AI Drafts
                      </Button>
                    </Popconfirm>
                    {columnMappingSummary.total_columns > 0 && (
                      <Tag color="green" style={{ borderRadius: 8, fontWeight: 600, fontSize: 11, margin: 0 }}>
                        {columnMappingSummary.verified_count} / {columnMappingSummary.total_columns} verified
                      </Tag>
                    )}
                  </div>
                  <div className="flex items-center gap-3">
                    {/* Circle Shaped Notes Button for Configured Alternative Names */}
                    {(() => {
                      const aliasList = getAliasSummaryList();
                      const totalAliasesCount = aliasList.reduce((acc, curr) => {
                        return acc + curr.tableAliases.length + curr.columnAliases.reduce((cAcc, c) => cAcc + c.aliases.length, 0);
                      }, 0);

                      return (
                        <Tooltip
                          title={
                            <div className="text-xs p-1">
                              <div className="font-bold text-teal-300 mb-0.5">Alternative Names Notes & Preview</div>
                              <div>
                                {totalAliasesCount > 0
                                  ? `${totalAliasesCount} alternative name(s) configured across ${aliasList.length} table(s). Click to preview or download.`
                                  : "No alternative names added yet. Click to view notes."}
                              </div>
                            </div>
                          }
                          placement="top"
                        >
                          <button
                            type="button"
                            onClick={() => setAliasNotesModalOpen(true)}
                            className="relative flex items-center justify-center w-8 h-8 rounded-full transition-all duration-200 cursor-pointer shadow-sm border focus:outline-none hover:scale-105 active:scale-95"
                            style={{
                              backgroundColor: totalAliasesCount > 0 ? "#f0fdfa" : "#f8fafc",
                              borderColor: totalAliasesCount > 0 ? "#0d9488" : "#cbd5e1",
                              boxShadow: totalAliasesCount > 0 ? "0 2px 8px rgba(13, 148, 136, 0.25)" : "0 1px 3px rgba(0,0,0,0.08)",
                            }}
                            aria-label="Alternative Names Notes"
                          >
                            <BookOutlined
                              style={{
                                fontSize: 15,
                                color: totalAliasesCount > 0 ? "#0d9488" : "#64748b",
                              }}
                            />
                            {totalAliasesCount > 0 && (
                              <span
                                className="absolute -top-1 -right-1 flex items-center justify-center min-w-[17px] h-[17px] px-1 text-[9px] font-bold text-white rounded-full border-2 border-white"
                                style={{ backgroundColor: "#0f766e" }}
                              >
                                {totalAliasesCount}
                              </span>
                            )}
                          </button>
                        </Tooltip>
                      );
                    })()}

                    <span className="text-xs text-gray-500 font-semibold">
                      Showing <strong className="text-teal-600">{filteredSchemaTables.length}</strong> of {allSchemaTables.length} tables
                    </span>
                  </div>
                </div>
              </div>
            )}

            {/* View Switching: ER Diagram | Metrics | Approved Joins | Review Queue | Data Dictionary */}
            {schemaViewMode === "diagram" ? (
              <SchemaERDiagramViewer
                onSaveCustomMapping={handleSaveCustomMappings}
                tables={
                  schemaData?.schemas?.public?.tables ||
                  (schemaData?.schemas ? Object.values(schemaData.schemas)[0]?.tables : {}) ||
                  {}
                }
                filterQuery={schemaSearchQuery}
                isFullscreen={schemaFullscreen}
                onToggleFullscreen={() => setSchemaFullscreen((prev) => !prev)}
                isEditMode={schemaEditMode}
                onEditModeChange={(isEdit) => {
                  setSchemaEditMode(isEdit);
                  if (isEdit && !schemaFullscreen) {
                    setSchemaFullscreen(true);
                  }
                }}
                onClose={() => {
                  setSchemaModalOpen(false);
                  setSchemaFullscreen(false);
                  setSchemaEditMode(false);
                }}
                kbId={selectedKb?.id || "default_kb"}
              />
            ) : schemaViewMode === "metrics" ? (
              <SemanticMetricsPanel
                metrics={semanticMetrics}
                tableNames={allSchemaTables.map((t: any) => t.table_name)}
                loading={semanticMetricsLoading}
                suggestLoading={suggestMetricsLoading}
                onSaveMetric={handleSaveMetric}
                onDeleteMetric={handleDeleteMetric}
                onSuggestMetrics={handleSuggestMetrics}
              />
            ) : schemaViewMode === "joins" ? (
              <ApprovedJoinsPanel
                joins={approvedJoins}
                tableColumnsMap={Object.fromEntries(
                  allSchemaTables.map((t: any) => {
                    const cols = Array.isArray(t.columns) ? t.columns : Object.values(t.columns || {});
                    return [t.table_name, cols.map((c: any) => c.name)];
                  })
                )}
                loading={joinsLoading}
                onSaveJoin={handleSaveJoin}
                onDeleteJoin={handleDeleteJoin}
              />
            ) : schemaViewMode === "unmatched" ? (
              <UnmatchedTermsPanel
                terms={unmatchedTerms}
                tableColumnsMap={Object.fromEntries(
                  allSchemaTables.map((t: any) => {
                    const cols = Array.isArray(t.columns) ? t.columns : Object.values(t.columns || {});
                    return [t.table_name, cols.map((c: any) => c.name)];
                  })
                )}
                loading={unmatchedLoading}
                onResolveTerm={handleResolveUnmatchedTerm}
              />
            ) : filteredSchemaTables.length === 0 ? (
              <div className="py-12 text-center">
                <Empty description="No tables match your search query." />
              </div>
            ) : (
              <div className="max-h-[60vh] overflow-y-auto pr-1 custom-scrollbar">
                <Table
                  rowKey="table_name"
                  dataSource={filteredSchemaTables}
                  scroll={{ x: 720 }}
                  pagination={{ pageSize: 15, showSizeChanger: true, pageSizeOptions: ["10", "15", "30", "50"] }}
                  className="border border-[#e2e8f0] rounded-xl overflow-hidden shadow-sm bg-white dark:bg-slate-900"
                  expandable={{
                    expandedRowRender: (tbl: any) => {
                      const cols = Array.isArray(tbl.columns) ? tbl.columns : Object.values(tbl.columns || {});
                      const tblName = tbl.table_name;
                      const mappedList = columnMappings[tblName] || [];
                      const mappedByCol: Record<string, any> = {};
                      mappedList.forEach((m: any) => {
                        mappedByCol[m.column_name] = m;
                      });
                      const verifiedCount = cols.filter((c: any) => mappedByCol[c.name]?.status === "verified").length;
                      const maskedCount = cols.filter((c: any) => Boolean(mappedByCol[c.name]?.is_masked)).length;
                      const tblPhraseResult = phraseTestResult[tblName];

                      return (
                        <div className="p-4 bg-slate-50 dark:bg-slate-900/60 rounded-xl border border-slate-200 dark:border-slate-800 my-1" onClick={(e) => e.stopPropagation()}>
                          {/* Screen 1 Header: Column mapping · Table · N columns · V verified · Draft with AI · Verify All · Save */}
                          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-3 mb-3 border-b border-slate-200 dark:border-slate-800">
                            <div>
                              <div className="font-bold text-sm text-slate-800 dark:text-slate-100">
                                Column mapping
                              </div>
                              <div className="text-xs text-slate-500 mt-0.5">
                                Table: <span className="font-mono font-semibold text-slate-700">{tblName}</span> · {cols.length} columns ·{" "}
                                <span className={verifiedCount === cols.length ? "text-emerald-600 font-semibold" : "text-slate-600 font-semibold"}>
                                  {verifiedCount} verified
                                </span>
                                {maskedCount > 0 && (
                                  <>
                                    {" "}·{" "}
                                    <span className="text-amber-600 font-semibold">
                                      {maskedCount} masked
                                    </span>
                                  </>
                                )}
                              </div>
                            </div>
                            <div className="flex items-center gap-2 flex-wrap">
                              <Button
                                size="small"
                                icon={<ThunderboltOutlined />}
                                loading={draftingTable === tblName}
                                onClick={() => handleDraftWithAI(tblName)}
                                style={{ borderRadius: 8, fontSize: 12, fontWeight: 600 }}
                              >
                                Draft with AI
                              </Button>
                              <Popconfirm
                                title={`Remove AI drafts for ${tblName}?`}
                                onConfirm={() => handleRemoveAiDrafts(tblName)}
                                okText="Remove"
                                cancelText="Cancel"
                                okButtonProps={{ danger: true }}
                              >
                                <Button
                                  size="small"
                                  danger
                                  icon={<DeleteOutlined />}
                                  loading={removingAiDrafts === tblName}
                                  style={{ borderRadius: 8, fontSize: 12, fontWeight: 600 }}
                                >
                                  Remove AI Drafts
                                </Button>
                              </Popconfirm>
                              <Button
                                size="small"
                                icon={<CheckCircleOutlined />}
                                onClick={() => handleVerifyTableColumns(tblName)}
                                style={{ borderRadius: 8, fontSize: 12, color: "#059669", borderColor: "#a7f3d0" }}
                              >
                                Verify All
                              </Button>
                              <Button
                                size="small"
                                type="primary"
                                icon={<SaveOutlined />}
                                loading={savingTable === tblName}
                                onClick={() => handleSaveTableColumnMappings(tblName, cols)}
                                style={{ backgroundColor: "#0d9488", borderColor: "#0d9488", borderRadius: 8, fontSize: 12, fontWeight: 600 }}
                              >
                                Save
                              </Button>
                            </div>
                          </div>

                          <Table
                            size="small"
                            dataSource={cols.map((c: any) => ({ ...c, key: c.name }))}
                            columns={[
                              {
                                title: "Column",
                                dataIndex: "name",
                                key: "name",
                                width: "20%",
                                render: (name: string, record: TableColumn) => {
                                  const m = mappedByCol[name] || {};
                                  const nullPct = m.null_rate !== null && m.null_rate !== undefined ? Math.round(m.null_rate * 100) : null;
                                  return (
                                    <div className="space-y-1">
                                      <div className="flex items-center gap-1.5 flex-wrap">
                                        <span className="font-mono text-xs font-semibold bg-slate-100 px-1.5 py-0.5 rounded border border-slate-200 text-slate-800">
                                          {name}
                                        </span>
                                        {record.is_primary_key && (
                                          <Tag color="gold" style={{ fontSize: 10, padding: "0 4px", margin: 0 }}>
                                            PK
                                          </Tag>
                                        )}
                                        {record.is_foreign_key && (
                                          <Tag color="blue" style={{ fontSize: 10, padding: "0 4px", margin: 0 }}>
                                            FK
                                          </Tag>
                                        )}
                                      </div>
                                      <div className="flex items-center gap-1.5 flex-wrap text-[10px] text-slate-500">
                                        <Tag color="purple" style={{ fontSize: 10, margin: 0, padding: "0 4px" }}>
                                          {m.data_type || record.data_type}
                                        </Tag>
                                        {!record.is_nullable && <span>NOT NULL</span>}
                                        {nullPct !== null && <span>Null: {nullPct}%</span>}
                                        {m.distinct_count !== null && m.distinct_count !== undefined && (
                                          <span>Distinct: {m.distinct_count}</span>
                                        )}
                                      </div>
                                    </div>
                                  );
                                },
                              },
                              {
                                title: "Business name & Description",
                                key: "business_name",
                                width: "30%",
                                render: (_: any, record: TableColumn) => {
                                  const colName = record.name;
                                  const m = mappedByCol[colName] || {};
                                  const colKey = `${tblName}.${colName}`;
                                  const isSavingCol = savingColumnKey === colKey;
                                  return (
                                    <div className="space-y-1">
                                      <div className="flex items-center gap-1.5">
                                        <Input
                                          size="small"
                                          placeholder="Describe this column"
                                          value={m.business_name ?? ""}
                                          onChange={(e) =>
                                            updateLocalColumnField(tblName, colName, {
                                              business_name: e.target.value,
                                              status: m.status === "verified" ? "verified" : "needs_review",
                                            })
                                          }
                                          onPressEnter={() =>
                                            handleSaveSingleColumnBusinessName(
                                              tblName,
                                              colName,
                                              m.business_name ?? "",
                                              record.comment
                                            )
                                          }
                                          className="!bg-slate-50 !border-slate-300 !text-slate-900 placeholder:!text-slate-500 hover:!border-slate-400 focus:!bg-white focus:!border-teal-500 transition-colors"
                                          style={{
                                            fontSize: 12,
                                            borderRadius: 6,
                                            padding: "4px 10px",
                                          }}
                                        />
                                        <Button
                                          size="small"
                                          type="primary"
                                          loading={isSavingCol}
                                          onClick={() =>
                                            handleSaveSingleColumnBusinessName(
                                              tblName,
                                              colName,
                                              m.business_name ?? "",
                                              record.comment
                                            )
                                          }
                                          style={{
                                            borderRadius: 6,
                                            backgroundColor: "#0d9488",
                                            borderColor: "#0d9488",
                                            fontSize: 11,
                                            height: 26,
                                            paddingInline: 10,
                                            flexShrink: 0,
                                          }}
                                        >
                                          Save
                                        </Button>
                                      </div>
                                      {/* <Input
                                        size="small"
                                        placeholder={`Table context description (e.g. for ${tblName})...`}
                                        value={m.description ?? record.comment ?? ""}
                                        onChange={(e) =>
                                          updateLocalColumnField(tblName, colName, {
                                            description: e.target.value,
                                          })
                                        }
                                        style={{ fontSize: 11, borderRadius: 6, color: "#475569" }}
                                      /> */
                                      }
                                    </div>
                                  );
                                },
                              },
                              {
                                title: "Synonyms & Samples",
                                key: "column_aliases",
                                width: "36%",
                                render: (_: any, record: TableColumn) => {
                                  const colName = record.name;
                                  const tagKey = `${tblName}.${colName}`;
                                  const m = mappedByCol[colName] || {};
                                  const namesList: string[] =
                                    (m.synonyms && m.synonyms.length > 0 ? m.synonyms : (columnCustomNames[tblName] && columnCustomNames[tblName][colName])) || [];
                                  const samplesList: any[] = m.sample_values || (record as any).sample_values || [];
                                  const inputValue = newColumnTagInput[tagKey] || "";

                                  return (
                                    <div className="flex flex-col gap-1.5 py-0.5">
                                      {/* Tags display */}
                                      <div className="flex flex-wrap gap-1.5 items-center">
                                        {namesList.map((tag, tagIdx) => (
                                          <Tag
                                            key={tagIdx}
                                            closable
                                            onClose={(e) => {
                                              e.preventDefault();
                                              handleRemoveColumnSingleName(tblName, colName, tag);
                                            }}
                                            color="cyan"
                                            style={{
                                              borderRadius: 6,
                                              fontSize: 11,
                                              fontWeight: 600,
                                              padding: "1px 6px",
                                              margin: 0,
                                              border: "1px solid #a5f3fc",
                                              display: "inline-flex",
                                              alignItems: "center",
                                              gap: 4,
                                            }}
                                          >
                                            {tag}
                                          </Tag>
                                        ))}

                                        {namesList.length === 0 && samplesList.length > 0 && (
                                          <span className="text-[11px] text-slate-500">
                                            Samples: {samplesList.slice(0, 6).map((s) => String(s)).join(", ")}
                                          </span>
                                        )}
                                        {/* {namesList.length === 0 && samplesList.length === 0 && (
                                          <span className="text-[11px] text-gray-400 italic">
                                            No synonyms added
                                          </span>
                                        )} */}
                                      </div>

                                      {namesList.length > 0 && samplesList.length > 0 && (
                                        <div className="text-[10px] text-slate-400 truncate" title={samplesList.join(", ")}>
                                          Samples: {samplesList.slice(0, 5).map((s) => String(s)).join(", ")}
                                        </div>
                                      )}

                                      {/* Add Tag Input */}
                                      <div className="flex items-center gap-1.5 mt-0.5">
                                        <Input
                                          size="small"
                                          placeholder="Add synonym & press Enter..."
                                          value={inputValue}
                                          onChange={(e) =>
                                            setNewColumnTagInput((prev) => ({
                                              ...prev,
                                              [tagKey]: e.target.value,
                                            }))
                                          }
                                          onKeyDown={(e) => {
                                            if (e.key === "Enter") {
                                              e.preventDefault();
                                              handleAddColumnName(tblName, colName);
                                            }
                                          }}
                                          className="!bg-slate-50 !border-slate-300 !text-slate-900 placeholder:!text-slate-500 hover:!border-slate-400 focus:!bg-white focus:!border-teal-500 transition-colors"
                                          style={{
                                            maxWidth: 220,
                                            fontSize: 11,
                                            borderRadius: 6,
                                            padding: "4px 10px",
                                          }}
                                        />
                                        <Button
                                          size="small"
                                          icon={<PlusOutlined style={{ fontSize: 10 }} />}
                                          onClick={() => handleAddColumnName(tblName, colName)}
                                          disabled={!inputValue.trim()}
                                          style={{
                                            fontSize: 11,
                                            borderRadius: 6,
                                            height: 24,
                                            padding: "0 8px",
                                            display: "inline-flex",
                                            alignItems: "center",
                                          }}
                                        >
                                          Add
                                        </Button>
                                        <Button
                                          size="small"
                                          onClick={() =>
                                            setValueModalTarget({
                                              tableName: tblName,
                                              columnName: colName,
                                              businessName: m.business_name,
                                            })
                                          }
                                          style={{
                                            fontSize: 11,
                                            borderRadius: 6,
                                            height: 24,
                                            padding: "0 8px",
                                          }}
                                        >
                                          Values
                                        </Button>
                                      </div>
                                    </div>
                                  );
                                },
                              },
                              {
                                title: (
                                  <Tooltip title="When enabled, values in this column are masked before sending to the LLM for your account.">
                                    <span>LLM Mask</span>
                                  </Tooltip>
                                ),
                                key: "is_masked",
                                width: "12%",
                                align: "center" as const,
                                render: (_: any, record: TableColumn) => {
                                  const colName = record.name;
                                  const m = mappedByCol[colName] || {};
                                  const isMasked = Boolean(m.is_masked);
                                  const colKey = `${tblName}.${colName}`;
                                  return (
                                    <div className="flex flex-col items-center gap-1">
                                      <Tooltip
                                        title={
                                          isMasked
                                            ? "Masked from LLM for your account (click to unmask)"
                                            : "Visible to LLM (click to mask)"
                                        }
                                      >
                                        <Switch
                                          size="small"
                                          checked={isMasked}
                                          loading={maskingColumnKey === colKey}
                                          onChange={(checked) =>
                                            handleToggleColumnMasking(tblName, colName, checked)
                                          }
                                        />
                                      </Tooltip>
                                      {isMasked && (
                                        <Tag
                                          color="orange"
                                          style={{ fontSize: 10, margin: 0, padding: "0 5px", borderRadius: 4 }}
                                        >
                                          Masked
                                        </Tag>
                                      )}
                                    </div>
                                  );
                                },
                              },
                                // {
                                //   title: "Status",
                                //   key: "status",
                                //   width: "14%",
                                //   render: (_: any, record: TableColumn) => {
                                //     const colName = record.name;
                                //     const m = mappedByCol[colName] || {};
                                //     const st = m.status || "needs_review";
                                //     const label = st === "verified" ? "Verified" : st === "ai_draft" ? "AI draft" : "Needs review";
                                //     const color = st === "verified" ? "green" : st === "ai_draft" ? "blue" : "orange";
                                //     return (
                                //       <Tooltip title={st === "verified" ? "Verified by client" : "Click to mark Verified"}>
                                //         <Tag
                                //           color={color}
                                //           style={{
                                //             cursor: "pointer",
                                //             fontWeight: 700,
                                //             fontSize: 11,
                                //             borderRadius: 6,
                                //             padding: "2px 10px",
                                //             margin: 0,
                                //           }}
                                //           onClick={() => {
                                //             if (st !== "verified") {
                                //               updateLocalColumnField(tblName, colName, { status: "verified" });
                                //               handleVerifyTableColumns(tblName, [colName]);
                                //             }
                                //           }}
                                //         >
                                //           {label}
                                //         </Tag>
                                //       </Tooltip>
                                //     );
                                //   },
                                // },
                            ]}
                            pagination={false}
                            className="border border-[#e2e8f0] rounded-lg overflow-hidden bg-white dark:bg-slate-900"
                          />
                        </div>
                      );
                    },
                    expandedRowKeys: expandedTableKeys,
                    onExpandedRowsChange: (keys) => setExpandedTableKeys(keys as string[]),
                  }}
                  onRow={(record) => ({
                    onClick: () => {
                      setExpandedTableKeys((prev) =>
                        prev.includes(record.table_name)
                          ? prev.filter((k) => k !== record.table_name)
                          : [...prev, record.table_name]
                      );
                    },
                    style: { cursor: "pointer" },
                  })}
                  columns={[
                    {
                      title: "Table Name",
                      dataIndex: "table_name",
                      key: "table_name",
                      width: "30%",
                      render: (tableName: string, record: any) => {
                        const isExpanded = expandedTableKeys.includes(tableName);
                        return (
                          <div className="flex items-center gap-2.5">
                            <div className="w-8 h-8 rounded-lg bg-teal-50 dark:bg-teal-950/40 flex items-center justify-center text-teal-600 border border-teal-200 dark:border-teal-800 flex-shrink-0">
                              <DatabaseOutlined style={{ fontSize: 14 }} />
                            </div>
                            <div className="min-w-0">
                              <div className="font-mono font-bold text-sm text-slate-800 dark:text-slate-100 flex items-center gap-2 truncate">
                                <span>{tableName}</span>
                                {record.comment && (
                                  <Tag color="blue" style={{ fontSize: 10, padding: "0 5px" }}>
                                    {record.comment}
                                  </Tag>
                                )}
                              </div>
                              <span className="text-[11px] text-teal-600 font-medium">
                                {isExpanded ? "▾ Click to collapse columns" : "▸ Click to view columns"}
                              </span>
                            </div>
                          </div>
                        );
                      },
                    },
                    {
                      title: "Columns",
                      key: "columns_count",
                      width: "18%",
                      render: (_: any, record: any) => {
                        const cols = Array.isArray(record.columns) ? record.columns : Object.values(record.columns || {});
                        const mappedCols = columnMappings[record.table_name] || [];
                        const vCount = mappedCols.filter((c: any) => c.status === "verified").length;
                        return (
                          <div className="flex flex-col gap-1">
                            <Tag color="cyan" style={{ fontSize: 11, fontWeight: 700, padding: "2px 8px", borderRadius: 6, width: "fit-content" }}>
                              {cols.length} columns
                            </Tag>
                            {mappedCols.length > 0 && (
                              <span className="text-[10px] font-semibold text-emerald-700">
                                {vCount}/{cols.length} verified
                              </span>
                            )}
                          </div>
                        );
                      },
                    },
                    {
                      title: "Name",
                      key: "name_aliases",
                      width: "55%",
                      render: (_: any, record: any) => {
                        const tableName = record.table_name;
                        const namesList = tableCustomNames[tableName] || [];
                        const inputValue = newTableTagInput[tableName] || "";

                        return (
                          <div
                            className="flex flex-col gap-2 py-1"
                            onClick={(e) => e.stopPropagation()}
                          >
                            {/* Multiple Names Tag Badges */}
                            <div className="flex flex-wrap items-center gap-1.5 min-h-[26px]">
                              {namesList.length === 0 ? (
                                <span className="text-xs text-gray-400 italic">No alternative names added</span>
                              ) : (
                                namesList.map((nameStr, idx) => (
                                  <Tag
                                    key={idx}
                                    closable
                                    onClose={(e) => {
                                      e.preventDefault();
                                      handleRemoveTableSingleName(tableName, nameStr);
                                    }}
                                    color="cyan"
                                    style={{
                                      fontSize: 11,
                                      fontWeight: 600,
                                      borderRadius: 6,
                                      padding: "2px 8px",
                                      backgroundColor: "#f0fdfa",
                                      borderColor: "#99f6e4",
                                      color: "#0f766e",
                                      display: "inline-flex",
                                      alignItems: "center",
                                      gap: 4,
                                    }}
                                  >
                                    {nameStr}
                                  </Tag>
                                ))
                              )}
                            </div>

                            {/* Add Name Input & Action Buttons */}
                            <div className="flex items-center gap-2 flex-wrap">
                              <Input
                                size="small"
                                placeholder="Type a name & press Enter..."
                                value={inputValue}
                                onChange={(e) =>
                                  setNewTableTagInput((prev) => ({ ...prev, [tableName]: e.target.value }))
                                }
                                onKeyDown={(e) => {
                                  if (e.key === "Enter") {
                                    e.preventDefault();
                                    handleAddTableName(tableName);
                                  }
                                }}
                                className="!bg-slate-50 !border-slate-300 !text-slate-900 placeholder:!text-slate-500 hover:!border-slate-400 focus:!bg-white focus:!border-teal-500 transition-colors"
                                style={{
                                  width: 200,
                                  fontSize: 12,
                                  borderRadius: 6,
                                  padding: "4px 10px",
                                }}
                              />
                              <Button
                                size="small"
                                icon={<PlusOutlined />}
                                onClick={() => handleAddTableName(tableName)}
                                style={{ borderRadius: 6, fontSize: 11 }}
                              >
                                Add
                              </Button>
                              <Button
                                size="small"
                                type="primary"
                                icon={<SaveOutlined />}
                                onClick={() => handleSaveTableName(tableName)}
                                style={{
                                  backgroundColor: "#0d9488",
                                  borderColor: "#0d9488",
                                  borderRadius: 6,
                                  fontSize: 11,
                                  fontWeight: 600,
                                }}
                              >
                                Save
                              </Button>
                              {namesList.length > 0 && (
                                <Button
                                  size="small"
                                  danger
                                  icon={<DeleteOutlined />}
                                  onClick={() => handleClearTableNames(tableName)}
                                  style={{ borderRadius: 6, fontSize: 11 }}
                                >
                                  Remove
                                </Button>
                              )}
                            </div>
                          </div>
                        );
                      },
                    },
                  ]}
                />
              </div>
            )}
          </div>
        ) : (
          <Alert type="warning" title="No canonical schema information available. Please sync schema first." />
        )}
      </Modal>

      {/* Value Mapping Modal (Phase 2: Screen 2) */}
      {selectedKb && valueModalTarget && (
        <ValueMappingModal
          open={Boolean(valueModalTarget)}
          onClose={() => setValueModalTarget(null)}
          kbId={selectedKb.id}
          tableName={valueModalTarget.tableName}
          columnName={valueModalTarget.columnName}
          businessName={valueModalTarget.businessName}
          getAuthHeaders={getAuthHeaders}
        />
      )}

      {/* Alternative Names Notes & Preview Modal */}
      <Modal
        open={aliasNotesModalOpen}
        onCancel={() => {
          setAliasNotesModalOpen(false);
          setAliasNotesSearch("");
        }}
        footer={null}
        width="min(860px, 95vw)"
        styles={{
          container: { borderRadius: 20, overflow: "hidden" },
          body: { padding: "20px 24px", backgroundColor: "#faf9f6" },
        }}
        title={
          <div className="flex items-center justify-between pr-6 py-1">
            <div className="flex items-center gap-2.5">
              <div className="w-9 h-9 rounded-full bg-teal-50 border border-teal-200 flex items-center justify-center text-teal-700 shadow-sm">
                <BookOutlined style={{ fontSize: 17 }} />
              </div>
              <div>
                <div className="text-base font-bold text-slate-800 leading-tight">
                  Configured Alternative Names
                </div>
                <div className="text-xs text-gray-500 font-normal mt-0.5">
                  Overview of all original table & column names mapped to user-defined aliases
                </div>
              </div>
            </div>

            {/* Download and Action Buttons */}
            <div className="flex items-center gap-2">
              <Button
                size="small"
                icon={<DownloadOutlined />}
                onClick={() => handleDownloadAliasNotes("txt")}
                style={{
                  borderRadius: 8,
                  fontWeight: 600,
                  fontSize: 12,
                  borderColor: "#0d6e65",
                  color: "#0d6e65",
                  backgroundColor: "#f0fdfa",
                }}
              >
                Download (.txt)
              </Button>
              <Button
                size="small"
                icon={<DownloadOutlined />}
                onClick={() => handleDownloadAliasNotes("json")}
                style={{
                  borderRadius: 8,
                  fontWeight: 600,
                  fontSize: 12,
                  borderColor: "#cbd5e1",
                  color: "#475569",
                }}
              >
                JSON
              </Button>
            </div>
          </div>
        }
      >
        {(() => {
          const allAliases = getAliasSummaryList();
          const filterQ = aliasNotesSearch.trim().toLowerCase();

          const filteredList = allAliases.filter((item) => {
            if (!filterQ) return true;
            if (item.tableName.toLowerCase().includes(filterQ)) return true;
            if (item.tableAliases.some((a) => a.toLowerCase().includes(filterQ))) return true;
            return item.columnAliases.some(
              (c) =>
                c.columnName.toLowerCase().includes(filterQ) ||
                c.aliases.some((a) => a.toLowerCase().includes(filterQ))
            );
          });

          const totalConfiguredTables = allAliases.length;
          const totalColumnAliases = allAliases.reduce(
            (sum, item) => sum + item.columnAliases.reduce((cSum, c) => cSum + c.aliases.length, 0),
            0
          );
          const totalTableAliases = allAliases.reduce((sum, item) => sum + item.tableAliases.length, 0);

          return (
            <div className="flex flex-col gap-4 pt-1">
              {/* Instructions & Summary Banner */}
              <div className="p-3.5 rounded-xl bg-gradient-to-r from-teal-50 via-emerald-50 to-cyan-50 border border-teal-200/80 shadow-xs">
                <div className="flex items-start gap-2.5">
                  <InfoCircleOutlined style={{ color: "#0d9488", fontSize: 16, marginTop: 2 }} />
                  <div className="text-xs text-slate-700 leading-relaxed flex-1">
                    <div className="font-bold text-teal-900 mb-0.5">How Alternative Names Work</div>
                    When users ask questions using these alternative words (e.g. non-technical synonyms or custom aliases),
                    the GSearchAI retrieval engine automatically resolves them to their exact database tables and columns.
                  </div>
                </div>

                {/* Quick stats pills */}
                <div className="flex flex-wrap items-center gap-2 mt-3 pt-2.5 border-t border-teal-200/60 text-xs font-medium">
                  <Tag color="cyan" style={{ borderRadius: 6, padding: "2px 10px", fontWeight: 600 }}>
                    {totalConfiguredTables} Tables with Aliases
                  </Tag>
                  <Tag color="teal" style={{ borderRadius: 6, padding: "2px 10px", fontWeight: 600 }}>
                    {totalTableAliases} Alternative Table Names
                  </Tag>
                  <Tag color="blue" style={{ borderRadius: 6, padding: "2px 10px", fontWeight: 600 }}>
                    {totalColumnAliases} Alternative Column Names
                  </Tag>
                </div>
              </div>

              {/* Search filter for notes */}
              {allAliases.length > 0 && (
                <div className="flex items-center gap-2">
                  <Input
                    prefix={<SearchOutlined style={{ color: "#94a3b8" }} />}
                    placeholder="Filter notes by table, column, or alias word..."
                    value={aliasNotesSearch}
                    onChange={(e) => setAliasNotesSearch(e.target.value)}
                    allowClear
                    size="middle"
                    style={{ borderRadius: 8 }}
                  />
                </div>
              )}

              {/* List of Alternative Names clean and clear */}
              {allAliases.length === 0 ? (
                <div className="py-12 text-center bg-white rounded-xl border border-gray-200">
                  <Empty
                    description={
                      <div className="text-sm text-gray-500">
                        <div className="font-semibold mb-1">No alternative names added yet</div>
                        <div>You can add alternative table names or column names from the Data Dictionary table list.</div>
                      </div>
                    }
                  />
                </div>
              ) : filteredList.length === 0 ? (
                <div className="py-8 text-center bg-white rounded-xl border border-gray-200">
                  <Empty description="No alternative names matched your search." />
                </div>
              ) : (
                <div className="flex flex-col gap-3 max-h-[55vh] overflow-y-auto pr-1 custom-scrollbar">
                  {filteredList.map((item, idx) => {
                    const hasTableAliases = item.tableAliases.length > 0;
                    const hasColAliases = item.columnAliases.length > 0;

                    return (
                      <div
                        key={item.tableName}
                        className="p-4 rounded-xl bg-white border border-slate-200 hover:border-teal-300 transition-all shadow-xs flex flex-col gap-3"
                      >
                        {/* Table Header Row: original table name --> alternative name */}
                        <div className="flex flex-wrap items-center justify-between gap-2 pb-2.5 border-b border-slate-100">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="w-6 h-6 rounded-full bg-slate-100 text-slate-600 font-mono text-xs font-bold flex items-center justify-center">
                              {idx + 1}
                            </span>
                            <span className="font-mono font-bold text-sm text-slate-800 bg-slate-100 px-2 py-0.5 rounded">
                              {item.tableName}
                            </span>

                            {hasTableAliases ? (
                              <div className="flex items-center gap-1.5">
                                <ArrowRightOutlined style={{ fontSize: 11, color: "#0d9488" }} />
                                <span className="text-xs font-medium text-gray-500">Alternative Name:</span>
                                {item.tableAliases.map((aliasStr, aIdx) => (
                                  <Tag
                                    key={aIdx}
                                    color="cyan"
                                    style={{
                                      fontSize: 12,
                                      fontWeight: 700,
                                      borderRadius: 6,
                                      padding: "2px 9px",
                                      backgroundColor: "#f0fdfa",
                                      borderColor: "#99f6e4",
                                      color: "#0f766e",
                                    }}
                                  >
                                    {aliasStr}
                                  </Tag>
                                ))}
                              </div>
                            ) : (
                              <span className="text-xs text-gray-400 italic">
                                (No alternative table name set — original table name used)
                              </span>
                            )}
                          </div>

                          <Tag color={hasTableAliases ? "teal" : "default"} style={{ fontSize: 11, borderRadius: 6 }}>
                            {item.columnAliases.length} column(s) with aliases
                          </Tag>
                        </div>

                        {/* Column Aliases Section Under Table */}
                        {hasColAliases ? (
                          <div className="bg-slate-50/80 rounded-lg p-3 border border-slate-100 flex flex-col gap-2">
                            <div className="text-[11px] font-semibold text-slate-500 uppercase tracking-wider flex items-center gap-1">
                              <span>Under &quot;{item.tableName}&quot;, column alternative words:</span>
                            </div>
                            <div className="flex flex-col gap-2 pl-2">
                              {item.columnAliases.map((colItem) => (
                                <div
                                  key={colItem.columnName}
                                  className="flex flex-wrap items-center gap-2 text-xs"
                                >
                                  <span className="font-mono font-bold text-slate-700 bg-white border border-slate-200 px-2 py-0.5 rounded shadow-2xs">
                                    {colItem.columnName}
                                  </span>
                                  <ArrowRightOutlined style={{ fontSize: 10, color: "#0284c7" }} />
                                  <span className="text-xs text-slate-500 font-medium">Alternative Word(s):</span>
                                  {colItem.aliases.map((colAlias, cIdx) => (
                                    <Tag
                                      key={cIdx}
                                      color="blue"
                                      style={{
                                        fontSize: 11,
                                        fontWeight: 600,
                                        borderRadius: 6,
                                        padding: "2px 8px",
                                        backgroundColor: "#f0f9ff",
                                        borderColor: "#bae6fd",
                                        color: "#0369a1",
                                      }}
                                    >
                                      {colAlias}
                                    </Tag>
                                  ))}
                                </div>
                              ))}
                            </div>
                          </div>
                        ) : (
                          <div className="text-xs text-gray-400 italic pl-1">
                            No alternative column names defined for this table.
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          );
        })()}
      </Modal>

      {/* Observability Trace Drawer */}
      <Drawer
        title={
          <div className="flex items-center gap-2">
            <ThunderboltOutlined style={{ color: "var(--app-primary)" }} />
            <span>
              {inspectedTrace ? "Historical Query Audit Trace" : "End-to-End Pipeline Observability Trace"}
            </span>
          </div>
        }
        size={750}
        open={observabilityOpen}
        onClose={() => {
          setObservabilityOpen(false);
          setInspectedTrace(null);
          setActiveTraceTurn(null);
        }}
      >
        {inspectedTrace ? (
          <div className="flex flex-col gap-6">
            {/* Total Latency Header */}
            <div className="flex items-center justify-between p-3 rounded-lg bg-teal-500/10 border border-teal-500/30">
              <div>
                <Text strong style={{ color: "var(--app-text)" }}>Total Query Latency:</Text>
                <div className="text-2xl font-bold text-teal-400">
                  {inspectedTrace.total_latency_ms.toFixed(1)} ms
                </div>
              </div>
              <Space direction="vertical" orientation="vertical" align="end">
                <Tag color={inspectedTrace.final_status === "SUCCESS" ? "green" : inspectedTrace.final_status === "SECURITY_REJECTED" ? "red" : "orange"}>
                  {inspectedTrace.final_status}
                </Tag>
                <span className="text-xs font-mono text-gray-400">
                  ID: {inspectedTrace.query_id ? inspectedTrace.query_id.substring(0, 13) : inspectedTrace.id.substring(0, 13)}...
                </span>
              </Space>
            </div>

            {/* Question */}
            <Card size="small" title="User Question">
              <div className="text-sm font-sans text-gray-200">
                {inspectedTrace.sanitized_user_query}
              </div>
            </Card>

            {/* Stage Latencies Overview */}
            <Card size="small" title="Pipeline Stage Latencies Breakdown">
              <div className="grid grid-cols-2 sm:grid-cols-3 gap-2 text-xs">
                <div className="p-2 bg-gray-900 rounded border border-gray-800">
                  <Text type="secondary">Retrieval</Text>
                  <div className="font-bold text-teal-300">{inspectedTrace.retrieval_latency_ms?.toFixed(1) || 0} ms</div>
                </div>
                <div className="p-2 bg-gray-900 rounded border border-gray-800">
                  <Text type="secondary">Planning</Text>
                  <div className="font-bold text-teal-300">{inspectedTrace.planning_latency_ms?.toFixed(1) || 0} ms</div>
                </div>
                <div className="p-2 bg-gray-900 rounded border border-gray-800">
                  <Text type="secondary">SQL Generation</Text>
                  <div className="font-bold text-teal-300">{inspectedTrace.sql_generation_latency_ms?.toFixed(1) || 0} ms</div>
                </div>
                <div className="p-2 bg-gray-900 rounded border border-gray-800">
                  <Text type="secondary">AST Validation</Text>
                  <div className="font-bold text-teal-300">{inspectedTrace.validation_latency_ms?.toFixed(1) || 0} ms</div>
                </div>
                <div className="p-2 bg-gray-900 rounded border border-gray-800">
                  <Text type="secondary">DB Driver Exec</Text>
                  <div className="font-bold text-teal-300">{inspectedTrace.database_execution_latency_ms?.toFixed(1) || 0} ms</div>
                </div>
                <div className="p-2 bg-gray-900 rounded border border-gray-800">
                  <Text type="secondary">Answer Synthesis</Text>
                  <div className="font-bold text-teal-300">{inspectedTrace.answer_synthesis_latency_ms?.toFixed(1) || 0} ms</div>
                </div>
              </div>
            </Card>

            {/* Execution Result Summary */}
            <Card size="small" title="Database Execution Result Summary">
              <div className="grid grid-cols-3 gap-2 text-xs text-center">
                <div className="p-2 bg-gray-900 rounded">
                  <Text type="secondary">Rows Returned</Text>
                  <div className="font-bold text-base">{inspectedTrace.row_count}</div>
                </div>
                <div className="p-2 bg-gray-900 rounded">
                  <Text type="secondary">Columns</Text>
                  <div className="font-bold text-base">{inspectedTrace.column_count}</div>
                </div>
                <div className="p-2 bg-gray-900 rounded">
                  <Text type="secondary">Truncated</Text>
                  <div className="font-bold text-base">
                    {inspectedTrace.truncated ? "YES" : "NO"}
                  </div>
                </div>
              </div>
            </Card>

            {/* Security & Grounding Policy Status */}
            <Card size="small" title="Security & Grounding Status">
              <div className="flex flex-col gap-2 text-xs">
                <div className="flex items-center justify-between">
                  <span>AST Security Policy:</span>
                  <Tag color={inspectedTrace.ast_valid ? "green" : "red"}>
                    {inspectedTrace.ast_valid ? "AST VALID" : "AST REJECTED"}
                  </Tag>
                </div>
                <div className="flex items-center justify-between">
                  <span>Grounding Status:</span>
                  <Tag color="green">{inspectedTrace.grounding_status}</Tag>
                </div>
                <div className="flex items-center justify-between">
                  <span>Verification Status:</span>
                  <Tag color="blue">{inspectedTrace.verification_status}</Tag>
                </div>
                {inspectedTrace.fallback_used && (
                  <Alert type="warning" title="Deterministic Fallback Activated for this query" showIcon />
                )}
                {inspectedTrace.sanitized_error && (
                  <Alert type="error" title={`Error: ${inspectedTrace.sanitized_error}`} showIcon />
                )}
              </div>
            </Card>
          </div>
        ) : activeTraceTurn?.answer?.pipeline_trace ? (() => {
          const trace = activeTraceTurn.answer.pipeline_trace!;
          return (
          <div className="flex flex-col gap-6">
            {/* Total Latency Header */}
            <div className="flex items-center justify-between p-3 rounded-lg bg-teal-500/10 border border-teal-500/30">
              <div>
                <Text strong style={{ color: "var(--app-text)" }}>Total Query Latency:</Text>
                <div className="text-2xl font-bold text-teal-400">
                  {trace.total_latency_ms} ms
                </div>
              </div>
              <Space direction="vertical" orientation="vertical" align="end">
                <Tag color={trace.success ? "green" : "red"}>
                  {trace.success ? "PIPELINE SUCCESS" : "PIPELINE FAILED"}
                </Tag>
                <span className="text-xs font-mono text-gray-400">
                  ID: {trace.query_id?.substring(0, 13)}...
                </span>
              </Space>
            </div>

            {/* Stage 1: Phase 2A Retrieval */}
            <Card
              size="small"
              title={
                <div className="flex items-center justify-between">
                  <span>1. Phase 2A: Semantic Schema Retrieval</span>
                  <Tag color="cyan">{trace.retrieval.latency_ms} ms</Tag>
                </div>
              }
            >
              <div className="flex flex-col gap-2 text-xs">
                <div>
                  <Text strong>Selected Tables ({trace.retrieval.retrieved_tables.length}): </Text>
                  {trace.retrieval.retrieved_tables.map((t) => (
                    <Tag key={t} color="blue">{t}</Tag>
                  ))}
                </div>

                {Object.keys(trace.retrieval.table_scores || {}).length > 0 && (
                  <div>
                    <Text strong>Relevance Scores: </Text>
                    <div className="font-mono text-gray-300 mt-1">
                      {Object.entries(trace.retrieval.table_scores).map(([tbl, sc]: [string, any]) => (
                        <span key={tbl} className="mr-3">
                          {tbl}: <b>
                            {typeof sc === "object"
                              ? (sc.final_score !== undefined ? sc.final_score.toFixed(3) : JSON.stringify(sc))
                              : (typeof sc === "number" ? sc.toFixed(3) : String(sc))}
                          </b>
                        </span>
                      ))}
                    </div>
                  </div>
                )}

                {(trace.retrieval.selected_relationships || []).length > 0 && (
                  <div>
                    <Text strong>Selected Foreign Key Paths: </Text>
                    <ul className="list-disc pl-4 font-mono text-gray-300">
                      {trace.retrieval.selected_relationships.map((rel, i) => (
                        <li key={i}>{rel}</li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            </Card>

            {/* Stage 2: Phase 2B Query Planning */}
            <Card
              size="small"
              title={
                <div className="flex items-center justify-between">
                  <span>2. Phase 2B: Query Planning (QueryPlanIR)</span>
                  <Tag color="cyan">{trace.planning.latency_ms} ms</Tag>
                </div>
              }
            >
              <div className="flex flex-col gap-2 text-xs">
                <div>
                  <Text strong>Classified Intent: </Text>
                  <Tag color="purple">{trace.planning.intent}</Tag>
                </div>
                <div>
                  <Text strong>Target Tables: </Text>
                  {(trace.planning.tables || []).join(", ")}
                </div>
                {(trace.planning.joins || []).length > 0 && (
                  <div>
                    <Text strong>Join Conditions: </Text>
                    <ul className="list-disc pl-4 font-mono text-gray-300">
                      {trace.planning.joins.map((j, i) => (
                        <li key={i}>{j}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {(trace.planning.filters || []).length > 0 && (
                  <div>
                    <Text strong>Filters: </Text>
                    <span className="font-mono text-gray-300">
                      {trace.planning.filters.join(" AND ")}
                    </span>
                  </div>
                )}
                {(trace.planning.aggregations || []).length > 0 && (
                  <div>
                    <Text strong>Aggregations: </Text>
                    <span className="font-mono text-gray-300">
                      {trace.planning.aggregations.join(", ")}
                    </span>
                  </div>
                )}
              </div>
            </Card>

            {/* Stage 3: Phase 2B SQL Generation & AST Validation */}
            <Card
              size="small"
              title={
                <div className="flex items-center justify-between">
                  <span>3. Phase 2B: SQL Generation & AST Security</span>
                  <Tag color="cyan">{trace.sql_generation.latency_ms} ms</Tag>
                </div>
              }
            >
              <div className="flex flex-col gap-2 text-xs">
                <div className="flex items-center justify-between">
                  <div>
                    <Text strong>AST Validation: </Text>
                    <Tag color={trace.sql_generation.ast_valid ? "green" : "red"}>
                      {trace.sql_generation.ast_valid ? "AST PASSED" : "AST REJECTED"}
                    </Tag>
                  </div>
                  <div>
                    <Text strong>Repair Loops: </Text>
                    <span>{trace.sql_generation.repair_attempts}</span>
                  </div>
                </div>

                <div>
                  <Text strong>Parameterized Candidate SQL: </Text>
                  <pre className="p-3 bg-gray-900 text-teal-300 rounded font-mono text-xs overflow-x-auto mt-1">
                    {trace.sql_generation.candidate_sql}
                  </pre>
                </div>

                {Object.keys(trace.sql_generation.parameters || {}).length > 0 && (
                  <div>
                    <Text strong>Parameters: </Text>
                    <pre className="p-2 bg-gray-900 text-gray-300 rounded font-mono text-xs mt-1">
                      {JSON.stringify(trace.sql_generation.parameters, null, 2)}
                    </pre>
                  </div>
                )}
              </div>
            </Card>

            {/* Stage 4: Phase 2C Read-Only Execution */}
            <Card
              size="small"
              title={
                <div className="flex items-center justify-between">
                  <span>4. Phase 2C: Read-Only Driver Execution</span>
                  <Tag color="cyan">{trace.execution.execution_time_ms} ms</Tag>
                </div>
              }
            >
              <div className="grid grid-cols-3 gap-2 text-xs text-center">
                <div className="p-2 bg-gray-900 rounded">
                  <Text type="secondary">Rows Returned</Text>
                  <div className="font-bold text-base">{trace.execution.row_count}</div>
                </div>
                <div className="p-2 bg-gray-900 rounded">
                  <Text type="secondary">Columns</Text>
                  <div className="font-bold text-base">{trace.execution.column_count}</div>
                </div>
                <div className="p-2 bg-gray-900 rounded">
                  <Text type="secondary">Truncated</Text>
                  <div className="font-bold text-base">
                    {trace.execution.truncated ? "YES" : "NO"}
                  </div>
                </div>
              </div>
            </Card>

            {/* Stage 5: Phase 2D Grounded Synthesis */}
            <Card
              size="small"
              title={
                <div className="flex items-center justify-between">
                  <span>5. Phase 2D: Grounded Synthesis & Verification</span>
                  <Tag color="cyan">{trace.synthesis.latency_ms} ms</Tag>
                </div>
              }
            >
              <div className="flex flex-col gap-2 text-xs">
                <div className="flex items-center justify-between">
                  <span>Path: <b>{trace.synthesis.deterministic ? "Deterministic Fast-Path (Zero LLM)" : "LLM Synthesized"}</b></span>
                  <Tag color="green">{trace.synthesis.grounding_status}</Tag>
                </div>
                <div className="flex items-center justify-between">
                  <span>Verifier Gate: <b>{trace.synthesis.verification_status}</b></span>
                  <span>Repair Attempts: <b>{trace.synthesis.repair_attempts}</b></span>
                </div>
              </div>
            </Card>

            {/* Stage 6: LLM Masking & Demasking */}
            {(() => {
              const masking = trace.masking;
              const isMaskingActive = Boolean(masking?.enabled);
              const maskedCount = masking?.masked_value_count ?? 0;
              const chartStage = masking?.stages?.find(
                (s) => s.stage === "chart_generation" && s.applied
              );

              return (
                <Card
                  size="small"
                  title={
                    <div className="flex items-center justify-between gap-2 flex-wrap">
                      <span>6. LLM Masking &amp; Demasking</span>
                      <div className="flex items-center gap-1.5">
                        <Tag color={isMaskingActive ? "orange" : "default"} style={{ margin: 0 }}>
                          {isMaskingActive ? "ACTIVE" : "NOT APPLIED"}
                        </Tag>
                        <Tag color={maskedCount > 0 ? "cyan" : "default"} style={{ margin: 0 }}>
                          {maskedCount} {maskedCount === 1 ? "value" : "values"} masked
                        </Tag>
                      </div>
                    </div>
                  }
                >
                  {!masking || (!isMaskingActive && maskedCount === 0) ? (
                    <div className="text-xs text-gray-400">
                      No columns masked for this query.
                    </div>
                  ) : (
                    <div className="flex flex-col gap-3 text-xs">
                      {masking.configured_rules && masking.configured_rules.length > 0 && (
                        <div>
                          <Text strong>Configured Rules: </Text>
                          <div className="flex flex-wrap gap-1 mt-1">
                            {masking.configured_rules.map((rule) => (
                              <Tag key={rule} color="purple" style={{ margin: 0, fontFamily: "monospace" }}>
                                {rule}
                              </Tag>
                            ))}
                          </div>
                        </div>
                      )}

                      {masking.masked_columns && masking.masked_columns.length > 0 && (
                        <div>
                          <Text strong>Masked Columns: </Text>
                          <div className="flex flex-wrap gap-1 mt-1">
                            {masking.masked_columns.map((col) => (
                              <Tag key={col} color="orange" style={{ margin: 0, fontFamily: "monospace" }}>
                                {col}
                              </Tag>
                            ))}
                          </div>
                        </div>
                      )}

                      {masking.mappings && masking.mappings.length > 0 && (
                        <div>
                          <Text strong>Truth vs. Masked Value Mappings:</Text>
                          <div className="mt-1.5 overflow-x-auto rounded border border-gray-800">
                            <table className="w-full text-left border-collapse text-xs">
                              <thead>
                                <tr className="bg-gray-900 text-gray-300 border-b border-gray-800">
                                  <th className="py-1.5 px-2.5 font-semibold">Column</th>
                                  <th className="py-1.5 px-2.5 font-semibold">Masked Value Sent to LLM</th>
                                  <th className="py-1.5 px-2.5 font-semibold">Truth Value (After Demasking)</th>
                                </tr>
                              </thead>
                              <tbody>
                                {masking.mappings.map((m, idx) => (
                                  <tr key={`${m.column}-${m.placeholder}-${idx}`} className="border-b border-gray-800/60 last:border-b-0">
                                    <td className="py-1.5 px-2.5 font-mono text-gray-200">{m.column}</td>
                                    <td className="py-1.5 px-2.5">
                                      <code className="px-1.5 py-0.5 rounded bg-amber-950/60 text-amber-300 border border-amber-800/60">
                                        {m.placeholder}
                                      </code>
                                    </td>
                                    <td className="py-1.5 px-2.5">
                                      <code className="px-1.5 py-0.5 rounded bg-emerald-950/60 text-emerald-300 border border-emerald-800/60">
                                        {m.original_value}
                                      </code>
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        </div>
                      )}

                      {(masking.before_demask_answer || masking.after_demask_answer) && (
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
                          <div>
                            <Text strong>LLM Output (Masked):</Text>
                            <pre className="p-2.5 bg-gray-900 text-amber-200 rounded font-mono text-[11px] overflow-x-auto whitespace-pre-wrap mt-1 max-h-48 overflow-y-auto">
                              {masking.before_demask_answer || "—"}
                            </pre>
                          </div>
                          <div>
                            <Text strong>Final Answer (Demasked):</Text>
                            <pre className="p-2.5 bg-gray-900 text-emerald-200 rounded font-mono text-[11px] overflow-x-auto whitespace-pre-wrap mt-1 max-h-48 overflow-y-auto">
                              {masking.after_demask_answer || "—"}
                            </pre>
                          </div>
                        </div>
                      )}

                      {chartStage && (
                        <div className="pt-2 border-t border-gray-800">
                          <Text strong>Chart Generation Masking:</Text>
                          <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5 mt-1.5">
                            <div>
                              <span className="text-[11px] text-gray-400">Before Demask</span>
                              <pre className="p-2 bg-gray-900 text-amber-200 rounded font-mono text-[11px] overflow-x-auto whitespace-pre-wrap mt-0.5 max-h-40 overflow-y-auto">
                                {typeof chartStage.before_demask === "string"
                                  ? chartStage.before_demask
                                  : JSON.stringify(chartStage.before_demask ?? null, null, 2)}
                              </pre>
                            </div>
                            <div>
                              <span className="text-[11px] text-gray-400">After Demask</span>
                              <pre className="p-2 bg-gray-900 text-emerald-200 rounded font-mono text-[11px] overflow-x-auto whitespace-pre-wrap mt-0.5 max-h-40 overflow-y-auto">
                                {typeof chartStage.after_demask === "string"
                                  ? chartStage.after_demask
                                  : JSON.stringify(chartStage.after_demask ?? null, null, 2)}
                              </pre>
                            </div>
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </Card>
              );
            })()}
          </div>
          );
        })() : activeTraceTurn ? (
          <div className="flex flex-col gap-4">
            <Alert
              title="Detailed stage-by-stage pipeline trace telemetry was not stored for this saved turn."
              type="info"
              showIcon
            />
            <Card size="small" title="Turn Summary">
              <div className="flex flex-col gap-3 text-xs">
                <div>
                  <Text strong>Question: </Text>
                  <span>{activeTraceTurn.question}</span>
                </div>
                <div className="flex items-center gap-2 flex-wrap">
                  <Tag color="green">{activeTraceTurn.answer.grounding_status}</Tag>
                  <Tag color="blue">{activeTraceTurn.answer.verification_status}</Tag>
                  {activeTraceTurn.answer.execution_time_ms != null && (
                    <Tag color="cyan">⚡ {Number(activeTraceTurn.answer.execution_time_ms).toFixed(1)} ms</Tag>
                  )}
                </div>
                {activeTraceTurn.answer.generation_metadata?.sql && (
                  <div>
                    <Text strong>Executed SQL:</Text>
                    <pre className="p-3 bg-gray-900 text-teal-300 rounded font-mono text-xs overflow-x-auto mt-1">
                      {String(activeTraceTurn.answer.generation_metadata.sql)}
                    </pre>
                  </div>
                )}
              </div>
            </Card>
          </div>
        ) : (
          <Alert title="No trace telemetry available for this query." type="info" />
        )}
      </Drawer>

      {/* Configure Structured Entity Profile Modal */}
      <Modal
        title="Configure Structured Entity Profile"
        open={profileModalOpen}
        onCancel={() => setProfileModalOpen(false)}
        footer={[
          <Button key="cancel" onClick={() => setProfileModalOpen(false)}>Cancel</Button>,
          <Button
            key="save"
            type="primary"
            loading={profileSaving}
            style={{ backgroundColor: "#0d6e65", borderColor: "#0d6e65" }}
            onClick={handleSaveStructuredProfile}
          >
            Save Profile
          </Button>,
        ]}
        width={640}
      >
        <div className="flex flex-col gap-3 pt-2">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <Text strong className="text-xs">Schema Name</Text>
              <Input value={profileSchemaName} onChange={(e) => setProfileSchemaName(e.target.value)} className="mt-1" />
            </div>
            <div>
              <Text strong className="text-xs">Table Name</Text>
              <Input value={profileTableName} onChange={(e) => setProfileTableName(e.target.value)} className="mt-1" />
            </div>
            <div>
              <Text strong className="text-xs">Primary Key Column</Text>
              <Input value={profilePrimaryKey} onChange={(e) => setProfilePrimaryKey(e.target.value)} className="mt-1" />
            </div>
            <div>
              <Text strong className="text-xs">Business Key Column</Text>
              <Input value={profileBusinessKey} onChange={(e) => setProfileBusinessKey(e.target.value)} className="mt-1" />
            </div>
            <div>
              <Text strong className="text-xs">Status Column</Text>
              <Input value={profileStatusCol} onChange={(e) => setProfileStatusCol(e.target.value)} className="mt-1" />
            </div>
            <div>
              <Text strong className="text-xs">Subject Column</Text>
              <Input value={profileSubjectCol} onChange={(e) => setProfileSubjectCol(e.target.value)} className="mt-1" />
            </div>
            <div>
              <Text strong className="text-xs">Created At Column</Text>
              <Input value={profileCreatedCol} onChange={(e) => setProfileCreatedCol(e.target.value)} className="mt-1" />
            </div>
            <div>
              <Text strong className="text-xs">Updated At Column</Text>
              <Input value={profileUpdatedCol} onChange={(e) => setProfileUpdatedCol(e.target.value)} className="mt-1" />
            </div>
          </div>
          <div>
            <Text strong className="text-xs">Description Columns (comma-separated)</Text>
            <Input value={profileDescCols} onChange={(e) => setProfileDescCols(e.target.value)} className="mt-1" />
          </div>
          <div>
            <Text strong className="text-xs">Resolution Columns (comma-separated)</Text>
            <Input value={profileResCols} onChange={(e) => setProfileResCols(e.target.value)} className="mt-1" />
          </div>
          <div>
            <Text strong className="text-xs">PII Blocked Columns (comma-separated)</Text>
            <Input.TextArea rows={2} value={profilePiiCols} onChange={(e) => setProfilePiiCols(e.target.value)} className="mt-1" />
          </div>
        </div>
      </Modal>

      {/* Edit Status Mapping Modal */}
      <Modal
        title={`Status Code Mapping — ${statusMapTargetSchema}.${statusMapTargetTable}`}
        open={statusMapModalOpen}
        onCancel={() => setStatusMapModalOpen(false)}
        footer={[
          <Button key="cancel" onClick={() => setStatusMapModalOpen(false)}>Cancel</Button>,
          <Button
            key="save"
            type="primary"
            loading={statusMapSaving}
            style={{ backgroundColor: "#0d6e65", borderColor: "#0d6e65" }}
            onClick={handleSaveStatusMapping}
          >
            Save & Recompute Local Mirror
          </Button>,
        ]}
        width={620}
      >
        <div className="flex flex-col gap-3 pt-2">
          <div>
            <Text strong className="text-xs">Mapping Version</Text>
            <Input value={statusMapVersion} onChange={(e) => setStatusMapVersion(e.target.value)} className="mt-1" />
          </div>
          <div>
            <Text strong className="text-xs">Status Mapping JSON</Text>
            <Input.TextArea
              rows={10}
              value={statusMapJson}
              onChange={(e) => setStatusMapJson(e.target.value)}
              className="mt-1 font-mono text-xs"
            />
          </div>
        </div>
      </Modal>
    </div>
  );
}
