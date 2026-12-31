import { useEffect, useMemo, useState } from "react";
import * as Recharts from "recharts";
const { LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, Legend } = Recharts;
import { Activity, ArrowRight, CircleDollarSign, Clock3, Database, Flag, Target, ShieldCheck } from "lucide-react";
import { Link } from "react-router-dom";
import { PageHeader } from "../kit/AppShell";
import { Card, Chip, EmptyState, Skeleton, StatTile } from "../kit/primitives";
import { Select } from "../kit/misc";
import { api, Metrics, QueryRow, ScorePayload } from "../lib/api";

// Three invented interactions: one grounded, one that contradicts its source, one
// that goes beyond it. They are scored live and stored only for this visitor.
const SAMPLES: ScorePayload[] = [
  {
    query: "How long is the warranty on the solar pump?",
    answer: "The solar pump has a two-year warranty.",
    chunks: ["The solar pump is covered by a warranty of two years from the date of installation."],
  },
  {
    query: "When is the clinic open?",
    answer: "The clinic is open every day, including Sunday.",
    chunks: ["The clinic is open Monday to Saturday from 08:00 to 17:00. It is closed on Sunday."],
  },
  {
    query: "What does the monthly plan include?",
    answer: "The monthly plan includes 500 messages, free installation and a dedicated manager.",
    chunks: ["The monthly plan includes 500 messages."],
  },
];

export default function Overview() {
  const [days, setDays] = useState("7");
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [rows, setRows] = useState<QueryRow[] | null>(null);
  const [err, setErr] = useState("");
  const [seeding, setSeeding] = useState(false);
  const [version, setVersion] = useState(0);

  const runSamples = async () => {
    setSeeding(true);
    setErr("");
    try {
      for (const sample of SAMPLES) await api.log(sample);
      setVersion((v) => v + 1);
    } catch (e) {
      setErr(String(e));
    } finally {
      setSeeding(false);
    }
  };

  useEffect(() => {
    setMetrics(null);
    Promise.all([api.metrics(Number(days)), api.queries(200)])
      .then(([m, q]) => { setMetrics(m); setRows(q); })
      .catch((e) => setErr(String(e)));
  }, [days, version]);

  // The API's query_volume_by_hour is always empty — build the quality
  // trend client-side from real query-log timestamps instead.
  const trend = useMemo(() => {
    if (!rows) return [];
    const sorted = [...rows].reverse(); // oldest → newest
    return sorted.map((r, i) => ({
      i: i + 1,
      label: new Date(r.timestamp).toLocaleDateString(undefined, { month: "short", day: "numeric" }),
      relevance: r.relevance,
      groundedness: r.groundedness,
      faithfulness: r.faithfulness,
    }));
  }, [rows]);

  return (
    <div>
      <PageHeader
        title="Overview"
        sub="Quality, cost and reliability of every tracked RAG interaction, scored by the multi-judge evaluation pipeline."
        actions={
          <Select
            value={days}
            onChange={setDays}
            options={[{ value: "7", label: "Last 7 days" }, { value: "30", label: "Last 30 days" }, { value: "90", label: "Last 90 days" }]}
          />
        }
      />

      {err && <Card><div className="text-sm text-bad">{err}</div></Card>}

      {!metrics ? (
        <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          {Array.from({ length: 4 }).map((_, i) => <Skeleton key={i} className="h-28" />)}
        </div>
      ) : (
        <>
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <StatTile label="Tracked queries" value={metrics.total_queries} icon={Database} sub={`last ${days} days`} />
            <StatTile
              label="Avg retrieval relevance"
              value={metrics.avg_relevance.toFixed(2)}
              icon={Target}
              delta={metrics.total_queries ? { text: metrics.avg_relevance >= 0.75 ? "healthy" : "below threshold", good: metrics.avg_relevance >= 0.75 } : undefined}
            />
            <StatTile
              label="Avg groundedness"
              value={metrics.avg_groundedness.toFixed(2)}
              icon={ShieldCheck}
              delta={metrics.total_queries ? { text: metrics.avg_groundedness >= 0.75 ? "healthy" : "review", good: metrics.avg_groundedness >= 0.75 } : undefined}
            />
            <StatTile
              label="Flagged for review"
              value={metrics.flagged_count}
              icon={Flag}
              delta={metrics.flagged_count > 0 ? { text: "needs attention", good: false } : { text: "all clear" }}
            />
          </div>
          <div className="mt-4 grid gap-4 sm:grid-cols-3">
            <StatTile label="Avg faithfulness" value={metrics.avg_faithfulness.toFixed(2)} icon={Activity} />
            <StatTile label="Avg latency" value={`${Math.round(metrics.avg_latency_ms)} ms`} icon={Clock3} />
            <StatTile label="Total cost" value={`$${metrics.total_cost_usd.toFixed(4)}`} icon={CircleDollarSign} sub={`last ${days} days`} />
          </div>
        </>
      )}

      <Card
        title="Quality per tracked query"
        className="mt-5"
        actions={<Chip title="derived client-side from the real query log">query log</Chip>}
      >
        {!Array.isArray(trend) || trend.length === 0 ? (
          <EmptyState
            title="No tracked interactions yet"
            hint="Score one on the Evaluate page or instrument your RAG app with the @track decorator."
            action={<div className="flex flex-wrap items-center justify-center gap-4">
              <button type="button" className="text-sm underline decoration-dotted text-dim hover:text-body" onClick={runSamples} disabled={seeding}>
                {seeding ? "Scoring samples…" : "Run 3 sample evaluations"}
              </button>
              <Link className="text-sm underline decoration-dotted text-dim hover:text-body" to="/evaluate" style={{display:"inline-flex",alignItems:"center",gap:4}}>Open Evaluate <ArrowRight size={12} /></Link>
            </div>}
          />
        ) : (
          <div className="h-[300px]">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={trend} margin={{ top: 8, right: 8, left: -22, bottom: 0 }}>
                <CartesianGrid stroke="var(--grid-line)" vertical={false} />
                <XAxis dataKey="label" tick={{ fill: "var(--text-muted)", fontSize: 11 }} axisLine={{ stroke: "var(--border)" }} tickLine={false} minTickGap={40} />
                <YAxis domain={[0, 1]} tick={{ fill: "var(--text-muted)", fontSize: 11 }} axisLine={false} tickLine={false} />
                <Tooltip
                  contentStyle={{ background: "var(--surface-2)", border: "1px solid var(--border-strong)", borderRadius: 12, color: "var(--text)", fontSize: 12 }}
                  formatter={(v) => [typeof v === "number" ? v.toFixed(3) : "—"]}
                />
                <Legend wrapperStyle={{ fontSize: 11, color: "var(--text-2)" }} />
                <Line type="monotone" dataKey="relevance" stroke="var(--accent)" dot={false} strokeWidth={2} isAnimationActive={false} />
                <Line type="monotone" dataKey="groundedness" stroke="var(--accent-2)" dot={false} strokeWidth={2} isAnimationActive={false} />
                <Line type="monotone" dataKey="faithfulness" stroke="var(--success)" dot={false} strokeWidth={1.5} strokeDasharray="4 3" isAnimationActive={false} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
      </Card>
    </div>
  );
}
