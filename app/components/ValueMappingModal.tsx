"use client";

import React, { useState, useEffect } from "react";
import {
  Modal,
  Button,
  Input,
  InputNumber,
  Select,
  Tag,
  Table,
  Spin,
  Empty,
  Space,
} from "antd";
import {
  PlusOutlined,
  SaveOutlined,
  SyncOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { toast } from "react-hot-toast";
import { API_BASE_URL } from "../config/config";

interface ValueEntry {
  id?: string;
  raw_value: string;
  meaning?: string | null;
  synonyms: string[];
  frequency_count: number;
  is_new: boolean;
  status: string;
}

interface ValueMappingModalProps {
  open: boolean;
  onClose: () => void;
  kbId: string;
  tableName: string;
  columnName: string;
  businessName?: string | null;
  getAuthHeaders: () => Record<string, string>;
}

export const ValueMappingModal: React.FC<ValueMappingModalProps> = ({
  open,
  onClose,
  kbId,
  tableName,
  columnName,
  businessName,
  getAuthHeaders,
}) => {
  const [loading, setLoading] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [drafting, setDrafting] = useState(false);
  const [saving, setSaving] = useState(false);

  const [matchingMethod, setMatchingMethod] = useState<string>("value_index");
  const [autoApplyPct, setAutoApplyPct] = useState<number>(85);
  const [askMinPct, setAskMinPct] = useState<number>(50);
  const [distinctCount, setDistinctCount] = useState<number>(0);
  const [values, setValues] = useState<ValueEntry[]>([]);
  const [newSynInput, setNewSynInput] = useState<Record<string, string>>({});

  const fetchValues = async () => {
    if (!kbId || !tableName || !columnName) return;
    setLoading(true);
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${kbId}/value-mappings?table_name=${encodeURIComponent(
          tableName
        )}&column_name=${encodeURIComponent(columnName)}`,
        { headers: getAuthHeaders() }
      );
      if (res.ok) {
        const json = await res.json();
        setMatchingMethod(json.value_matching_method || "value_index");
        setAutoApplyPct(Math.round((json.auto_apply_threshold ?? 0.85) * 100));
        setAskMinPct(Math.round((json.ask_user_min_threshold ?? 0.50) * 100));
        setDistinctCount(json.distinct_count ?? (json.values || []).length);
        setValues(json.values || []);
      }
    } catch (e) {
      toast.error("Failed to load value mappings.");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      fetchValues();
    }
  }, [open, kbId, tableName, columnName]);

  const handleSync = async () => {
    setSyncing(true);
    try {
      const res = await fetch(
        `${API_BASE_URL}/database-knowledgebases/${kbId}/value-mappings/sync?table_name=${encodeURIComponent(
          tableName
        )}&column_name=${encodeURIComponent(columnName)}`,
        { method: "POST", headers: getAuthHeaders() }
      );
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "Sync failed");
      toast.success(`Synced ${json.values_synced || 0} values (${json.new_values_flagged || 0} new)!`);
      await fetchValues();
    } catch (e: any) {
      toast.error(e.message || "Failed to sync values.");
    } finally {
      setSyncing(false);
    }
  };

  const handleDraft = async () => {
    setDrafting(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/value-mappings/draft`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({ table_name: tableName, column_name: columnName }),
      });
      const json = await res.json();
      if (!res.ok) throw new Error(json.detail || "Draft failed");
      setValues(json.values || []);
      const draftedCount = typeof json.drafted_count === "number" ? json.drafted_count : (json.values || []).length;
      if (draftedCount > 0) {
        toast.success(`Drafted meanings & synonyms for ${draftedCount} value(s)!`);
      } else {
        toast("All values are already verified or no unverified values found to draft.");
      }
    } catch (e: any) {
      toast.error(e.message || "Failed to draft meanings.");
    } finally {
      setDrafting(false);
    }
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      const res = await fetch(`${API_BASE_URL}/database-knowledgebases/${kbId}/value-mappings`, {
        method: "POST",
        headers: getAuthHeaders(),
        body: JSON.stringify({
          table_name: tableName,
          column_name: columnName,
          value_matching_method: matchingMethod,
          auto_apply_threshold: autoApplyPct / 100,
          ask_user_min_threshold: askMinPct / 100,
          values: values.map((v) => ({
            raw_value: v.raw_value,
            meaning: v.meaning,
            synonyms: v.synonyms,
            status: v.meaning ? "verified" : v.status,
          })),
        }),
      });
      if (!res.ok) throw new Error("Save failed");
      toast.success(`Saved value mappings for ${tableName}.${columnName}!`);
      await fetchValues();
    } catch (e: any) {
      toast.error(e.message || "Failed to save value mappings.");
    } finally {
      setSaving(false);
    }
  };

  const updateValueRow = (rawValue: string, patch: Partial<ValueEntry>) => {
    setValues((prev) => prev.map((v) => (v.raw_value === rawValue ? { ...v, ...patch } : v)));
  };

  const addSynonym = (rawValue: string) => {
    const txt = (newSynInput[rawValue] || "").trim();
    if (!txt) return;
    setValues((prev) =>
      prev.map((v) =>
        v.raw_value === rawValue && !v.synonyms.includes(txt)
          ? { ...v, synonyms: [...v.synonyms, txt], is_new: false }
          : v
      )
    );
    setNewSynInput((prev) => ({ ...prev, [rawValue]: "" }));
  };

  return (
    <Modal
      open={open}
      onCancel={onClose}
      footer={null}
      width="min(1120px, 95vw)"
      title={
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pr-6">
          <div>
            <div className="text-base font-bold text-slate-800">Value mapping</div>
            <div className="text-xs text-slate-500 font-normal">
              <span className="font-mono font-semibold">{tableName}.{columnName}</span>
              {businessName ? ` · ${businessName}` : ""} · {distinctCount} distinct values
            </div>
          </div>
          <Space size="small">
            <Button size="small" icon={<SyncOutlined spin={syncing} />} loading={syncing} onClick={handleSync}>
              Refresh Index
            </Button>
            <Button size="small" icon={<ThunderboltOutlined />} loading={drafting} onClick={handleDraft}>
              Draft with AI
            </Button>
            <Button
              size="small"
              type="primary"
              icon={<SaveOutlined />}
              loading={saving}
              onClick={handleSave}
              style={{ backgroundColor: "#0d9488", borderColor: "#0d9488" }}
            >
              Save
            </Button>
          </Space>
        </div>
      }
    >
      <div className="space-y-4 pt-2">
        {/* Screen 2 Top 3 Config Cards */}
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <div className="p-3 rounded-xl bg-slate-50 border border-slate-200">
            <div className="text-[11px] text-slate-500 mb-1">Matching method</div>
            <Select
              size="small"
              value={matchingMethod}
              onChange={setMatchingMethod}
              style={{ width: "100%", fontWeight: 700 }}
              options={[
                { label: "Value index", value: "value_index" },
                { label: "Code mapping", value: "code_mapping" },
                { label: "Live fuzzy lookup", value: "live_lookup" },
                { label: "Identifier (normalized)", value: "identifier" },
              ]}
            />
          </div>
          <div className="p-3 rounded-xl bg-slate-50 border border-slate-200">
            <div className="text-[11px] text-slate-500 mb-1">Auto-apply above</div>
            <div className="flex items-center gap-1.5">
              <InputNumber
                size="small"
                min={50}
                max={100}
                value={autoApplyPct}
                onChange={(v) => setAutoApplyPct(Number(v || 85))}
                style={{ width: 80, fontWeight: 700 }}
              />
              <span className="text-sm font-bold text-slate-700">%</span>
            </div>
          </div>
          <div className="p-3 rounded-xl bg-slate-50 border border-slate-200">
            <div className="text-[11px] text-slate-500 mb-1">Ask user between</div>
            <div className="flex items-center gap-1.5 text-sm font-bold text-slate-700">
              <InputNumber
                size="small"
                min={10}
                max={autoApplyPct}
                value={askMinPct}
                onChange={(v) => setAskMinPct(Number(v || 50))}
                style={{ width: 70, fontWeight: 700 }}
              />
              <span>% and {autoApplyPct}%</span>
            </div>
          </div>
        </div>

        {loading ? (
          <div className="py-12 text-center">
            <Spin />
          </div>
        ) : (
          <Table
            size="small"
            tableLayout="fixed"
            rowKey="raw_value"
            dataSource={values}
            pagination={{ pageSize: 10, showSizeChanger: true }}
            locale={{
              emptyText: (
                <Empty description="No indexed values yet. Click 'Refresh Index' to load distinct values from the database." />
              ),
            }}
            columns={[
              {
                title: "Stored",
                dataIndex: "raw_value",
                key: "raw_value",
                width: "26%",
                render: (v: string) => (
                  <div
                    title={v}
                    className="font-mono text-xs font-semibold bg-slate-100 px-2 py-1 rounded border border-slate-200 break-all line-clamp-2"
                  >
                    {v}
                  </div>
                ),
              },
              {
                title: "Meaning",
                key: "meaning",
                width: "24%",
                render: (_: any, r: ValueEntry) => (
                  <Input
                    size="small"
                    placeholder="Describe this value"
                    value={r.meaning ?? ""}
                    onChange={(e) => updateValueRow(r.raw_value, { meaning: e.target.value, is_new: false })}
                    style={{ borderRadius: 6, fontSize: 12, width: "100%" }}
                  />
                ),
              },
              {
                title: "Users say",
                key: "synonyms",
                width: "38%",
                render: (_: any, r: ValueEntry) => (
                  <div className="flex flex-col gap-1">
                    <div className="flex flex-wrap gap-1 items-center">
                      {r.synonyms.map((s, idx) => (
                        <Tag
                          key={idx}
                          closable
                          onClose={(e) => {
                            e.preventDefault();
                            updateValueRow(r.raw_value, {
                              synonyms: r.synonyms.filter((x) => x !== s),
                            });
                          }}
                          style={{ margin: 0, borderRadius: 6, fontSize: 11 }}
                        >
                          {s}
                        </Tag>
                      ))}
                      {r.is_new && (
                        <span className="text-[11px] font-semibold text-amber-700">
                          New value found in last sync
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-1">
                      <Input
                        size="small"
                        placeholder="Add synonym..."
                        value={newSynInput[r.raw_value] || ""}
                        onChange={(e) => setNewSynInput((p) => ({ ...p, [r.raw_value]: e.target.value }))}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            addSynonym(r.raw_value);
                          }
                        }}
                        style={{ width: 150, fontSize: 11, borderRadius: 6 }}
                      />
                      <Button size="small" icon={<PlusOutlined />} onClick={() => addSynonym(r.raw_value)} />
                    </div>
                  </div>
                ),
              },
              {
                title: "Rows",
                dataIndex: "frequency_count",
                key: "frequency_count",
                width: "12%",
                align: "right" as const,
                render: (cnt: number) => (
                  <span className="text-xs text-slate-600 font-mono">
                    {(cnt || 0).toLocaleString()}
                  </span>
                ),
              },
            ]}
          />
        )}
      </div>
    </Modal>
  );
};
