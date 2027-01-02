/**
 * TypeScript contracts mirroring backend GSearchAI VisualizationResponse models
 * (app/modules/database_knowledgebase/visualization/models.py).
 */

export type ChartType =
  | "BAR"
  | "HORIZONTAL_BAR"
  | "LINE"
  | "AREA"
  | "PIE"
  | "DONUT"
  | "SCATTER"
  | "GROUPED_BAR"
  | "STACKED_BAR"
  | "MULTI_LINE";

export type VisualizationKind = "CHART" | "KPI" | "NONE";

export type PhysicalDataType =
  | "INTEGER"
  | "DECIMAL"
  | "FLOAT"
  | "BOOLEAN"
  | "DATE"
  | "DATETIME"
  | "TIME"
  | "STRING"
  | "UUID"
  | "NULL"
  | "UNKNOWN";

export interface KPIMetric {
  column_name: string;
  display_label: string;
  value?: unknown;
  physical_type: PhysicalDataType | string;
}

export interface TooltipConfiguration {
  trigger: string;
  show_percentage: boolean;
  value_prefix?: string | null;
  value_suffix?: string | null;
  decimal_places?: number | null;
}

export interface ChartConfiguration {
  chart_title: string;
  chart_subtitle?: string | null;
  x_axis_label?: string | null;
  y_axis_label?: string | null;
  legend_title?: string | null;
  series_labels?: Record<string, string>;
  number_format?: string | null;
  date_format?: string | null;
  tooltip_configuration?: TooltipConfiguration;
  presentation_notes?: string[];
}

export interface ChartRecommendation {
  recommended_chart_type?: ChartType | null;
  alternative_chart_types: ChartType[];
  dimension_columns: string[];
  measure_columns: string[];
  temporal_column?: string | null;
  x_axis_column?: string | null;
  y_axis_columns: string[];
  series_columns: string[];
  recommendation_reason: string;
  confidence: number;
  can_visualize: boolean;
  visualization_kind: VisualizationKind;
  kpi_metrics: KPIMetric[];
  primary_kpi_label?: string | null;
  is_long_format: boolean;
  series_dimension?: string | null;
  missing_series_combinations: number;
  suggest_top_n?: number | null;
  warnings: string[];
}

export interface MaskingMappingTrace {
  column: string;
  placeholder: string;
  original_value: string;
}

export interface MaskingStageTrace {
  stage: "summarization" | "chart_generation" | string;
  applied: boolean;
  masked_columns: string[];
  mappings: MaskingMappingTrace[];
  before_demask?: unknown;
  after_demask?: unknown;
}

export interface MaskingTrace {
  enabled: boolean;
  configured_rules: string[];
  masked_columns: string[];
  masked_value_count: number;
  mappings: MaskingMappingTrace[];
  before_demask_answer?: string | null;
  after_demask_answer?: string | null;
  stages: MaskingStageTrace[];
}

export interface VisualizationResponse {
  status: "ready" | "kpi" | "empty" | "unavailable" | "error" | string;
  visualization_kind: VisualizationKind;
  recommended_chart_type?: ChartType | null;
  chart_title?: string | null;
  chart_subtitle?: string | null;
  echarts_option?: Record<string, unknown> | null;
  kpi_metrics: KPIMetric[];
  primary_kpi_label?: string | null;
  alternatives: ChartType[];
  warnings: string[];
  used_fallback: boolean;
  fallback_reason?: string | null;
  visualization_result_id?: string | null;
  recommendation?: ChartRecommendation | null;
  configuration?: ChartConfiguration | null;
  masking_trace?: MaskingStageTrace;
}

export interface ChartSwitchRequestPayload {
  resultId: string;
  chartType: ChartType;
}

export const CHART_TYPE_LABELS: Record<ChartType, string> = {
  BAR: "Bar",
  HORIZONTAL_BAR: "Horizontal Bar",
  LINE: "Line",
  AREA: "Area",
  PIE: "Pie",
  DONUT: "Donut",
  SCATTER: "Scatter",
  GROUPED_BAR: "Grouped Bar",
  STACKED_BAR: "Stacked Bar",
  MULTI_LINE: "Multi-Line",
};
