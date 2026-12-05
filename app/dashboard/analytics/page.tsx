"use client";

import { useEffect, useState, useMemo } from 'react';
import { Card, Col, Row, Typography,Flex, Spin, Empty,List } from 'antd';
import { MessageSquare, Target, HelpCircle, TrendingUp, PlusCircle, ArrowUpRight, ArrowDownRight, PieChart as PieChartIcon, Activity } from 'lucide-react';
import {
  AreaChart,
  Area,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip as RechartsTooltip,
  ResponsiveContainer,
  PieChart,
  Pie,
  Cell,
} from "recharts";
import useAxios from '../../hooks/useAxios';

const { Title, Text } = Typography;

interface AnalyticsData {
  metrics: {
    total_queries: { value: string; change: string; is_positive: boolean };
    accuracy: { value: string; change: string; is_positive: boolean };
    unanswered: { value: string; change: string; is_positive: boolean };
    avg_confidence: { value: string; change: string; is_positive: boolean };
  };
  query_volume: { day: string; value: number }[];
  unanswered_questions: string[];
}

interface MetricTheme {
  gradient: string;
  labelColor: string;
  subtitleColor: string;
  circleBg: string;
  circleBorder: string;
  arcColor: string;
}

function MetricCard({
  change,
  icon: Icon,
  isPositive,
  value,
  label,
  subtitle,
  theme,
}: {
  change: string;
  icon: any;
  isPositive: boolean;
  value: string;
  label: string;
  subtitle: string;
  theme: MetricTheme;
}) {
  return (
    <div
      className="relative overflow-hidden rounded-[22px] p-6 shadow-md hover:shadow-xl hover:scale-[1.02] transition-all duration-300 flex items-center justify-between group"
      style={{ background: theme.gradient }}
    >
      <div className="flex flex-col justify-between z-10 min-w-0 pr-3">
        <span
          className="text-[11px] font-black tracking-wider uppercase"
          style={{ color: theme.labelColor }}
        >
          {label}
        </span>
        <h3 className="text-3xl sm:text-4xl font-black text-white tracking-tight leading-none my-2.5">
          {value}
        </h3>
        <div className="flex items-center gap-2 flex-wrap">
          <span
            className="text-xs font-semibold truncate"
            style={{ color: theme.subtitleColor }}
          >
            {subtitle}
          </span>
          <span
            className="inline-flex items-center gap-0.5 px-2 py-0.5 rounded-full text-[11px] font-bold bg-white/15 text-white backdrop-blur-sm"
          >
            {isPositive ? <ArrowUpRight size={12} /> : <ArrowDownRight size={12} />}
            {change}
          </span>
        </div>
      </div>

      {/* Circular Glass Icon Badge + Orbital Arc */}
      <div className="relative w-16 h-16 flex items-center justify-center shrink-0">
        <div
          className="w-13 h-13 rounded-full border-2 flex items-center justify-center shadow-inner transition-transform duration-300 group-hover:scale-105"
          style={{
            backgroundColor: theme.circleBg,
            borderColor: theme.circleBorder,
          }}
        >
          <Icon size={24} strokeWidth={2} color="#ffffff" />
        </div>
        <svg
          className="absolute -bottom-1 -right-1 overflow-visible pointer-events-none"
          width="42"
          height="20"
          viewBox="0 0 42 20"
          fill="none"
        >
          <path
            d="M2 4C10 16 26 17 38 9"
            stroke={theme.arcColor}
            strokeWidth="2.4"
            strokeLinecap="round"
          />
          <circle cx="38" cy="9" r="2.8" fill={theme.arcColor} />
        </svg>
      </div>
    </div>
  );
}

function QueryVolumeChart({ data }: { data: { day: string; value: number }[] }) {
  return (
    <Card bordered className="bg-[var(--app-surface)] border-[var(--app-border)] shadow-sm">
      <Flex vertical gap={24}>
        <Flex justify="space-between" align="center" wrap="wrap" className="gap-4">
          <div>
            <Title level={4} className="!m-0 !font-bold tracking-tight text-[var(--app-text)]">
              Intelligence Flow
            </Title>
            <Text className="block mt-0.5 text-xs text-[var(--app-text-soft)]">
              Daily query distribution and network interactions over time
            </Text>
          </div>
          <div className="px-3 py-1.5 text-xs font-bold text-[#0fb5a1] bg-[#0fb5a1]/5 rounded-lg border border-[#0fb5a1]/10 whitespace-nowrap">
            Last 30 Days
          </div>
        </Flex>

        <div className="w-full h-[360px] min-h-[300px]">
          {data && data.length > 0 ? (
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={data} margin={{ top: 10, right: 5, left: -20, bottom: 0 }}>
                <defs>
                  <linearGradient id="chartGradient" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="5%" stopColor="#0fb5a1" stopOpacity={0.15} />
                    <stop offset="95%" stopColor="#0fb5a1" stopOpacity={0.00} />
                  </linearGradient>
                </defs>
                <CartesianGrid vertical={false} strokeDasharray="3 3" stroke="var(--app-border)" opacity={0.6} />
                <XAxis 
                  dataKey="day" 
                  axisLine={false} 
                  tickLine={false} 
                  tick={{ fill: "var(--app-text-soft)", fontSize: 11, fontWeight: 500 }} 
                  dy={10}
                />
                <YAxis 
                  axisLine={false} 
                  tickLine={false} 
                  tick={{ fill: "var(--app-text-soft)", fontSize: 11, fontWeight: 500 }} 
                  dx={-5}
                />
                <RechartsTooltip
                  cursor={{ stroke: '#0fb5a1', strokeWidth: 1, strokeDasharray: '4 4' }}
                  contentStyle={{ 
                    backgroundColor: "var(--app-surface)", 
                    border: "1px solid var(--app-border)", 
                    borderRadius: "12px",
                    boxShadow: "0 4px 20px rgba(0,0,0,0.05)",
                    padding: "10px 14px"
                  }}
                  itemStyle={{ color: "var(--app-text)", fontWeight: 600, fontSize: "14px" }}
                  labelStyle={{ color: "var(--app-text-soft)", fontWeight: 500, fontSize: "11px", marginBottom: "4px" }}
                />
                <Area 
                  type="monotone" 
                  dataKey="value" 
                  stroke="#0fb5a1" 
                  strokeWidth={2.5} 
                  fillOpacity={1} 
                  fill="url(#chartGradient)" 
                  animationDuration={1000} 
                />
              </AreaChart>
            </ResponsiveContainer>
          ) : (
            <Flex vertical align="center" justify="center" className="h-full py-12">
              <TrendingUp size={40} className="text-[var(--app-text-soft)] opacity-40 mb-3" />
              <Text className="text-sm font-medium text-[var(--app-text-soft)]">No telemetry data available</Text>
            </Flex>
          )}
        </div>
      </Flex>
    </Card>
  );
}

const NEON_DONUT_COLORS = ["#00F5D4", "#FF2E93"];
const NEON_PIE_COLORS = ["#A855F7", "#00BBF9", "#FF9E00"];

function ResolutionDonutChart({
  totalQueries,
  unansweredCount,
  accuracyPercent,
}: {
  totalQueries: number;
  unansweredCount: number;
  accuracyPercent: number;
}) {
  const answeredCount = Math.max(0, totalQueries - unansweredCount);
  const data = [
    { name: "Grounded Responses", value: answeredCount, color: NEON_DONUT_COLORS[0] },
    { name: "Cognitive Gaps", value: unansweredCount, color: NEON_DONUT_COLORS[1] },
  ];
  const hasData = totalQueries > 0;

  return (
    <Card variant="outlined" className="bg-[var(--app-surface)] border-[var(--app-border)] shadow-sm h-full">
      <Flex vertical gap={20} className="h-full">
        <Flex justify="space-between" align="center" wrap="wrap" className="gap-3">
          <Flex align="center" gap={12}>
            <div className="flex items-center justify-center w-10 h-10 rounded-xl bg-[#00F5D4]/15 text-[#00d4b8]">
              <Activity size={20} strokeWidth={2} />
            </div>
            <div>
              <Title level={4} className="!m-0 !font-bold tracking-tight text-[var(--app-text)]">
                Resolution Breakdown
              </Title>
              <Text className="block mt-0.5 text-xs text-[var(--app-text-soft)]">
                Grounded responses vs. unanswered cognitive gaps
              </Text>
            </div>
          </Flex>
          <span className="px-2.5 py-1 text-[11px] font-bold rounded-full bg-[#00F5D4]/15 text-[#00c4aa] border border-[#00F5D4]/30">
            Donut View
          </span>
        </Flex>

        {hasData ? (
          <div className="relative w-full h-[280px] flex items-center justify-center">
            <ResponsiveContainer width="100%" height="100%">
              <PieChart>
                <defs>
                  <filter id="neonDonutGlow" x="-20%" y="-20%" width="140%" height="140%">
                    <feDropShadow dx="0" dy="0" stdDeviation="4" floodColor="#00F5D4" floodOpacity="0.45" />
                  </filter>
                </defs>
                <Pie
                  data={data}
                  cx="50%"
                  cy="50%"
                  innerRadius={70}
                  outerRadius={102}
                  paddingAngle={4}
                  cornerRadius={8}
                  dataKey="value"
                  stroke="none"
                  style={{ filter: "url(#neonDonutGlow)" }}
                >
                  {data.map((entry, idx) => (
                    <Cell key={`donut-cell-${idx}`} fill={entry.color} />
                  ))}
                </Pie>
                <RechartsTooltip
                  contentStyle={{
                    backgroundColor: "var(--app-surface)",
                    borderColor: "var(--app-border)",
                    borderRadius: "12px",
                    boxShadow: "0 10px 25px -5px rgba(0, 0, 0, 0.25)",
                    fontSize: "12px",
                    fontWeight: 600,
                  }}
                  formatter={(val: any, name: any) => [
                    `${val} (${totalQueries > 0 ? ((Number(val) / totalQueries) * 100).toFixed(1) : 0}%)`,
                    name,
                  ]}
                />
              </PieChart>
            </ResponsiveContainer>
            <div className="absolute inset-0 flex flex-col items-center justify-center pointer-events-none">
              <span className="text-2xl font-black tracking-tight text-[var(--app-text)]">
                {accuracyPercent}%
              </span>
              <span className="text-[10px] font-bold uppercase tracking-widest text-[var(--app-text-soft)]">
                Precision
              </span>
            </div>
          </div>
        ) : (
          <Flex vertical align="center" justify="center" className="h-[280px]">
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No query data yet" />
          </Flex>
        )}

        <div className="grid grid-cols-2 gap-3 pt-2 border-t border-[var(--app-border)]">
          {data.map((item) => {
            const pct = totalQueries > 0 ? ((item.value / totalQueries) * 100).toFixed(1) : "0.0";
            return (
              <div
                key={item.name}
                className="flex items-center justify-between px-3 py-2 rounded-xl bg-[var(--app-surface-muted)] border border-[var(--app-border)]"
              >
                <div className="flex items-center gap-2 min-w-0">
                  <span
                    className="w-2.5 h-2.5 rounded-full shrink-0"
                    style={{ backgroundColor: item.color, boxShadow: `0 0 8px ${item.color}` }}
                  />
                  <span className="text-xs font-semibold text-[var(--app-text-soft)] truncate">
                    {item.name}
                  </span>
                </div>
                <span className="text-xs font-bold text-[var(--app-text)] ml-2 shrink-0">
                  {item.value} ({pct}%)
                </span>
              </div>
            );
          })}
        </div>
      </Flex>
    </Card>
  );
}

function ConfidencePieChart({
  totalQueries,
  unansweredCount,
  avgConfidence,
}: {
  totalQueries: number;
  unansweredCount: number;
  avgConfidence: number;
}) {
  const answeredCount = Math.max(0, totalQueries - unansweredCount);
  const clampedConf = Math.max(0, Math.min(1, avgConfidence));
  const highConfCount = Math.round(answeredCount * clampedConf);
  const standardConfCount = Math.max(0, answeredCount - highConfCount);

  const data = [
    { name: "High Confidence", value: highConfCount, color: NEON_PIE_COLORS[0] },
    { name: "Standard Match", value: standardConfCount, color: NEON_PIE_COLORS[1] },
    { name: "Unresolved", value: unansweredCount, color: NEON_PIE_COLORS[2] },
  ];
  const hasData = totalQueries > 0;

  return (
    <Card variant="outlined" className="bg-[var(--app-surface)] border-[var(--app-border)] shadow-sm h-full">
      <Flex vertical gap={20} className="h-full">
        <Flex justify="space-between" align="center" wrap="wrap" className="gap-3">
          <Flex align="center" gap={12}>
            <div className="flex items-center justify-center w-10 h-10 rounded-xl bg-[#A855F7]/15 text-[#A855F7]">
              <PieChartIcon size={20} strokeWidth={2} />
            </div>
            <div>
              <Title level={4} className="!m-0 !font-bold tracking-tight text-[var(--app-text)]">
                Confidence Distribution
              </Title>
              <Text className="block mt-0.5 text-xs text-[var(--app-text-soft)]">
                Vector alignment tiers across all processed queries
              </Text>
            </div>
          </Flex>
          <span className="px-2.5 py-1 text-[11px] font-bold rounded-full bg-[#A855F7]/15 text-[#A855F7] border border-[#A855F7]/30">
            Pie View
          </span>
        </Flex>

        {hasData ? (
          <div className="w-full h-[280px]">
            <ResponsiveContainer width="100%" height="100%">
              <PieChart>
                <defs>
                  <filter id="neonPieGlow" x="-20%" y="-20%" width="140%" height="140%">
                    <feDropShadow dx="0" dy="0" stdDeviation="4" floodColor="#A855F7" floodOpacity="0.4" />
                  </filter>
                </defs>
                <Pie
                  data={data}
                  cx="50%"
                  cy="50%"
                  outerRadius={104}
                  paddingAngle={2}
                  dataKey="value"
                  stroke="var(--app-surface)"
                  strokeWidth={2}
                  style={{ filter: "url(#neonPieGlow)" }}
                >
                  {data.map((entry, idx) => (
                    <Cell key={`pie-cell-${idx}`} fill={entry.color} />
                  ))}
                </Pie>
                <RechartsTooltip
                  contentStyle={{
                    backgroundColor: "var(--app-surface)",
                    borderColor: "var(--app-border)",
                    borderRadius: "12px",
                    boxShadow: "0 10px 25px -5px rgba(0, 0, 0, 0.25)",
                    fontSize: "12px",
                    fontWeight: 600,
                  }}
                  formatter={(val: any, name: any) => [
                    `${val} (${totalQueries > 0 ? ((Number(val) / totalQueries) * 100).toFixed(1) : 0}%)`,
                    name,
                  ]}
                />
              </PieChart>
            </ResponsiveContainer>
          </div>
        ) : (
          <Flex vertical align="center" justify="center" className="h-[280px]">
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No confidence data yet" />
          </Flex>
        )}

        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5 pt-2 border-t border-[var(--app-border)]">
          {data.map((item) => {
            const pct = totalQueries > 0 ? ((item.value / totalQueries) * 100).toFixed(1) : "0.0";
            return (
              <div
                key={item.name}
                className="flex items-center justify-between px-3 py-2 rounded-xl bg-[var(--app-surface-muted)] border border-[var(--app-border)]"
              >
                <div className="flex items-center gap-2 min-w-0">
                  <span
                    className="w-2.5 h-2.5 rounded-full shrink-0"
                    style={{ backgroundColor: item.color, boxShadow: `0 0 8px ${item.color}` }}
                  />
                  <span className="text-xs font-semibold text-[var(--app-text-soft)] truncate">
                    {item.name}
                  </span>
                </div>
                <span className="text-xs font-bold text-[var(--app-text)] ml-1.5 shrink-0">
                  {pct}%
                </span>
              </div>
            );
          })}
        </div>
      </Flex>
    </Card>
  );
}

function UnansweredQuestions({ questions }: { questions: string[] }) {
  return (
    <Card bordered className="bg-[var(--app-surface)] border-[var(--app-border)] shadow-sm">
      <Flex vertical gap={24}>
        <Flex align="center" gap={16}>
          <div className="flex items-center justify-center w-12 h-12 rounded-xl bg-[#0fb5a1]/5 text-[#0fb5a1]">
            <HelpCircle size={22} strokeWidth={1.75} />
          </div>
          <div>
            <Title level={4} className="!m-0 !font-bold tracking-tight text-[var(--app-text)]">
              Knowledge Gaps
            </Title>
            <Text className="block mt-0.5 text-xs text-[var(--app-text-soft)]">
              Review and resolve conversational strings that missed context matches
            </Text>
          </div>
        </Flex>

        {questions.length > 0 ? (
          <List
            className="border-none"
            dataSource={questions}
            renderItem={(q, i) => (
              <div
                key={i}
                className="group flex items-center justify-between p-4 mb-2.5 last:mb-0 rounded-xl bg-[var(--app-surface-muted)] hover:bg-[#0fb5a1] border border-[var(--app-border)] hover:border-[#0fb5a1] transition-all duration-200 cursor-pointer"
              >
                <Text className="text-sm font-medium text-[var(--app-text)] group-hover:text-white transition-colors duration-200 pr-4 truncate">
                  {q}
                </Text>
                <Flex align="center" gap={6} className="text-xs font-semibold text-[#0fb5a1] group-hover:text-white shrink-0 opacity-80 group-hover:opacity-100 transition-all duration-200">
                  <span className="hidden sm:inline">Sync Knowledge</span>
                  <PlusCircle size={16} />
                </Flex>
              </div>
            )}
          />
        ) : (
          <Flex vertical align="center" justify="center" className="py-10">
            <Empty 
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={<Text className="text-sm text-[var(--app-text-soft)] font-medium">Cognitive alignment complete. No gaps found.</Text>} 
            />
          </Flex>
        )}
      </Flex>
    </Card>
  );
}

export default function AnalyticsPage() {
  const [isClient, setIsClient] = useState(false);
  const [getAnalytics, response, loading] = useAxios<AnalyticsData>({ endpoint: "ANALYTICS_DASHBOARD" });
  const [userName, setUserName] = useState("");

  useEffect(() => {
    setIsClient(true);
    getAnalytics();
    const storedName = localStorage.getItem("userName");
    if (storedName) {
      setUserName(storedName.split(' ')[0]);
    }
     // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const stats = useMemo(() => {
    if (!response) return [];
    const root = (response as any).data || response;
    const hasData = (root.total_queries ?? 0) > 0;

    return [
      {
        label: "Total Volume",
        value: String(root.total_queries ?? 0),
        subtitle: "Total Queries Processed",
        change: hasData ? "12%" : "0%",
        icon: MessageSquare,
        isPositive: true,
        theme: {
          gradient: "linear-gradient(135deg, #096350 0%, #0d725d 55%, #10816a 100%)",
          labelColor: "#79dfc8",
          subtitleColor: "#a5ecdc",
          circleBg: "rgba(26, 163, 131, 0.45)",
          circleBorder: "rgba(92, 232, 202, 0.6)",
          arcColor: "#5ce8ca",
        },
      },
      {
        label: "Precision Score",
        value: `${root.accuracy_percent ?? 0}%`,
        subtitle: "Grounded Answer Accuracy",
        change: hasData ? "4%" : "0%",
        icon: Target,
        isPositive: true,
        theme: {
          gradient: "linear-gradient(135deg, #0d4b75 0%, #116299 55%, #157abb 100%)",
          labelColor: "#7dd3fc",
          subtitleColor: "#bae6fd",
          circleBg: "rgba(2, 132, 199, 0.45)",
          circleBorder: "rgba(56, 189, 248, 0.6)",
          arcColor: "#38bdf8",
        },
      },
      {
        label: "Cognitive Gaps",
        value: String(root.unanswered_count ?? 0),
        subtitle: "Unanswered Queries",
        change: hasData ? "2%" : "0%",
        icon: HelpCircle,
        isPositive: false,
        theme: {
          gradient: "linear-gradient(135deg, #2b1f5d 0%, #3d257a 55%, #4f2c96 100%)",
          labelColor: "#c4b5fd",
          subtitleColor: "#ddd6fe",
          circleBg: "rgba(124, 58, 237, 0.45)",
          circleBorder: "rgba(167, 139, 250, 0.6)",
          arcColor: "#a78bfa",
        },
      },
      {
        label: "Neural Confidence",
        value: `${Math.round((root.avg_confidence ?? 0) * 100)}%`,
        subtitle: "Vector Alignment Score",
        change: hasData ? "1.2%" : "0%",
        icon: TrendingUp,
        isPositive: true,
        theme: {
          gradient: "linear-gradient(135deg, #9a4806 0%, #ba5d08 55%, #d97706 100%)",
          labelColor: "#fde68a",
          subtitleColor: "#fef08a",
          circleBg: "rgba(245, 158, 11, 0.45)",
          circleBorder: "rgba(253, 230, 138, 0.6)",
          arcColor: "#fde68a",
        },
      },
    ];
  }, [response]);

  const rootData = response ? ((response as any).data || response) : null;
  const chartData = (rootData?.trend_queries || []).map((item: any) => ({
    day: item.date || item.day || "Today",
    value: item.count || item.value || 0
  }));

  return (
    <div className="w-full max-w-7xl mx-auto px-4 py-8 sm:px-6 lg:px-8 pb-24 relative min-h-screen">
      <Flex vertical gap={40}>
        
        <div>
          <Title level={1} className="!m-0 !font-extrabold !text-3xl sm:!text-4xl tracking-tight text-[var(--app-text)]">
            {userName ? `${userName}'s` : "Intelligence"} Analytics
          </Title>
          <Text className="block mt-2 text-sm sm:text-base text-[var(--app-text-soft)] font-medium">
            Monitor real-time system executions, structural processing precision, and vector engine alignment.
          </Text>
        </div>

        
        <Row gutter={[20, 20]}>
          {(stats.length > 0 ? stats : [1, 2, 3, 4]).map((stat: any, i) => (
            <Col key={i} xs={24} sm={12} lg={6}>
              {stats.length > 0 ? (
                <MetricCard {...stat} />
              ) : (
                <Card loading className="h-36 rounded-2xl bg-[var(--var-surface-muted)]" />
              )}
            </Col>
          ))}
        </Row>

        
        {isClient && (
          <Row gutter={[24, 24]}>
            <Col xs={24} xl={24}>
              {response ? (
                <QueryVolumeChart data={chartData} />
              ) : (
                <Card loading className="h-[440px] rounded-2xl" />
              )}
            </Col>
            <Col xs={24} lg={12}>
              {response ? (
                <ResolutionDonutChart
                  totalQueries={rootData?.total_queries ?? 0}
                  unansweredCount={rootData?.unanswered_count ?? 0}
                  accuracyPercent={rootData?.accuracy_percent ?? 0}
                />
              ) : (
                <Card loading className="h-[400px] rounded-2xl" />
              )}
            </Col>
            <Col xs={24} lg={12}>
              {response ? (
                <ConfidencePieChart
                  totalQueries={rootData?.total_queries ?? 0}
                  unansweredCount={rootData?.unanswered_count ?? 0}
                  avgConfidence={rootData?.avg_confidence ?? 0}
                />
              ) : (
                <Card loading className="h-[400px] rounded-2xl" />
              )}
            </Col>
            <Col xs={24} xl={24}>
              {response ? (
                <UnansweredQuestions questions={rootData?.unanswered_questions || []} />
              ) : (
                <Card loading className="h-[440px] rounded-2xl" />
              )}
            </Col>
          </Row>
        )}
      </Flex>

      
      {loading && (
        <div className="fixed inset-0 z-[100] flex items-center justify-center bg-[var(--app-surface)]/60 backdrop-blur-md transition-all duration-300">
          <Flex vertical align="center" gap={16} className="p-8 rounded-2xl bg-[var(--app-surface)] border border-[var(--app-border)] shadow-xl max-w-xs text-center">
            <Spin size="large" className="text-[#0fb5a1]" />
            <Text className="text-xs font-bold uppercase tracking-widest text-[#0fb5a1]">
              Syncing Telemetry System...
            </Text>
          </Flex>
        </div>
      )}
    </div>
  );
}
