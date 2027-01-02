import { useEffect, useId, useMemo, useState } from "react";
import { experimentPathSegment } from "../utils/url";

const EMPTY = {};
const dash = { dashed: "7,4", dotted: "2,4", solid: undefined };

// Separate paths keep gaps out of Victory's numeric domain. Each path uses
// stepAfter interpolation, with the last value extended to its actual end.
export function settingSteps(events, left, right, toX) {
  const segments = [];
  let points = [];
  let active = null;

  function close(end) {
    if (points.length && end >= points[0].x) {
      points.push({ x: end, y: points.at(-1).y });
      segments.push(points);
    }
    points = [];
    active = null;
  }

  for (const event of events) {
    const x = toX(event.timestamp);
    if (x > right) break;
    const numeric = Number.isFinite(event.value);
    if (active && (active.end <= x || active.id !== event.job_run_id || !numeric)) {
      close(Math.min(active.end, x));
    }
    if (!numeric) continue;
    const end = Math.min(
      event.ended_at ? toX(event.ended_at) : Infinity,
      event.next_run_at ? toX(event.next_run_at) : Infinity,
    );
    if (end < x) continue;
    // Keep only the effective value at the left edge or at a shared timestamp.
    const point = { x: Math.max(left, x), y: event.value };
    if (points.at(-1)?.x === point.x) points.pop();
    points.push(point);
    active = { id: event.job_run_id, end };
  }
  if (active) close(Math.min(active.end, right));
  return segments;
}

function groupEvents(changes, runs) {
  const groups = new Map();
  const starts = [...runs.values()].sort((a, b) => Date.parse(a.started_at) - Date.parse(b.started_at));
  for (const row of changes.values()) {
    const name = JSON.stringify([row.pioreactor_unit, row.path]);
    if (!groups.has(name)) groups.set(name, []);
    const run = runs.get(row.job_run_id);
    // A replacement activity can have no target at all. The first such start
    // bounds the old target even if later runs also start without a target.
    const next = !row.next_run_at && !row.ended_at && starts.find((start) =>
      start.pioreactor_unit === row.pioreactor_unit && start.job_name === row.job_name &&
      start.job_run_id !== row.job_run_id && Date.parse(start.started_at) > Date.parse(row.timestamp)
    );
    groups.get(name).push({
      ...row,
      ended_at: run?.ended_at ?? row.ended_at,
      next_run_at: row.next_run_at ?? next?.started_at,
    });
  }
  for (const rows of groups.values()) {
    rows.sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp) || a.sequence - b.sequence);
  }
  return groups;
}

export default function useChartOverlays(props, measurements, experimentStartMs) {
  const { overlays, experiment, lookback, unit, client, isLiveChart, subscribeToTopic,
    unsubscribeFromTopic, byDuration, unitsColorMap } = props;
  const settings = useMemo(() => overlays?.filter((item) => item.setting), [overlays]);
  const key = useId();
  const [history, setHistory] = useState(null);
  const request = useMemo(() => ({ settings, experiment, lookback, unit }), [settings, experiment, lookback, unit]);

  useEffect(() => {
    if (!settings?.length || !experiment) return;
    const controller = new AbortController();
    const changes = new Map();
    const runs = new Map();
    const topics = ["job_setting_changed", "job_run"].map((event) =>
      `pioreactor/${unit || "+"}/${experiment}/events/${event}`
    );
    const refresh = () => setHistory({ request, groups: groupEvents(changes, runs) });

    function add(path, row) {
      changes.set(`${row.job_run_id}/${row.sequence}`, { ...row, path, job_name: path.split("/")[0] });
    }

    function onMessage(topic, payload, packet) {
      if (packet?.retain || controller.signal.aborted) return;
      let event;
      try {
        event = JSON.parse(payload.toString());
      } catch {
        return;
      }
      if (!event?.job_run_id) return;
      const name = topic.split("/")[1];
      const path = `${event.job_name}/${event.setting}`;
      if (topic.endsWith("/job_run")) {
        if (!settings.some(({ setting }) => setting.startsWith(event.job_name + "/"))) return;
        if (!runs.get(event.job_run_id)?.ended_at) {
          runs.set(event.job_run_id, { ...event, pioreactor_unit: name });
        }
      } else if (settings.some(({ setting }) => setting === path)) {
        add(path, { ...event, pioreactor_unit: name });
      } else {
        return;
      }
      refresh();
    }

    // Subscribe before reading history. Merge by run and sequence so a late HTTP
    // response cannot overwrite newer MQTT points or count one change twice.
    async function load() {
      const params = new URLSearchParams({ lookback });
      if (unit) params.set("pioreactor_unit", unit);
      await Promise.all(settings.map(async ({ setting }) => {
        try {
          const url = `/api/experiments/${experimentPathSegment(experiment)}/job_setting_changes/${setting}?${params}`;
          const response = await fetch(url, { signal: controller.signal });
          if (!response.ok) throw new Error(`Settings history request failed (${response.status})`);
          const rows = await response.json();
          if (controller.signal.aborted) return;
          rows.forEach((row) => add(setting, row));
          refresh();
        } catch (error) {
          if (!controller.signal.aborted) console.error(error);
        }
      }));
    }

    if (client && isLiveChart) {
      subscribeToTopic(topics, onMessage, key);
      client.on?.("connect", load);
    }
    load();
    return () => {
      controller.abort();
      if (client && isLiveChart) {
        unsubscribeFromTopic(topics, key);
        client.off?.("connect", load);
      }
    };
  }, [client, experiment, isLiveChart, key, lookback, request, settings, subscribeToTopic, unit, unsubscribeFromTopic]);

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
    for (const [name, events] of history.groups) {
      const { path, pioreactor_unit: unitName } = events[0];
      const descriptor = settings.find(({ setting }) => setting === path);
      const segments = settingSteps(events, left, right, toX);
      if (segments.length) {
        series[name] = {
          name, segments, unitName, path, label: descriptor.label, dash: dash[descriptor.stroke ?? "dashed"],
          color: unitsColorMap?.[unitName],
        };
      }
    }
    return series;
  }, [history, request, measurements, experimentStartMs, byDuration, overlays, settings, unitsColorMap]);
}
