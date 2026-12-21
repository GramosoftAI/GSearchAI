"use client";

import React, { useMemo, useState } from "react";
import { Alert, Button, Card, Col, Empty, Row, Space, Statistic, Tag, Tooltip, Typography } from "antd";
import { BarChartOutlined, InfoCircleOutlined, TagOutlined, LineChartOutlined } from "@ant-design/icons";
import {
  CHART_TYPE_LABELS,
  ChartType,
  KPIMetric,
  VisualizationResponse,
} from "../types/visualization";
import { EChartsRenderer } from "./EChartsRenderer";

const { Text, Title } = Typography;

export interface DatabaseChartViewProps {
  visualization: VisualizationResponse | null;
  switching?: boolean;
  pendingChartType?: ChartType | null;
  switchError?: string | null;
  onDismissSwitchError?: () => void;
  onSwitchChartType?: (chartType: ChartType) => void;
}

function formatKpiValue(value: unknown): string | number {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "number") return value;
  if (typeof value === "string") {
    const num = Number(value);
    if (!Number.isNaN(num) && value.trim() !== "") {
      return Number.isInteger(num) ? num : Number(num.toFixed(2));
    }
    return value;
  }
  return String(value);
}

const MIXED_UNIT_PCT_RE = /(?:pct|percent|ratio|rate|share|margin)/i;
const MIXED_UNIT_COUNT_RE = /(?:^|_)(?:count|cnt|num|total_rows|rows|qty|quantity)(?:_|$)/i;

function toFiniteNumber(val: unknown): number | null {
  if (typeof val === "number" && Number.isFinite(val)) return val;
  if (typeof val === "string" && val.trim() !== "") {
    const n = Number(val);
    if (Number.isFinite(n)) return n;
  }
  return null;
}

function getComparableNumericMetrics(metrics: KPIMetric[]): { label: string; value: number }[] | null {
  if (!metrics || metrics.length < 2 || metrics.length > 6) return null;
  const parsed: { label: string; value: number; isPct: boolean; isCount: boolean }[] = [];
  for (const m of metrics) {
    const num = toFiniteNumber(m.value);
    if (num === null) return null;
    const raw = `${m.column_name} ${m.display_label}`;
    parsed.push({
      label: m.display_label || m.column_name,
      value: num,
      isPct: MIXED_UNIT_PCT_RE.test(raw),
      isCount: MIXED_UNIT_COUNT_RE.test(m.column_name),
    });
  }
  const hasPctMix = parsed.some((p) => p.isPct) && !parsed.every((p) => p.isPct);
  const hasCountMix = parsed.some((p) => p.isCount) && !parsed.every((p) => p.isCount);
  if (hasPctMix || hasCountMix) return null;

  const nonZeroAbs = parsed.map((p) => Math.abs(p.value)).filter((v) => v > 0);
  if (nonZeroAbs.length >= 2) {
    const ratio = Math.max(...nonZeroAbs) / Math.min(...nonZeroAbs);
    if (ratio > 500) return null;
  }
  return parsed.map(({ label, value }) => ({ label, value }));
}

interface ComparisonDeltaSummary {
  leftLabel: string;
  leftValue: number;
  rightLabel: string;
  rightValue: number;
  diff: number;
  pct: number | null;
}

function extractChartComparisonSummary(option: Record<string, unknown> | null | undefined): ComparisonDeltaSummary | null {
  if (!option || typeof option !== "object") return null;
  const series = Array.isArray(option.series) ? (option.series as Record<string, unknown>[]) : [];
  if (series.length === 0) return null;

  // Case 1: Single series with 2 categories (e.g. 045AIR vs 016NFR)
  if (series.length === 1) {
    const s = series[0];
    const data = Array.isArray(s.data) ? s.data : [];
    if (data.length !== 2) return null;

    let lLabel = "";
    let rLabel = "";
    let lVal: number | null = null;
    let rVal: number | null = null;

    if (s.type === "pie") {
      const d0 = data[0] as Record<string, unknown>;
      const d1 = data[1] as Record<string, unknown>;
      lLabel = String(d0?.name ?? "Item 1");
      rLabel = String(d1?.name ?? "Item 2");
      lVal = toFiniteNumber(d0?.value);
      rVal = toFiniteNumber(d1?.value);
    } else if (s.type === "bar" || s.type === "line") {
      const xAxis = option.xAxis && typeof option.xAxis === "object" ? (option.xAxis as Record<string, unknown>) : undefined;
      const yAxis = option.yAxis && typeof option.yAxis === "object" ? (option.yAxis as Record<string, unknown>) : undefined;
      const cats = Array.isArray(xAxis?.data) ? xAxis.data : Array.isArray(yAxis?.data) ? yAxis.data : [];
      if (cats.length !== 2) return null;
      lLabel = String(cats[0] ?? "Item 1");
      rLabel = String(cats[1] ?? "Item 2");
      lVal = toFiniteNumber(data[0]);
      rVal = toFiniteNumber(data[1]);
    }
    if (lVal === null || rVal === null) return null;
    const diff = lVal - rVal;
    const pct = rVal !== 0 ? (diff / Math.abs(rVal)) * 100 : null;
    return { leftLabel: lLabel, leftValue: lVal, rightLabel: rLabel, rightValue: rVal, diff, pct };
  }

  // Case 2: 2 comparable Cartesian series (e.g. Sales vs Target, Branch A vs Branch B)
  if (series.length === 2 && series.every((s) => s?.type === "bar" || s?.type === "line")) {
    const sumSeries = (s: Record<string, unknown>): number | null => {
      const data = Array.isArray(s.data) ? s.data : [];
      let total = 0;
      let count = 0;
      for (const d of data) {
        const n = toFiniteNumber(d);
        if (n !== null) {
          total += n;
          count += 1;
        }
      }
      return count > 0 ? total : null;
    };
    const lVal = sumSeries(series[0]);
    const rVal = sumSeries(series[1]);
    if (lVal === null || rVal === null) return null;
    const lLabel = String(series[0].name ?? "Series 1");
    const rLabel = String(series[1].name ?? "Series 2");
    const diff = lVal - rVal;
    const pct = rVal !== 0 ? (diff / Math.abs(rVal)) * 100 : null;
    return { leftLabel: `${lLabel} (Total)`, leftValue: lVal, rightLabel: `${rLabel} (Total)`, rightValue: rVal, diff, pct };
  }

  return null;
}

export const DatabaseChartView: React.FC<DatabaseChartViewProps> = ({
  visualization,
  switching = false,
  pendingChartType = null,
  switchError = null,
  onDismissSwitchError,
  onSwitchChartType,
}) => {
  const [showValues, setShowValues] = useState<boolean>(false);
  const [showAverageLine, setShowAverageLine] = useState<boolean>(false);

  const comparisonSummary = useMemo(
    () => extractChartComparisonSummary(visualization?.echarts_option),
    [visualization?.echarts_option]
  );

  const comparableKpis = useMemo(
    () =>
      visualization?.visualization_kind === "KPI"
        ? getComparableNumericMetrics(visualization.kpi_metrics || [])
        : null,
    [visualization]
  );

  const kpiComparisonOption = useMemo(() => {
    if (!comparableKpis || comparableKpis.length < 2) return null;
    return {
      title: {
        text: `${visualization?.chart_title || "Metric"} Comparison`,
        left: "center",
      },
      tooltip: { trigger: "axis", confine: true },
      grid: { left: "6%", right: "4%", top: 56, bottom: 36, containLabel: true },
      xAxis: {
        type: "category",
        data: comparableKpis.map((m) => m.label),
      },
      yAxis: {
        type: "value",
      },
      series: [
        {
          name: "Value",
          type: "bar",
          data: comparableKpis.map((m) => m.value),
        },
      ],
    };
  }, [comparableKpis, visualization?.chart_title]);
  if (!visualization) {
    return (
      <div className="py-10">
        <Empty description="No visualization available for this query." />
      </div>
    );
  }

  if (visualization.status === "error") {
    return (
      <Alert
        type="error"
        showIcon
        title="Visualization Unavailable"
        description={
          visualization.fallback_reason ||
          "Could not generate a chart for this query result. Tabular results remain available."
        }
      />
    );
  }

  if (visualization.status === "empty" || visualization.visualization_kind === "NONE") {
    return (
      <div className="py-10">
        <Empty description="No chart or KPI visualization applies to this result set." />
      </div>
    );
  }

  if (visualization.visualization_kind === "KPI") {
    const metrics: KPIMetric[] = visualization.kpi_metrics || [];
    if (metrics.length === 0) {
      return (
        <div className="py-10">
          <Empty description="No KPI metrics available." />
        </div>
      );
    }

    return (
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <Title level={5} style={{ margin: 0, color: "var(--app-text)" }}>
              {visualization.chart_title || visualization.primary_kpi_label || "KPI Summary"}
            </Title>
            {visualization.chart_subtitle && (
              <Text type="secondary" className="text-xs">
                {visualization.chart_subtitle}
              </Text>
            )}
          </div>
          <Tag color="teal" style={{ borderRadius: 6 }}>
            KPI Summary
          </Tag>
        </div>

        {visualization.warnings && visualization.warnings.length > 0 && (
          <Alert
            type="warning"
            showIcon
            title="Visualization Notices"
            description={
              <ul className="list-disc pl-4 text-xs mt-1">
                {visualization.warnings.map((w, idx) => (
                  <li key={idx}>{w}</li>
                ))}
              </ul>
            }
          />
        )}

        <Row gutter={[16, 16]}>
          {metrics.map((metric) => (
            <Col xs={24} sm={12} md={metrics.length === 1 ? 12 : 8} key={metric.column_name}>
              <Card
                size="small"
                style={{
                  background: "var(--app-surface-muted)",
                  borderColor: "var(--app-border)",
                  borderRadius: 12,
                }}
              >
                <Statistic
                  title={
                    <span className="text-xs font-semibold text-[var(--app-text-muted)]">
                      {metric.display_label}
                    </span>
                  }
                  value={formatKpiValue(metric.value)}
                  valueStyle={{
                    color: "var(--app-primary)",
                    fontWeight: 700,
                    fontSize: 26,
                  }}
                />
                <div className="mt-2 flex items-center justify-between text-[11px] text-[var(--app-text-soft)]">
                  <span className="font-mono">{metric.column_name}</span>
                  <Tag style={{ margin: 0, fontSize: 10 }}>{metric.physical_type}</Tag>
                </div>
              </Card>
            </Col>
          ))}
        </Row>

        {kpiComparisonOption && (
          <div className="w-full rounded-xl border border-[var(--app-border)] bg-[var(--app-surface)] p-3 md:p-4">
            <EChartsRenderer
              option={kpiComparisonOption}
              height={320}
              showValues
            />
          </div>
        )}
      </div>
    );
  }

  // CHART visualization
  const activeType = visualization.recommended_chart_type;
  const isCartesianChart = Boolean(
    activeType && !["PIE", "DONUT", "SCATTER"].includes(activeType)
  );
  const allChartTypes: ChartType[] = Array.from(
    new Set(
      [
        ...(activeType ? [activeType] : []),
        ...(visualization.alternatives || []),
      ].filter(Boolean) as ChartType[]
    )
  );
  const canSwitchOnBackend = Boolean(visualization.visualization_result_id);

  return (
    <div className="space-y-4">
      {/* Header & Chart Type Switcher */}
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3 pb-3 border-b border-[var(--app-border)]">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <BarChartOutlined style={{ color: "var(--app-primary)", fontSize: 16 }} />
            <Title level={5} style={{ margin: 0, color: "var(--app-text)" }}>
              {visualization.chart_title || "Query Visualization"}
            </Title>
            {activeType && (
              <Tag color="cyan" style={{ margin: 0, borderRadius: 6, fontWeight: 600 }}>
                {CHART_TYPE_LABELS[activeType] || activeType}
              </Tag>
            )}
            {visualization.used_fallback && (
              <Tooltip
                title={
                  visualization.fallback_reason ||
                  "Deterministic presentation labels used."
                }
              >
                <Tag icon={<InfoCircleOutlined />} color="default" style={{ margin: 0, borderRadius: 6 }}>
                  Auto-styled
                </Tag>
              </Tooltip>
            )}
          </div>
          {visualization.chart_subtitle && (
            <Text className="text-xs block mt-1" style={{ color: "var(--app-text-soft)" }}>
              {visualization.chart_subtitle}
            </Text>
          )}
        </div>

        {(allChartTypes.length > 1 && onSwitchChartType) || isCartesianChart ? (
          <div className="flex flex-wrap items-center gap-2">
            {isCartesianChart && (
              <Space size={[6, 6]} wrap>
                <Button
                  size="small"
                  type={showValues ? "primary" : "default"}
                  icon={<TagOutlined />}
                  onClick={() => setShowValues((v) => !v)}
                  style={{ borderRadius: 6 }}
                >
                  Labels
                </Button>
                <Button
                  size="small"
                  type={showAverageLine ? "primary" : "default"}
                  icon={<LineChartOutlined />}
                  onClick={() => setShowAverageLine((v) => !v)}
                  style={{ borderRadius: 6 }}
                >
                  Avg Line
                </Button>
              </Space>
            )}
            {allChartTypes.length > 1 && onSwitchChartType && (
              <div className="flex flex-wrap items-center gap-1.5">
                <Text className="text-xs mr-1" style={{ color: "var(--app-text-soft)" }}>
                  Chart Type:
                </Text>
                <Space size={[6, 6]} wrap>
                  {allChartTypes.map((ct) => {
                    const isSelected = ct === activeType;
                    const buttonDisabled = switching || (!isSelected && !canSwitchOnBackend);
                    const btn = (
                      <Button
                        key={ct}
                        size="small"
                        type={isSelected ? "primary" : "default"}
                        disabled={buttonDisabled}
                        loading={switching && pendingChartType === ct}
                        onClick={() => {
                          if (!isSelected && !switching && canSwitchOnBackend) {
                            onSwitchChartType(ct);
                          }
                        }}
                        style={
                          isSelected
                            ? {
                                backgroundColor: "var(--app-primary)",
                                borderColor: "var(--app-primary)",
                                borderRadius: 6,
                                fontWeight: 600,
                              }
                            : { borderRadius: 6 }
                        }
                      >
                        {CHART_TYPE_LABELS[ct] || ct}
                      </Button>
                    );

                    if (!isSelected && !canSwitchOnBackend) {
                      return (
                        <Tooltip
                          key={ct}
                          title="Chart switching session expired or unavailable; re-run query to enable switching."
                        >
                          <span>{btn}</span>
                        </Tooltip>
                      );
                    }
                    return btn;
                  })}
                </Space>
              </div>
            )}
          </div>
        ) : null}
      </div>

      {comparisonSummary && (
        <div
          className="grid grid-cols-1 sm:grid-cols-3 gap-2.5 rounded-xl border border-[var(--app-border)] bg-[var(--app-surface-muted)] p-3"
        >
          <div>
            <Text className="text-[11px] uppercase tracking-wide block" style={{ color: "var(--app-text-soft)" }}>
              {comparisonSummary.leftLabel}
            </Text>
            <Text className="text-sm font-bold" style={{ color: "var(--app-text)" }}>
              {comparisonSummary.leftValue.toLocaleString(undefined, { maximumFractionDigits: 2 })}
            </Text>
          </div>
          <div>
            <Text className="text-[11px] uppercase tracking-wide block" style={{ color: "var(--app-text-soft)" }}>
              {comparisonSummary.rightLabel}
            </Text>
            <Text className="text-sm font-bold" style={{ color: "var(--app-text)" }}>
              {comparisonSummary.rightValue.toLocaleString(undefined, { maximumFractionDigits: 2 })}
            </Text>
          </div>
          <div>
            <Text className="text-[11px] uppercase tracking-wide block" style={{ color: "var(--app-text-soft)" }}>
              Difference
            </Text>
            <Text
              className="text-sm font-bold"
              style={{ color: comparisonSummary.diff >= 0 ? "#059669" : "#e11d48" }}
            >
              {comparisonSummary.diff >= 0 ? "+" : ""}
              {comparisonSummary.diff.toLocaleString(undefined, { maximumFractionDigits: 2 })}
              {comparisonSummary.pct !== null
                ? ` (${comparisonSummary.diff >= 0 ? "+" : ""}${comparisonSummary.pct.toFixed(1)}%)`
                : ""}
            </Text>
          </div>
        </div>
      )}

      {switchError && (
        <Alert
          type="warning"
          showIcon
          closable
          onClose={onDismissSwitchError}
          title="Chart Switch Notice"
          description={switchError}
        />
      )}

      {visualization.warnings && visualization.warnings.length > 0 && (
        <Alert
          type="info"
          showIcon
          title="Visualization Notices"
          description={
            <ul className="list-disc pl-4 text-xs mt-1">
              {visualization.warnings.map((w, idx) => (
                <li key={idx}>{w}</li>
              ))}
            </ul>
          }
        />
      )}

      <div
        className="w-full rounded-xl border border-[var(--app-border)] bg-[var(--app-surface)] p-3 md:p-4"
      >
        <EChartsRenderer
          option={visualization.echarts_option}
          loading={switching}
          height={420}
          showValues={isCartesianChart ? showValues : false}
          showAverageLine={isCartesianChart ? showAverageLine : false}
        />
      </div>
    </div>
  );
};
