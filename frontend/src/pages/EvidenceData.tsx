import { useState } from "react";
import { Chart, Grid, Source, When } from "../components/Data";

type Fields = Record<string, unknown>;
function object(value: unknown): Fields {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Fields)
    : {};
}
function rows(value: unknown) {
  return Array.isArray(value) ? value.map(object) : [];
}
function valueText(value: unknown) {
  if (value === null || value === undefined || value === "") return "缺失";
  return typeof value === "string" ? value : JSON.stringify(value);
}
function number(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function TraceHistory({ value }: { value: unknown }) {
  const trace = object(value);
  const byVersion = new Map<string, Fields>();
  for (const entry of rows(trace.source_history)) {
    byVersion.set(JSON.stringify([entry.row_key, entry.source_token]), entry);
  }
  const edits = rows(trace.edit_history).map((edit) => {
    const source = byVersion.get(
      JSON.stringify([edit.row_key, edit.source_token]),
    );
    return {
      edit,
      source,
      before: object(edit.before),
      after: object(edit.after),
    };
  });
  return (
    <>
      <h2>逐行修改历史</h2>
      <Grid
        rows={edits}
        identify={(_, i) => String(i)}
        columns={[
          {
            title: "记录 / 行标识",
            cell: ({ edit, source }) => (
              <>
                {source && <div>{valueText(source.record_id)}</div>}
                {valueText(edit.row_key)}
                <Source
                  kind={String(object(source?.snapshot).source_kind ?? "")}
                  required
                />
              </>
            ),
          },
          {
            title: "来源版本",
            cell: ({ edit }) => valueText(edit.source_token),
          },
          {
            title: "修改时间",
            cell: ({ edit }) => <When value={String(edit.changed_at ?? "")} />,
          },
          { title: "操作人", cell: ({ edit }) => valueText(edit.actor) },
          { title: "原因", cell: ({ edit }) => valueText(edit.reason) },
          {
            title: "字段变更",
            cell: ({ before, after }) => {
              const changed = [
                ...new Set([...Object.keys(before), ...Object.keys(after)]),
              ].filter(
                (key) =>
                  JSON.stringify(before[key]) !== JSON.stringify(after[key]),
              );
              return changed.length
                ? changed.map((key) => (
                    <div key={key}>
                      {key} · {valueText(before[key])} → {valueText(after[key])}
                    </div>
                  ))
                : "无字段差异";
            },
          },
        ]}
      />
    </>
  );
}

function windowSamples(window: Fields, metric: string) {
  const snapshots = [
    ...rows(window.before),
    { elapsed_seconds: window.elapsed_seconds, groups: window.nearest },
    ...rows(window.after),
  ];
  const points = new Map<number, number | null>();
  for (const snapshot of snapshots) {
    const group = Object.values(object(snapshot.groups))
      .map(object)
      .find((g) => Object.hasOwn(object(g.values), metric));
    const elapsed =
      number(group?.elapsed_seconds) ?? number(snapshot.elapsed_seconds);
    if (elapsed !== null)
      points.set(elapsed, number(object(group?.values)[metric]));
  }
  return [...points.entries()].sort(([a], [b]) => a - b);
}

export function SegmentStatistics({ value }: { value: unknown }) {
  const summary = object(value);
  const metrics = Object.entries(object(summary.metrics));
  const [choice, setChoice] = useState("");
  const metric = metrics.some(([key]) => key === choice)
    ? choice
    : metrics[0]?.[0];
  const stat = object(object(summary.metrics)[metric]);
  const unit = valueText(stat.unit);
  const windows = rows(summary.exception_windows);
  return (
    <>
      <h2>分段关键统计</h2>
      <p>记录时长 {valueText(summary.duration_seconds)} 秒</p>
      {metric ? (
        <>
          <label className="form-field">
            统计指标
            <select value={metric} onChange={(e) => setChoice(e.target.value)}>
              {metrics.map(([key]) => (
                <option key={key}>{key}</option>
              ))}
            </select>
          </label>
          <p>
            单位 {unit} · 观察 {valueText(stat.observations)} · 有效{" "}
            {valueText(stat.valid)} · 缺失 {valueText(stat.missing)}
          </p>
          <Chart
            title={metric + " 统计（" + unit + "）"}
            labels={["最小值", "均值", "最大值"]}
            values={[
              number(stat.minimum),
              number(stat.mean),
              number(stat.maximum),
            ]}
          />
          {windows.map((window, i) => {
            const points = windowSamples(window, metric);
            return (
              <Chart
                key={i}
                line
                elapsed
                title={
                  "异常窗口 " + (i + 1) + " · " + metric + "（" + unit + "）"
                }
                labels={points.map(([t]) => String(t))}
                values={points.map(([, v]) => v)}
              />
            );
          })}
          {!windows.length && <p>摘要未包含异常窗口采样点</p>}
        </>
      ) : (
        <p>此分段未提供指标统计</p>
      )}
    </>
  );
}
