import { EventEmitter } from "events";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import dayjs from "dayjs";
import customParseFormat from "dayjs/plugin/customParseFormat";
import utc from "dayjs/plugin/utc";
import mqtt from "mqtt";

dayjs.extend(utc);
// The Overview also loads this plugin through the event log dialog.
dayjs.extend(customParseFormat);

jest.mock("mqtt", () => ({ __esModule: true, default: { connect: jest.fn() } }));

jest.mock("victory", () => {
  const React = jest.requireActual("react");
  const MockVictoryComponent = ({ children }) => <div>{children}</div>;
  const MockVictoryGroup = ({ children, data }) => (
    <div data-testid="series" data-points={JSON.stringify(data)}>{children}</div>
  );

  return {
    VictoryAxis: MockVictoryComponent,
    VictoryChart: ({ children, events }) => React.Children.map(children, (child) =>
      child?.props?.name === "legend"
        ? React.cloneElement(child, { toggle: events[0].eventHandlers.onClick })
        : child
    ),
    VictoryGroup: MockVictoryGroup,
    VictoryLabel: MockVictoryComponent,
    VictoryLegend: ({ data, toggle }) => data.map((datum) => (
      <button key={datum.originalName} onClick={() => toggle(null, { datum })}>{datum.name}</button>
    )),
    VictoryLine: MockVictoryComponent,
    VictoryScatter: MockVictoryComponent,
    VictoryTooltip: MockVictoryComponent,
    VictoryVoronoiContainer: MockVictoryComponent,
    VictoryTheme: jest.requireActual("victory").VictoryTheme,
    TextSize: jest.requireActual("victory").TextSize,
    createContainer: () => MockVictoryComponent,
  };
});

import Chart, { resolveUnitColor, thinSeriesData } from "../components/Chart";
import { MQTTProvider, useMQTT } from "../providers/MQTTContext";
import { ColorCycler } from "../utils/color";

beforeAll(() => {
  HTMLCanvasElement.prototype.getContext = jest.fn(() => ({
    measureText: () => ({ width: 10 }),
  }));
  global.ResizeObserver = class {
    observe() {}
    disconnect() {}
  };
});

afterEach(() => {
  jest.useRealTimers();
});

function renderChart(overrides = {}, historicalData = { series: [], data: [] }) {
  const subscribeToTopic = jest.fn();
  const unsubscribeFromTopic = jest.fn();
  global.fetch = jest.fn(() =>
    Promise.resolve({
      ok: true,
      json: () => Promise.resolve(historicalData),
    }),
  );

  const props = {
    allowZoom: false,
    byDuration: false,
    chartKey: "temperature",
    client: {},
    config: {},
    dataSource: "temperature",
    downSample: false,
    experiment: "exp1",
    experimentStartTime: "2026-09-01T00:00:00Z",
    fixedDecimals: 2,
    interpolation: "stepAfter",
    isLiveChart: true,
    lookback: "24h",
    payloadKey: null,
    subscribeToTopic,
    topic: "temperature",
    unsubscribeFromTopic,
    ...overrides,
  };

  return {
    ...render(<Chart {...props} />),
    props,
    subscribeToTopic,
    unsubscribeFromTopic,
  };
}

test("subscribes to the selected unit's chart topic and cleans it up when the unit changes", async () => {
  const { rerender, unmount, props, subscribeToTopic, unsubscribeFromTopic } = renderChart({ unit: "unit1" });

  await waitFor(() => expect(subscribeToTopic).toHaveBeenCalled());
  expect(subscribeToTopic).toHaveBeenCalledWith("pioreactor/unit1/exp1/temperature", expect.any(Function), "Chart-temperature");

  rerender(<Chart {...props} unit="unit2" />);

  expect(unsubscribeFromTopic).toHaveBeenCalledWith("pioreactor/unit1/exp1/temperature", "Chart-temperature");
  await waitFor(() =>
    expect(subscribeToTopic).toHaveBeenCalledWith("pioreactor/unit2/exp1/temperature", expect.any(Function), "Chart-temperature"),
  );

  unmount();
  expect(unsubscribeFromTopic).toHaveBeenCalledWith("pioreactor/unit2/exp1/temperature", "Chart-temperature");
});

test("uses the wildcard unit in overview chart topics", async () => {
  const { subscribeToTopic } = renderChart();

  await waitFor(() => expect(subscribeToTopic).toHaveBeenCalled());
  expect(subscribeToTopic).toHaveBeenCalledWith("pioreactor/+/exp1/temperature", expect.any(Function), "Chart-temperature");
});

test("charts sharing a topic both update live, and removing either leaves the other updating", () => {
  jest.useFakeTimers();
  const client = Object.assign(new EventEmitter(), { end: jest.fn(), subscribe: jest.fn(), unsubscribe: jest.fn() });
  mqtt.connect.mockReturnValue(client);
  const config = { mqtt: {} };

  function LiveChart({ chartKey }) {
    return (
      <div data-testid={chartKey}>
        <Chart {...useMQTT()} chartKey={chartKey} config={config} experiment="exp1"
          experimentStartTime="2026-09-01T00:00:00Z" isLiveChart lookback={0}
          payloadKey="growth_rate" topic="growth_rate_calculating/growth_rate" />
      </div>
    );
  }
  const page = (...chartKeys) => (
    <MQTTProvider name="test" config={config}>
      {chartKeys.map((chartKey) => <LiveChart key={chartKey} chartKey={chartKey} />)}
    </MQTTProvider>
  );
  const publish = (growthRate) => act(() => {
    client.emit(
      "message",
      "pioreactor/unit1/exp1/growth_rate_calculating/growth_rate",
      JSON.stringify({ timestamp: new Date().toISOString(), growth_rate: growthRate }),
      { retain: false },
    );
    jest.advanceTimersByTime(5000);
  });
  const values = (chartKey) => JSON.parse(
    within(screen.getByTestId(chartKey)).getByTestId("series").dataset.points
  ).map(({ y }) => y);

  const { rerender } = render(page("hourly", "daily"));
  act(() => { client.emit("connect"); });
  publish(1);
  expect(values("hourly")).toEqual([1]);
  expect(values("daily")).toEqual([1]);

  rerender(page("hourly"));
  publish(2);
  expect(values("hourly")).toEqual([1, 2]);

  rerender(page("hourly", "daily"));
  rerender(page("daily"));
  publish(3);
  expect(values("daily")).toEqual([3]);
});

const formatServerTimestamp = (ms) => dayjs.utc(ms).format("YYYY-MM-DDTHH:mm:ss.SSS");

test("clock-time history accepts whole-second and fractional UTC timestamps", async () => {
  renderChart({}, {
    series: ["unit1"],
    data: [[{ x: "2026-09-01T01:00:00Z", y: 1 }, { x: "2026-09-01T01:00:00.123456Z", y: 2 }]],
  });
  const hour = Date.UTC(2026, 8, 1, 1);
  await waitFor(() => expect(getRenderedPoints()).toEqual([{ x: hour, y: 1 }, { x: hour + 123, y: 2 }]));
});

test.each([undefined, "unit1"])("changing time zero reloads uncached history and rebases elapsed time (%s)", async (unit) => {
  const { rerender, props } = renderChart({ unit, byDuration: true }, {
    series: ["unit1"],
    data: [[{ x: "2026-09-01T01:00:00Z", y: 1 }, { x: "2026-09-01T03:00:00Z", y: 3 }]],
  });
  await waitFor(() => expect(getRenderedPoints()).toEqual([{ x: 1, y: 1 }, { x: 3, y: 3 }]));
  const oldUrl = global.fetch.mock.calls[0][0];
  global.fetch.mockResolvedValue({
    ok: true,
    json: async () => ({ series: ["unit1"], data: [[{ x: "2026-09-01T03:00:00Z", y: 3 }]] }),
  });
  const newStart = "2026-09-01T02:00:00Z";
  rerender(<Chart {...props} experimentStartTime={newStart} />);
  await waitFor(() => expect(getRenderedPoints()).toEqual([{ x: 1, y: 3 }]));
  const newUrl = global.fetch.mock.calls.at(-1)[0];
  expect(newUrl).not.toBe(oldUrl);
  expect(new URL(newUrl, "http://localhost").searchParams.get("started_at")).toBe(newStart);
});

function getRenderedPoints() {
  return JSON.parse(screen.getByTestId("series").getAttribute("data-points"));
}

test("batches live points into one update and drops points older than the lookback window", async () => {
  const now = Date.now();
  const { subscribeToTopic } = renderChart(
    { lookback: 1, payloadKey: "temperature" },
    {
      series: ["unit1"],
      data: [[
        { x: formatServerTimestamp(now - 2 * 60 * 60 * 1000), y: 30 },
        { x: formatServerTimestamp(now - 10 * 60 * 1000), y: 31 },
      ]],
    },
  );

  await waitFor(() => expect(getRenderedPoints()).toHaveLength(2));
  const onMessage = subscribeToTopic.mock.calls.at(-1)[1];

  jest.useFakeTimers();
  act(() => {
    for (const y of [32, 33, 34]) {
      onMessage(
        "pioreactor/unit1/exp1/temperature_automation/temperature",
        JSON.stringify({ timestamp: new Date(now).toISOString(), temperature: y }),
        { retain: false },
      );
    }
  });
  expect(getRenderedPoints()).toHaveLength(2);

  act(() => {
    jest.advanceTimersByTime(5000);
  });

  const points = getRenderedPoints();
  expect(points.map((point) => point.y)).toEqual([31, 32, 33, 34]);
  expect(points.every((point) => typeof point.x === "number")).toBe(true);
});

test("Now mode skips history and accepts live points immediately", () => {
  jest.useFakeTimers();
  const now = Date.now();
  const scheduleHistory = jest.fn();
  renderChart({
    lookback: 0,
    payloadKey: "temperature",
    scheduleHistory,
    showEmptyTimeRangeMessage: true,
    subscribeToTopic: (_topic, onMessage) => {
      for (const [offsetMs, y] of [[-60 * 1000, 32], [-1000, 33]]) {
        onMessage(
          "pioreactor/unit1/exp1/temperature_automation/temperature",
          JSON.stringify({ timestamp: new Date(now + offsetMs).toISOString(), temperature: y }),
          { retain: false },
        );
      }
    },
  });

  expect(scheduleHistory).not.toHaveBeenCalled();
  expect(global.fetch).not.toHaveBeenCalled();
  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  expect(screen.queryByText("No data in this time range")).not.toBeInTheDocument();

  act(() => {
    jest.advanceTimersByTime(5000);
  });

  expect(getRenderedPoints().map((point) => point.y)).toEqual([32, 33]);
});

test("shows the empty-range message once history loads and clears it when a live point is plotted", async () => {
  jest.useFakeTimers();
  let runQueued;
  const scheduleHistory = jest.fn((element, load) => {
    runQueued = load;
    return () => {};
  });
  const { subscribeToTopic } = renderChart({
    title: "Temperature",
    lookback: 1,
    payloadKey: "temperature",
    topic: "temperature_automation/temperature",
    scheduleHistory,
    showEmptyTimeRangeMessage: true,
  });

  expect(screen.getByRole("progressbar", { name: "Loading Temperature" })).toBeInTheDocument();
  expect(screen.queryByText("No data in this time range")).not.toBeInTheDocument();
  expect(global.fetch).not.toHaveBeenCalled();

  await act(async () => {
    await runQueued();
  });

  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("No data in this time range");

  const onMessage = subscribeToTopic.mock.calls.at(-1)[1];
  const publishPoint = (timestamp) => {
    act(() => {
      onMessage(
        "pioreactor/unit1/exp1/temperature_automation/temperature",
        JSON.stringify({ timestamp: new Date(timestamp).toISOString(), temperature: 32 }),
        { retain: false },
      );
      jest.advanceTimersByTime(5000);
    });
  };

  publishPoint(Date.now() - 2 * 60 * 60 * 1000);
  expect(screen.getByRole("status")).toHaveTextContent("No data in this time range");

  publishPoint(Date.now());
  expect(getRenderedPoints().map((point) => point.y)).toEqual([32]);
  expect(screen.queryByText("No data in this time range")).not.toBeInTheDocument();
});

test("switching ranges clears the old empty message while history loads", async () => {
  let loadHistory;
  const scheduleHistory = (_element, load) => {
    loadHistory = load;
  };
  const { rerender, props } = renderChart({ lookback: 1, scheduleHistory, showEmptyTimeRangeMessage: true });
  await act(async () => { await loadHistory(); });
  expect(screen.getByText("No data in this time range")).toBeInTheDocument();

  global.fetch.mockResolvedValueOnce({
    ok: true,
    json: async () => ({ series: ["unit1"], data: [[{ x: formatServerTimestamp(Date.now()), y: 3 }]] }),
  });
  rerender(<Chart {...props} lookback={12} />);
  expect(screen.getByRole("progressbar")).toBeInTheDocument();
  expect(screen.queryByText("No data in this time range")).not.toBeInTheDocument();

  await act(async () => { await loadHistory(); });
  expect(getRenderedPoints()).toHaveLength(1);
  expect(screen.queryByText("No data in this time range")).not.toBeInTheDocument();
});

test("a failed history response does not show the empty-range message", async () => {
  let loadHistory;
  const scheduleHistory = (_element, load) => {
    loadHistory = load;
  };
  renderChart({ lookback: 1, scheduleHistory, showEmptyTimeRangeMessage: true });
  global.fetch.mockResolvedValueOnce({
    ok: false,
    status: 503,
    json: async () => ({ series: [], data: [] }),
  });

  const log = jest.spyOn(console, "log").mockImplementation(() => {});
  try {
    await act(async () => { await loadHistory(); });
  } finally {
    log.mockRestore();
  }

  expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
  expect(screen.queryByText("No data in this time range")).not.toBeInTheDocument();
});

test("does not refetch history when the color map identity changes", async () => {
  const { rerender, props } = renderChart({ unit: "unit1", unitsColorMap: { unit1: "#000" } });

  await waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(1));
  rerender(<Chart {...props} unitsColorMap={{ unit1: "#000" }} />);
  rerender(<Chart {...props} unitsColorMap={{ unit1: "#000" }} />);

  expect(global.fetch).toHaveBeenCalledTimes(1);
});

test("repeated thinning keeps coverage of history while live points keep arriving", () => {
  const maxPoints = 2800;
  const targetPoints = maxPoints / 2;
  // Server history: 1,400 evenly sampled points, then live points one at a time, flushed in batches.
  let data = Array.from({ length: 1400 }, (_, x) => ({ x, y: x }));
  for (let batchStart = 1400; batchStart < 30000; batchStart += 10) {
    const batch = Array.from({ length: 10 }, (_, offset) => ({ x: batchStart + offset, y: batchStart + offset }));
    data = thinSeriesData(data.concat(batch), maxPoints);
    expect(data.length).toBeLessThanOrEqual(maxPoints);
  }

  const xs = data.map((point) => point.x);
  expect(xs[0]).toBe(0);
  expect(xs.at(-1)).toBe(29999);
  expect(xs.every((x, i) => i === 0 || x > xs[i - 1])).toBe(true);

  // History covers ~4.7% of the span, so it should keep roughly that share of the grid, not one point.
  expect(xs.filter((x) => x < 1400).length).toBeGreaterThanOrEqual(60);

  // No stretch of the interval, old or new, is left much sparser than the grid spacing.
  const gridSpacing = 29999 / (targetPoints - 1);
  const maxGap = Math.max(...xs.slice(1).map((x, i) => x - xs[i]));
  expect(maxGap).toBeLessThanOrEqual(2 * gridSpacing);
});

test("thinning leaves series within budget untouched", () => {
  const data = [{ x: 0, y: 1 }, { x: 1, y: 2 }];
  expect(thinSeriesData(data, 2)).toBe(data);
  expect(thinSeriesData(data, Infinity)).toBe(data);
});

test("numbered unit names keep their own color on non-sensor charts", () => {
  const overviewColors = new ColorCycler(["#111111", "#222222"]);
  expect(resolveUnitColor("unit-1", overviewColors, false)).toBe("#111111");
  expect(resolveUnitColor("unit-2", overviewColors, false)).toBe("#222222");
  expect(resolveUnitColor("unit-1", { "unit-1": "#333333" }, false)).toBe("#333333");
});

test("sensor-partitioned series strip only the sensor suffix", () => {
  const colorMap = { "unit-1": "#111111", "unit-2": "#222222" };
  expect(resolveUnitColor("unit-1-90", colorMap, true)).toBe("#111111");
  expect(resolveUnitColor("unit-2-45", colorMap, true)).toBe("#222222");
});

test("merges live setting changes while history loads and closes the step at shutdown", async () => {
  const start = Date.parse("2026-09-01T00:00:00Z");
  const time = (hour) => new Date(start + hour * 3600000).toISOString();
  const settings = [{ setting: "stirring/target_rpm", label: "Target RPM", stroke: "dashed" }];
  const props = {
    seriesLabel: "Estimated", overlays: settings, unit: "unit1", experiment: "exp1", byDuration: true, experimentStartTime: time(0),
    lookback: 4, client: {}, isLiveChart: true, dataSource: "stirring_rates", chartKey: "speed",
    topic: "stirring/measured_rpm", subscribeToTopic: jest.fn(), unsubscribeFromTopic: jest.fn(),
  };
  let resolveSettings;
  const pending = new Promise((resolve) => { resolveSettings = resolve; });
  global.fetch = jest.fn((url) => Promise.resolve({
    ok: true,
    json: () => url.includes("job_setting_changes") ? pending : Promise.resolve({
      series: ["unit1"], data: [[{ x: time(1), y: 400 }, { x: time(4), y: 490 }]],
    }),
  }));
  const { unmount } = render(<Chart {...props} />);
  await screen.findByTestId("series");
  const [topics, onEvent, key] = props.subscribeToTopic.mock.calls.find(([topics]) => Array.isArray(topics));
  expect(global.fetch).toHaveBeenCalledWith(
    "/api/experiments/exp1/job_setting_changes/stirring/target_rpm?lookback=4&pioreactor_unit=unit1", expect.anything()
  );
  const event = { job_run_id: "run", job_name: "stirring", setting: "target_rpm", timestamp: time(2), value: 500, sequence: 2 };
  await act(async () => {
    onEvent(topics[0], JSON.stringify(event));
    onEvent(topics[1], JSON.stringify({ job_run_id: "run", job_name: "stirring", started_at: time(0), ended_at: time(3) }));
    resolveSettings([
      { ...event, pioreactor_unit: "unit1", timestamp: time(0), sequence: 1, value: 400 },
      { ...event, pioreactor_unit: "unit1" },
    ]);
  });
  expect(screen.getByRole("button", { name: "Estimated" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Target RPM" })).toBeInTheDocument();
  expect(screen.getAllByTestId("series").map((node) => JSON.parse(node.dataset.points))).toContainEqual([
    { x: 1, y: 400 }, { x: 2, y: 500 }, { x: 3, y: 500 },
  ]);
  unmount();
  expect(props.unsubscribeFromTopic).toHaveBeenCalledWith(topics, key);
});

test("unit and line filters compose across measurements, targets and a shared reference", async () => {
  const series = ["demo-1", "demo-2"];
  const time = (hour) => new Date(Date.UTC(2026, 8, 1, hour)).toISOString();
  const data = [380, 680].map((y) => [{ x: time(1), y }, { x: time(2), y }]);
  const changes = series.map((unit, i) => ({
    pioreactor_unit: unit, timestamp: time(0), sequence: 1, job_run_id: unit, value: 400 + 300 * i,
  }));
  global.fetch = jest.fn(async (url) => ({
    ok: true, json: async () => url.includes("job_setting_changes") ? changes : { series, data },
  }));
  render(<Chart experiment="Stirring demo" byDuration experimentStartTime={time(0)} lookback={4}
    dataSource="stirring_rates" chartKey="speed"
    overlays={[
      { setting: "stirring/target_rpm", label: "Target", stroke: "dashed" },
      { value: 0, label: "Zero" },
    ]} />);
  const visible = () => screen.getAllByTestId("series")
    .flatMap((node) => JSON.parse(node.dataset.points).slice(0, 1).map((point) => point.y)).sort();
  const toggle = (name) => fireEvent.click(screen.getByRole("button", { name }));
  await waitFor(() => expect(visible()).toEqual([0, 380, 400, 680, 700]));
  toggle("Zero");
  expect(visible()).toEqual([380, 400, 680, 700]);
  toggle("Target");
  expect(visible()).toEqual([380, 680]);
  toggle("demo-2");
  toggle("Target");
  expect(visible()).toEqual([380, 400]);
  toggle("Measured");
  expect(visible()).toEqual([400]);
  toggle("demo-2");
  expect(visible()).toEqual([400, 700]);
});

test("one shared reference uses displayed units and survives hiding units and measurements", async () => {
  const time = (hour) => new Date(Date.UTC(2026, 8, 1, hour)).toISOString();
  const { subscribeToTopic } = renderChart({
    byDuration: true, yTransformation: "(y) => y * 24",
    overlays: [{ value: 1, label: "Initial OD", stroke: "dotted" }],
  }, {
    series: ["unit1", "unit2"],
    data: [[{ x: time(1), y: 2 }, { x: time(3), y: 3 }], [{ x: time(2), y: 4 }, { x: time(4), y: 5 }]],
  });
  const visible = () => screen.getAllByTestId("series")
    .map((node) => JSON.parse(node.dataset.points)).filter((points) => points.length);
  const baseline = [{ x: 1, y: 1 }, { x: 4, y: 1 }];
  const toggle = (name) => fireEvent.click(screen.getByRole("button", { name }));
  await screen.findByRole("button", { name: "Initial OD" });
  expect(global.fetch).toHaveBeenCalledTimes(1);
  expect(subscribeToTopic).toHaveBeenCalledTimes(1);
  expect(visible()).toHaveLength(3);
  expect(visible()).toContainEqual([{ x: 1, y: 48 }, { x: 3, y: 72 }]);
  toggle("unit1");
  expect(visible()).toContainEqual(baseline);
  toggle("Measured");
  expect(visible()).toEqual([baseline]);
  toggle("Initial OD");
  expect(visible()).toEqual([]);
});
