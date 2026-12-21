"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import * as echarts from "echarts";
import { Alert, Empty, Spin } from "antd";

export interface EChartsRendererProps {
  option: Record<string, unknown> | null | undefined;
  loading?: boolean;
  height?: number | string;
  className?: string;
  showValues?: boolean;
  showAverageLine?: boolean;
}

function escapeHtml(value: unknown): string {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatExactNumber(val: number): string {
  return val.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function formatCompactNumber(val: number): string {
  const abs = Math.abs(val);
  if (abs >= 1_000_000_000) return `${(val / 1_000_000_000).toFixed(2)}B`;
  if (abs >= 1_000_000) return `${(val / 1_000_000).toFixed(2)}M`;
  if (abs >= 1_000) return `${(val / 1_000).toFixed(1)}K`;
  return Number.isInteger(val) ? String(val) : val.toFixed(2);
}

function extractNumericDatum(rawValue: unknown): number | null {
  if (typeof rawValue === "number" && Number.isFinite(rawValue)) return rawValue;
  if (Array.isArray(rawValue) && rawValue.length > 1 && typeof rawValue[1] === "number" && Number.isFinite(rawValue[1])) {
    return rawValue[1];
  }
  if (rawValue && typeof rawValue === "object" && "value" in rawValue) {
    const inner = (rawValue as { value?: unknown }).value;
    if (typeof inner === "number" && Number.isFinite(inner)) return inner;
  }
  return null;
}

function detectDarkTheme(): boolean {
  if (typeof document === "undefined") return false;
  const root = document.documentElement;
  return (
    root.getAttribute("data-theme") === "dark" ||
    root.classList.contains("dark") ||
    document.body?.classList.contains("dark")
  );
}

const EChartsRendererComponent: React.FC<EChartsRendererProps> = ({
  option,
  loading = false,
  height = 420,
  className = "",
  showValues = false,
  showAverageLine = false,
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartInstanceRef = useRef<echarts.ECharts | null>(null);
  const [isDark, setIsDark] = useState<boolean>(false);
  const [renderError, setRenderError] = useState<string | null>(null);

  // Sync with application light/dark theme (:root[data-theme="dark"] or .dark)
  useEffect(() => {
    if (typeof document === "undefined") return;
    const rafId = requestAnimationFrame(() => {
      setIsDark(detectDarkTheme());
    });

    const observer = new MutationObserver(() => {
      setIsDark(detectDarkTheme());
    });
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme", "class"],
    });
    return () => {
      cancelAnimationFrame(rafId);
      observer.disconnect();
    };
  }, []);

  const themedOption = useMemo(() => {
    if (!option || typeof option !== "object") return null;
    const baseColor = isDark ? "#e2e8f0" : "#1e293b";
    const subColor = isDark ? "#94a3b8" : "#64748b";
    const splitLineColor = isDark ? "rgba(148, 163, 184, 0.16)" : "rgba(148, 163, 184, 0.25)";

    const existingTitle =
      option.title && typeof option.title === "object"
        ? (option.title as Record<string, unknown>)
        : undefined;
    const existingLegend =
      option.legend && typeof option.legend === "object"
        ? (option.legend as Record<string, unknown>)
        : undefined;

    const applyAxisStyle = (axis: unknown): unknown => {
      if (!axis || typeof axis !== "object") return axis;
      const axisObj = axis as Record<string, unknown>;
      return {
        ...axisObj,
        axisLabel: {
          color: subColor,
          ...(axisObj.axisLabel && typeof axisObj.axisLabel === "object"
            ? (axisObj.axisLabel as Record<string, unknown>)
            : {}),
        },
        nameTextStyle: {
          color: subColor,
          ...(axisObj.nameTextStyle && typeof axisObj.nameTextStyle === "object"
            ? (axisObj.nameTextStyle as Record<string, unknown>)
            : {}),
        },
        splitLine:
          axisObj.type === "value"
            ? {
                lineStyle: { color: splitLineColor },
                ...(axisObj.splitLine && typeof axisObj.splitLine === "object"
                  ? (axisObj.splitLine as Record<string, unknown>)
                  : {}),
              }
            : axisObj.splitLine,
      };
    };

    const existingSeries = Array.isArray(option.series)
      ? (option.series as Record<string, unknown>[])
      : [];
    const isCartesian =
      Boolean(option.xAxis || option.yAxis) &&
      existingSeries.length > 0 &&
      existingSeries.every((s) => s?.type === "bar" || s?.type === "line");

    const xAxisObj =
      option.xAxis && typeof option.xAxis === "object"
        ? (option.xAxis as Record<string, unknown>)
        : undefined;
    const yAxisObj =
      option.yAxis && typeof option.yAxis === "object"
        ? (option.yAxis as Record<string, unknown>)
        : undefined;
    const isHorizontalBar = yAxisObj?.type === "category" && xAxisObj?.type === "value";
    const categoryCount = Array.isArray(xAxisObj?.data)
      ? xAxisObj.data.length
      : Array.isArray(yAxisObj?.data)
        ? yAxisObj.data.length
        : 0;
    const useSliderZoom = isCartesian && categoryCount > 10;

    const existingGrid =
      option.grid && typeof option.grid === "object"
        ? (option.grid as Record<string, unknown>)
        : undefined;

    const existingTooltip =
      option.tooltip && typeof option.tooltip === "object"
        ? (option.tooltip as Record<string, unknown>)
        : undefined;

    const enhancedTooltip =
      isCartesian && existingTooltip?.trigger === "axis"
        ? {
            ...existingTooltip,
            axisPointer: { type: "shadow" },
            formatter: (params: unknown) => {
              const items = Array.isArray(params) ? params : [params];
              if (items.length === 0) return "";
              const first = items[0] as Record<string, unknown>;
              const axisHeader = escapeHtml(first?.axisValueLabel ?? first?.name ?? "");
              const lines = [`<div style="font-weight:700;margin-bottom:4px;">${axisHeader}</div>`];
              const numericEntries: { name: string; val: number }[] = [];

              for (const item of items) {
                const it = item as Record<string, unknown>;
                const marker = typeof it.marker === "string" ? it.marker : "";
                const sName = escapeHtml(it.seriesName ?? "");
                const num = extractNumericDatum(it.value);
                const valStr = num !== null ? formatExactNumber(num) : "—";
                if (num !== null) {
                  numericEntries.push({ name: String(it.seriesName ?? ""), val: num });
                }
                lines.push(
                  `<div style="display:flex;justify-content:space-between;gap:14px;">` +
                    `<span>${marker}${sName}</span>` +
                    `<span style="font-weight:600;">${valStr}</span>` +
                    `</div>`
                );
              }

              if (numericEntries.length === 2) {
                const diff = numericEntries[0].val - numericEntries[1].val;
                const base = numericEntries[1].val;
                const sign = diff >= 0 ? "+" : "";
                const pctStr =
                  base !== 0 ? ` (${sign}${((diff / Math.abs(base)) * 100).toFixed(1)}%)` : "";
                const diffColor = diff >= 0 ? "#10b981" : "#f43f5e";
                lines.push(
                  `<div style="margin-top:6px;padding-top:5px;border-top:1px solid rgba(148,163,184,0.3);display:flex;justify-content:space-between;gap:14px;">` +
                    `<span style="color:#64748b;">Difference</span>` +
                    `<span style="font-weight:700;color:${diffColor};">${sign}${formatExactNumber(diff)}${pctStr}</span>` +
                    `</div>`
                );
              }
              return lines.join("");
            },
          }
        : existingTooltip;

    const enhancedSeries =
      isCartesian && existingSeries.length > 0
        ? existingSeries.map((s, idx) => {
            const next: Record<string, unknown> = { ...s };
            if (showValues) {
              next.label = {
                show: true,
                position: isHorizontalBar ? "right" : "top",
                color: baseColor,
                fontSize: 11,
                formatter: (p: { value?: unknown }) => {
                  const n = extractNumericDatum(p?.value);
                  return n !== null ? formatCompactNumber(n) : "";
                },
                ...(s.label && typeof s.label === "object"
                  ? (s.label as Record<string, unknown>)
                  : {}),
              };
            }
            if (showAverageLine && idx === 0) {
              next.markLine = {
                silent: true,
                symbol: ["none", "none"],
                lineStyle: { type: "dashed", color: "#f59e0b", width: 1.5 },
                label: {
                  color: "#d97706",
                  fontWeight: 600,
                  formatter: (p: { value?: unknown }) => {
                    const n = typeof p?.value === "number" ? p.value : Number(p?.value);
                    return Number.isFinite(n) ? `Avg: ${formatCompactNumber(n)}` : "Avg";
                  },
                },
                data: [{ type: "average", name: "Average" }],
              };
            }
            return next;
          })
        : option.series;

    return {
      ...option,
      backgroundColor: "transparent",
      toolbox:
        option.toolbox && typeof option.toolbox === "object"
          ? option.toolbox
          : {
              right: 12,
              top: 4,
              iconStyle: { borderColor: subColor },
              emphasis: { iconStyle: { borderColor: "#0d9488" } },
              feature: {
                saveAsImage: {
                  show: true,
                  title: "Save PNG",
                  backgroundColor: isDark ? "#0f172a" : "#ffffff",
                },
                dataView: { show: true, readOnly: true, title: "View Data" },
                restore: { show: true, title: "Reset Zoom" },
              },
            },
      ...(enhancedTooltip ? { tooltip: enhancedTooltip } : {}),
      ...(existingGrid
        ? {
            grid: {
              ...existingGrid,
              top: typeof existingGrid.top === "number" ? Math.max(existingGrid.top, 64) : existingGrid.top,
              bottom: useSliderZoom ? 74 : existingGrid.bottom,
            },
          }
        : {}),
      ...(isCartesian
        ? {
            dataZoom: [
              {
                type: "inside",
                ...(isHorizontalBar ? { yAxisIndex: 0 } : { xAxisIndex: 0 }),
                filterMode: "none",
              },
              ...(useSliderZoom
                ? [
                    {
                      type: "slider",
                      ...(isHorizontalBar ? { yAxisIndex: 0 } : { xAxisIndex: 0 }),
                      height: 16,
                      bottom: existingLegend ? 32 : 8,
                      borderColor: "transparent",
                    },
                  ]
                : []),
            ],
          }
        : {}),
      ...(existingTitle
        ? {
            title: {
              ...existingTitle,
              textStyle: {
                color: baseColor,
                fontSize: 15,
                fontWeight: 700,
                ...(existingTitle.textStyle && typeof existingTitle.textStyle === "object"
                  ? (existingTitle.textStyle as Record<string, unknown>)
                  : {}),
              },
              subtextStyle: {
                color: subColor,
                fontSize: 12,
                ...(existingTitle.subtextStyle && typeof existingTitle.subtextStyle === "object"
                  ? (existingTitle.subtextStyle as Record<string, unknown>)
                  : {}),
              },
            },
          }
        : {}),
      ...(existingLegend
        ? {
            legend: {
              ...existingLegend,
              textStyle: {
                color: subColor,
                ...(existingLegend.textStyle && typeof existingLegend.textStyle === "object"
                  ? (existingLegend.textStyle as Record<string, unknown>)
                  : {}),
              },
            },
          }
        : {}),
      ...(option.xAxis ? { xAxis: applyAxisStyle(option.xAxis) } : {}),
      ...(option.yAxis ? { yAxis: applyAxisStyle(option.yAxis) } : {}),
      ...(enhancedSeries ? { series: enhancedSeries } : {}),
    };
  }, [option, isDark, showValues, showAverageLine]);

  const hasOption = Boolean(themedOption);

  // Initialize / re-initialize chart instance on theme change and attach ResizeObserver
  useEffect(() => {
    const el = containerRef.current;
    if (!el || !hasOption) return;

    if (chartInstanceRef.current) {
      chartInstanceRef.current.dispose();
      chartInstanceRef.current = null;
    }

    let instance: echarts.ECharts | null = null;
    try {
      instance = echarts.init(el, isDark ? "dark" : undefined);
      chartInstanceRef.current = instance;
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to initialize chart.";
      requestAnimationFrame(() => setRenderError(msg));
      return;
    }

    const resizeChart = () => {
      if (chartInstanceRef.current && !chartInstanceRef.current.isDisposed()) {
        chartInstanceRef.current.resize();
      }
    };

    const resizeObserver =
      typeof ResizeObserver !== "undefined" ? new ResizeObserver(resizeChart) : null;
    resizeObserver?.observe(el);
    window.addEventListener("resize", resizeChart);

    return () => {
      window.removeEventListener("resize", resizeChart);
      resizeObserver?.disconnect();
      if (chartInstanceRef.current && !chartInstanceRef.current.isDisposed()) {
        chartInstanceRef.current.dispose();
      }
      chartInstanceRef.current = null;
    };
  }, [isDark, hasOption]);

  // Update chart option using notMerge: true so switching chart types clears previous config
  useEffect(() => {
    const instance = chartInstanceRef.current;
    if (!instance || instance.isDisposed() || !themedOption) return;

    try {
      instance.setOption(themedOption as echarts.EChartsCoreOption, {
        notMerge: true,
        lazyUpdate: false,
      });
      requestAnimationFrame(() => setRenderError(null));
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Failed to render ECharts option.";
      requestAnimationFrame(() => setRenderError(msg));
    }
  }, [themedOption, isDark]);

  if (renderError) {
    return (
      <Alert
        type="error"
        showIcon
        title="Chart Rendering Error"
        description={renderError}
      />
    );
  }

  if (!themedOption) {
    return (
      <div className="py-10 flex items-center justify-center">
        <Empty description="No chart configuration available." />
      </div>
    );
  }

  return (
    <Spin spinning={loading}>
      <div
        ref={containerRef}
        className={`w-full ${className}`}
        style={{
          height: typeof height === "number" ? `${height}px` : height,
          minHeight: 320,
        }}
      />
    </Spin>
  );
};

export const EChartsRenderer = React.memo(EChartsRendererComponent);
