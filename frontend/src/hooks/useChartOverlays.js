import { useEffect, useMemo, useState } from "react";
import { experimentPathSegment } from "../utils/url";
import useJobHistoryRefresh from "./useJobHistoryRefresh";

const EMPTY = {};
const dash = { dashed: "7,4", dotted: "2,4", solid: undefined };

// Separate paths keep gaps out of Victory's numeric domain. Each path uses
// stepAfter interpolation, with the last value extended to its actual end.
// Rows are one unit's values in order.
export function settingSteps(rows, left, right, toX) {
  const segments = [];
  rows.forEach((row, index) => {
    const start = Math.max(left, toX(row.timestamp));
    // A later value also ends one from a run that was never recorded.
    const next = rows[index + 1];
    const end = Math.min(
      right,
      row.ends_at ? toX(row.ends_at) : Infinity,
      next ? toX(next.timestamp) : Infinity,
    );
    if (end <= start) return;
    if (segments.at(-1)?.at(-1).x === start) segments.at(-1).pop();
    else segments.push([]);
    segments.at(-1).push({ x: start, y: row.value }, { x: end, y: row.value });
  });
  return segments;
}

export default function useChartOverlays(props, measurements, experimentStartMs) {
  const { overlays, experiment, lookback, unit, client, isLiveChart, subscribeToTopic,
    unsubscribeFromTopic, byDuration, unitsColorMap } = props;
  const settings = useMemo(() => overlays?.filter((item) => item.setting), [overlays]);
  const [history, setHistory] = useState(null);
  const request = useMemo(() => ({ settings, experiment, lookback, unit }), [settings, experiment, lookback, unit]);
  const refresh = useJobHistoryRefresh({
    client, subscribeToTopic, unsubscribeFromTopic, experiment, unit,
    enabled: Boolean(isLiveChart && settings?.length),
  });

  useEffect(() => {
    const { settings, experiment, lookback, unit } = request;
    if (!settings?.length || !experiment) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ lookback });
    if (unit) params.set("pioreactor_unit", unit);
    settings.forEach(async ({ setting }) => {
      try {
        const url = `/api/experiments/${experimentPathSegment(experiment)}/job_setting_changes/${setting}?${params}`;
        const response = await fetch(url, { signal: controller.signal });
        if (!response.ok) throw new Error(`Settings history request failed (${response.status})`);
        const rows = await response.json();
        if (controller.signal.aborted) return;
        setHistory((prev) => ({
          request,
          rows: { ...(prev?.request === request && prev.rows), [setting]: rows },
        }));
      } catch (error) {
        if (!controller.signal.aborted) console.error(error);
      }
    });
    return () => controller.abort();
  }, [request, refresh]);

  return useMemo(() => {
    if (!overlays?.length) return EMPTY;
    const toX = (time) => byDuration ? (Date.parse(time) - experimentStartMs) / 3600000 : Date.parse(time);
    let left = Infinity;
    let right = -Infinity;
    for (const { data } of Object.values(measurements)) {
      if (!data.length) continue;
      left = Math.min(left, data[0].x);
      right = Math.max(right, data.at(-1).x);
    }
    if (right < left) return EMPTY;

    const series = {};
    // Constants are shared by all units and already use displayed axis units.
    for (const [index, overlay] of overlays.entries()) {
      if (overlay.value === undefined) continue;
      const name = `/constant/${index}`;
      series[name] = {
        name, label: overlay.label, dash: dash[overlay.stroke ?? "dashed"], constant: true,
        data: [{ x: left, y: overlay.value }, { x: right, y: overlay.value }],
      };
    }
    if (history?.request !== request) return series;
    for (const { setting: path, label, stroke } of settings) {
      const units = new Map();
      for (const row of history.rows[path] ?? []) {
        if (!units.has(row.pioreactor_unit)) units.set(row.pioreactor_unit, []);
        units.get(row.pioreactor_unit).push(row);
      }
      for (const [unitName, rows] of units) {
        const segments = settingSteps(rows, left, right, toX);
        if (!segments.length) continue;
        const name = `${unitName}/${path}`;
        series[name] = {
          name, segments, unitName, path, label, dash: dash[stroke ?? "dashed"],
          color: unitsColorMap?.[unitName],
        };
      }
    }
    return series;
  }, [history, request, measurements, experimentStartMs, byDuration, overlays, settings, unitsColorMap]);
}
