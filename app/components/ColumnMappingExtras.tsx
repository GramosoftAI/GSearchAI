"use client";

import React, { useState } from "react";
import {
  Button,
  Input,
  Select,
  Tag,
  Space,
  Table,
  Empty,
  Popconfirm,
  Tooltip,
  Badge,
} from "antd";
import {
  PlusOutlined,
  DeleteOutlined,
  CheckCircleOutlined,
  ThunderboltOutlined,
  LinkOutlined,
  FunctionOutlined,
  QuestionCircleOutlined,
  SaveOutlined,
} from "@ant-design/icons";
import { toast } from "react-hot-toast";

export interface SemanticMetricItem {
  id?: string;
  name: string;
  description?: string | null;
  formula_sql: string;
  table_name?: string | null;
  depends_on_columns?: string[];
  filter_condition?: string | null;
  synonyms?: string[];
  unit?: string | null;
  status: string;
}

export interface ApprovedJoinItem {
  id?: string | null;
  source_table: string;
  source_column: string;
  target_table: string;
  target_column: string;
  relationship_type: string;
  description?: string | null;
  is_active: boolean;
  status: string;
  source: string;
}

export interface UnmatchedTermItem {
  id: string;
  term: string;
  sample_question?: string | null;
  occurrence_count: number;
  status: string;
}

interface MetricsPanelProps {
  metrics: SemanticMetricItem[];
  tableNames: string[];
  loading: boolean;
  suggestLoading: boolean;
  onSaveMetric: (metric: SemanticMetricItem) => Promise<void>;
  onDeleteMetric: (id: string) => Promise<void>;
  onSuggestMetrics: () => Promise<void>;
}

export const SemanticMetricsPanel: React.FC<MetricsPanelProps> = ({
  metrics,
  tableNames,
  loading,
  suggestLoading,
  onSaveMetric,
  onDeleteMetric,
  onSuggestMetrics,
}) => {
  const [name, setName] = useState("");
  const [formulaSql, setFormulaSql] = useState("");
  const [tableName, setTableName] = useState<string | undefined>(undefined);
  const [description, setDescription] = useState("");
  const [synonymsText, setSynonymsText] = useState("");
  const [unit, setUnit] = useState("");
  const [saving, setSaving] = useState(false);

  const handleAdd = async () => {
    if (!name.trim() || !formulaSql.trim()) {
      toast.error("Please enter both a metric name and a SQL formula.");
      return;
    }
    setSaving(true);
    try {
      await onSaveMetric({
        name: name.trim(),
        formula_sql: formulaSql.trim(),
        table_name: tableName || null,
        description: description.trim() || null,
        synonyms: synonymsText
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        unit: unit.trim() || null,
        status: "verified",
      });
      setName("");
      setFormulaSql("");
      setTableName(undefined);
      setDescription("");
      setSynonymsText("");
      setUnit("");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="p-4 rounded-xl bg-white border border-slate-200 shadow-sm">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-3">
          <div>
            <div className="text-sm font-bold text-slate-800 flex items-center gap-2">
              <FunctionOutlined className="text-teal-600" />
              <span>Named Metrics &amp; Calculated Formulas</span>
            </div>
            <div className="text-xs text-slate-500 mt-0.5">
              Define business KPIs spanning multiple columns or filters (e.g.{" "}
              <code>Profit = sale_amt - cost_amt</code> or{" "}
              <code>Pending claims = COUNT(*) FILTER (WHERE st_cd = &apos;P&apos;)</code>).
            </div>
          </div>
          <Button
            icon={<ThunderboltOutlined />}
            loading={suggestLoading}
            onClick={onSuggestMetrics}
            style={{
              borderRadius: 8,
              borderColor: "#0d9488",
              color: "#0d9488",
              fontWeight: 600,
            }}
          >
            Suggest Metrics with AI
          </Button>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-12 gap-2.5 pt-2 border-t border-slate-100">
          <div className="md:col-span-3">
            <Input
              placeholder="Metric name (e.g. Profit)"
              value={name}
              onChange={(e) => setName(e.target.value)}
              size="small"
              style={{ borderRadius: 6 }}
            />
          </div>
          <div className="md:col-span-4">
            <Input
              placeholder="Formula SQL (e.g. SUM(sale_amt - cost_amt))"
              value={formulaSql}
              onChange={(e) => setFormulaSql(e.target.value)}
              size="small"
              style={{ borderRadius: 6, fontFamily: "monospace" }}
            />
          </div>
          <div className="md:col-span-2">
            <Select
              allowClear
              showSearch
              placeholder="Primary table"
              value={tableName}
              onChange={(v) => setTableName(v)}
              options={tableNames.map((t) => ({ label: t, value: t }))}
              size="small"
              style={{ width: "100%" }}
            />
          </div>
          <div className="md:col-span-3">
            <Input
              placeholder="Synonyms (comma-separated)"
              value={synonymsText}
              onChange={(e) => setSynonymsText(e.target.value)}
              size="small"
              style={{ borderRadius: 6 }}
            />
          </div>
          <div className="md:col-span-8">
            <Input
              placeholder="Business description (optional)"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              size="small"
              style={{ borderRadius: 6 }}
            />
          </div>
          <div className="md:col-span-2">
            <Input
              placeholder="Unit (e.g. INR, %)"
              value={unit}
              onChange={(e) => setUnit(e.target.value)}
              size="small"
              style={{ borderRadius: 6 }}
            />
          </div>
          <div className="md:col-span-2 flex justify-end">
            <Button
              type="primary"
              size="small"
              icon={<PlusOutlined />}
              loading={saving}
              onClick={handleAdd}
              style={{
                backgroundColor: "#0d9488",
                borderColor: "#0d9488",
                borderRadius: 6,
                fontWeight: 600,
                width: "100%",
              }}
            >
              Add Metric
            </Button>
          </div>
        </div>
      </div>

      <Table
        rowKey={(r) => r.id || r.name}
        loading={loading}
        dataSource={metrics}
        pagination={{ pageSize: 10 }}
        locale={{ emptyText: <Empty description="No named metrics defined yet." /> }}
        className="border border-slate-200 rounded-xl overflow-hidden bg-white shadow-sm"
        columns={[
          {
            title: "Metric",
            dataIndex: "name",
            key: "name",
            width: "20%",
            render: (val: string, rec: SemanticMetricItem) => (
              <div>
                <div className="font-bold text-slate-800 text-xs">{val}</div>
                {rec.table_name && (
                  <Tag color="cyan" style={{ fontSize: 10, marginTop: 2 }}>
                    {rec.table_name}
                  </Tag>
                )}
              </div>
            ),
          },
          {
            title: "Formula SQL",
            dataIndex: "formula_sql",
            key: "formula_sql",
            width: "28%",
            render: (val: string) => (
              <code className="text-[11px] bg-slate-100 px-2 py-0.5 rounded text-slate-800 block break-all">
                {val}
              </code>
            ),
          },
          {
            title: "Description & Synonyms",
            key: "desc",
            width: "32%",
            render: (_: any, rec: SemanticMetricItem) => (
              <div className="space-y-1">
                <div className="text-xs text-slate-600">{rec.description || "—"}</div>
                <div className="flex flex-wrap gap-1">
                  {(rec.synonyms || []).map((s, idx) => (
                    <Tag key={idx} style={{ fontSize: 10, margin: 0, borderRadius: 4 }}>
                      {s}
                    </Tag>
                  ))}
                </div>
              </div>
            ),
          },
          {
            title: "Status",
            key: "status",
            width: "10%",
            render: (_: any, rec: SemanticMetricItem) => (
              <Tag
                color={rec.status === "verified" ? "green" : rec.status === "ai_draft" ? "blue" : "orange"}
                style={{ cursor: "pointer", fontWeight: 600, fontSize: 11, borderRadius: 6 }}
                onClick={() => {
                  if (rec.status !== "verified") {
                    onSaveMetric({ ...rec, status: "verified" });
                  }
                }}
              >
                {rec.status === "verified" ? "Verified" : rec.status === "ai_draft" ? "AI draft" : "Needs review"}
              </Tag>
            ),
          },
          {
            title: "Actions",
            key: "actions",
            width: "10%",
            render: (_: any, rec: SemanticMetricItem) => (
              <Space size="small">
                {rec.status !== "verified" && (
                  <Tooltip title="Verify metric">
                    <Button
                      size="small"
                      type="text"
                      icon={<CheckCircleOutlined style={{ color: "#059669" }} />}
                      onClick={() => onSaveMetric({ ...rec, status: "verified" })}
                    />
                  </Tooltip>
                )}
                {rec.id && (
                  <Popconfirm title="Delete this metric?" onConfirm={() => onDeleteMetric(rec.id!)}>
                    <Button size="small" type="text" danger icon={<DeleteOutlined />} />
                  </Popconfirm>
                )}
              </Space>
            ),
          },
        ]}
      />
    </div>
  );
};

interface JoinsPanelProps {
  joins: ApprovedJoinItem[];
  tableColumnsMap: Record<string, string[]>;
  loading: boolean;
  onSaveJoin: (join: ApprovedJoinItem) => Promise<void>;
  onDeleteJoin: (id: string) => Promise<void>;
}

export const ApprovedJoinsPanel: React.FC<JoinsPanelProps> = ({
  joins,
  tableColumnsMap,
  loading,
  onSaveJoin,
  onDeleteJoin,
}) => {
  const [srcTable, setSrcTable] = useState<string | undefined>(undefined);
  const [srcCol, setSrcCol] = useState<string | undefined>(undefined);
  const [tgtTable, setTgtTable] = useState<string | undefined>(undefined);
  const [tgtCol, setTgtCol] = useState<string | undefined>(undefined);
  const [relType, setRelType] = useState("many_to_one");
  const [desc, setDesc] = useState("");
  const [saving, setSaving] = useState(false);

  const tableNames = Object.keys(tableColumnsMap).sort();

  const handleAddJoin = async () => {
    if (!srcTable || !srcCol || !tgtTable || !tgtCol) {
      toast.error("Please select source table/column and target table/column.");
      return;
    }
    setSaving(true);
    try {
      await onSaveJoin({
        source_table: srcTable,
        source_column: srcCol,
        target_table: tgtTable,
        target_column: tgtCol,
        relationship_type: relType,
        description: desc.trim() || `${srcTable}.${srcCol} = ${tgtTable}.${tgtCol}`,
        is_active: true,
        status: "approved",
        source: "user",
      });
      setSrcCol(undefined);
      setTgtCol(undefined);
      setDesc("");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="p-4 rounded-xl bg-white border border-slate-200 shadow-sm">
        <div className="text-sm font-bold text-slate-800 flex items-center gap-2 mb-1">
          <LinkOutlined className="text-teal-600" />
          <span>Approved Table Joins</span>
        </div>
        <div className="text-xs text-slate-500 mb-3">
          Only approved joins are given to the SQL LLM so it never invents an unverified join path.
        </div>

        <div className="grid grid-cols-1 md:grid-cols-12 gap-2 pt-2 border-t border-slate-100">
          <div className="md:col-span-2">
            <Select
              showSearch
              placeholder="Source table"
              value={srcTable}
              onChange={(v) => {
                setSrcTable(v);
                setSrcCol(undefined);
              }}
              options={tableNames.map((t) => ({ label: t, value: t }))}
              size="small"
              style={{ width: "100%" }}
            />
          </div>
          <div className="md:col-span-2">
            <Select
              showSearch
              placeholder="Source column"
              value={srcCol}
              onChange={setSrcCol}
              disabled={!srcTable}
              options={(srcTable ? tableColumnsMap[srcTable] || [] : []).map((c) => ({ label: c, value: c }))}
              size="small"
              style={{ width: "100%" }}
            />
          </div>
          <div className="md:col-span-2">
            <Select
              showSearch
              placeholder="Target table"
              value={tgtTable}
              onChange={(v) => {
                setTgtTable(v);
                setTgtCol(undefined);
              }}
              options={tableNames.map((t) => ({ label: t, value: t }))}
              size="small"
              style={{ width: "100%" }}
            />
          </div>
          <div className="md:col-span-2">
            <Select
              showSearch
              placeholder="Target column"
              value={tgtCol}
              onChange={setTgtCol}
              disabled={!tgtTable}
              options={(tgtTable ? tableColumnsMap[tgtTable] || [] : []).map((c) => ({ label: c, value: c }))}
              size="small"
              style={{ width: "100%" }}
            />
          </div>
          <div className="md:col-span-2">
            <Select
              value={relType}
              onChange={setRelType}
              size="small"
              style={{ width: "100%" }}
              options={[
                { label: "Many-to-One (N:1)", value: "many_to_one" },
                { label: "One-to-One (1:1)", value: "one_to_one" },
                { label: "One-to-Many (1:N)", value: "one_to_many" },
              ]}
            />
          </div>
          <div className="md:col-span-2">
            <Button
              type="primary"
              size="small"
              icon={<PlusOutlined />}
              loading={saving}
              onClick={handleAddJoin}
              style={{
                backgroundColor: "#0d9488",
                borderColor: "#0d9488",
                borderRadius: 6,
                fontWeight: 600,
                width: "100%",
              }}
            >
              Approve Join
            </Button>
          </div>
        </div>
      </div>

      <Table
        rowKey={(r) => r.id || `${r.source_table}.${r.source_column}->${r.target_table}.${r.target_column}`}
        loading={loading}
        dataSource={joins}
        pagination={{ pageSize: 12 }}
        locale={{ emptyText: <Empty description="No joins recorded yet." /> }}
        className="border border-slate-200 rounded-xl overflow-hidden bg-white shadow-sm"
        columns={[
          {
            title: "Join Path",
            key: "path",
            render: (_: any, r: ApprovedJoinItem) => (
              <div className="font-mono text-xs text-slate-800">
                <span className="font-bold text-teal-700">{r.source_table}</span>.{r.source_column}{" "}
                <span className="text-slate-400">=</span>{" "}
                <span className="font-bold text-sky-700">{r.target_table}</span>.{r.target_column}
              </div>
            ),
          },
          {
            title: "Cardinality",
            dataIndex: "relationship_type",
            key: "relationship_type",
            width: "16%",
            render: (v: string) => <Tag style={{ fontSize: 11 }}>{v}</Tag>,
          },
          {
            title: "Source",
            dataIndex: "source",
            key: "source",
            width: "14%",
            render: (v: string) => (
              <Tag color={v === "fk_discovered" ? "purple" : "cyan"} style={{ fontSize: 11 }}>
                {v === "fk_discovered" ? "FK Discovered" : "Admin"}
              </Tag>
            ),
          },
          {
            title: "Status",
            key: "status",
            width: "14%",
            render: (_: any, r: ApprovedJoinItem) => (
              <Tag
                color={r.status === "approved" && r.is_active ? "green" : "red"}
                style={{ cursor: "pointer", fontWeight: 600, fontSize: 11 }}
                onClick={() =>
                  onSaveJoin({
                    ...r,
                    status: r.status === "approved" ? "rejected" : "approved",
                    is_active: r.status !== "approved",
                  })
                }
              >
                {r.status === "approved" && r.is_active ? "Approved" : "Rejected"}
              </Tag>
            ),
          },
          {
            title: "Actions",
            key: "actions",
            width: "10%",
            render: (_: any, r: ApprovedJoinItem) =>
              r.id ? (
                <Popconfirm title="Remove this join?" onConfirm={() => onDeleteJoin(r.id!)}>
                  <Button size="small" type="text" danger icon={<DeleteOutlined />} />
                </Popconfirm>
              ) : (
                <Button
                  size="small"
                  type="link"
                  onClick={() => onSaveJoin({ ...r, status: "rejected", is_active: false })}
                >
                  Disable
                </Button>
              ),
          },
        ]}
      />
    </div>
  );
};

interface UnmatchedPanelProps {
  terms: UnmatchedTermItem[];
  tableColumnsMap: Record<string, string[]>;
  loading: boolean;
  onResolveTerm: (termId: string, tableName?: string, columnName?: string, action?: "map" | "ignore") => Promise<void>;
}

export const UnmatchedTermsPanel: React.FC<UnmatchedPanelProps> = ({
  terms,
  tableColumnsMap,
  loading,
  onResolveTerm,
}) => {
  const [selectedTargets, setSelectedTargets] = useState<Record<string, { table?: string; column?: string }>>({});
  const tableNames = Object.keys(tableColumnsMap).sort();

  return (
    <div className="space-y-4">
      <div className="p-4 rounded-xl bg-white border border-slate-200 shadow-sm">
        <div className="text-sm font-bold text-slate-800 flex items-center gap-2">
          <QuestionCircleOutlined className="text-amber-600" />
          <span>Unmatched Question Terms (Weekly Review Queue)</span>
        </div>
        <div className="text-xs text-slate-500 mt-0.5">
          Terms from user questions that did not match any column above threshold. Map them as synonyms so future questions resolve cleanly.
        </div>
      </div>

      <Table
        rowKey="id"
        loading={loading}
        dataSource={terms}
        pagination={{ pageSize: 10 }}
        locale={{ emptyText: <Empty description="No unmatched terms logged yet." /> }}
        className="border border-slate-200 rounded-xl overflow-hidden bg-white shadow-sm"
        columns={[
          {
            title: "User Term",
            dataIndex: "term",
            key: "term",
            width: "20%",
            render: (v: string, r: UnmatchedTermItem) => (
              <div>
                <Tag color="orange" style={{ fontWeight: 700, fontSize: 12 }}>
                  {v}
                </Tag>
                <div className="text-[11px] text-slate-400 mt-1">
                  Asked {r.occurrence_count} time(s)
                </div>
              </div>
            ),
          },
          {
            title: "Sample Question",
            dataIndex: "sample_question",
            key: "sample_question",
            width: "30%",
            render: (v: string) => <span className="text-xs text-slate-600">{v || "—"}</span>,
          },
          {
            title: "Map to Table & Column",
            key: "map",
            width: "36%",
            render: (_: any, r: UnmatchedTermItem) => {
              const sel = selectedTargets[r.id] || {};
              return (
                <Space size="small" className="w-full">
                  <Select
                    showSearch
                    placeholder="Table"
                    size="small"
                    style={{ width: 140 }}
                    value={sel.table}
                    onChange={(tbl) =>
                      setSelectedTargets((prev) => ({ ...prev, [r.id]: { table: tbl, column: undefined } }))
                    }
                    options={tableNames.map((t) => ({ label: t, value: t }))}
                  />
                  <Select
                    showSearch
                    placeholder="Column"
                    size="small"
                    style={{ width: 150 }}
                    disabled={!sel.table}
                    value={sel.column}
                    onChange={(col) =>
                      setSelectedTargets((prev) => ({ ...prev, [r.id]: { ...prev[r.id], column: col } }))
                    }
                    options={(sel.table ? tableColumnsMap[sel.table] || [] : []).map((c) => ({ label: c, value: c }))}
                  />
                </Space>
              );
            },
          },
          {
            title: "Actions",
            key: "actions",
            width: "14%",
            render: (_: any, r: UnmatchedTermItem) => {
              const sel = selectedTargets[r.id] || {};
              return (
                <Space size="small">
                  <Button
                    size="small"
                    type="primary"
                    icon={<SaveOutlined />}
                    disabled={!sel.table || !sel.column}
                    style={{ backgroundColor: "#0d9488", borderColor: "#0d9488", borderRadius: 6 }}
                    onClick={() => onResolveTerm(r.id, sel.table, sel.column, "map")}
                  >
                    Map
                  </Button>
                  <Button size="small" type="text" danger onClick={() => onResolveTerm(r.id, undefined, undefined, "ignore")}>
                    Ignore
                  </Button>
                </Space>
              );
            },
          },
        ]}
      />
    </div>
  );
};
