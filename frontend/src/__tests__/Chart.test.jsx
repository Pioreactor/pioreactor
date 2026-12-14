import { act, render, screen, waitFor } from "@testing-library/react";
import dayjs from "dayjs";
import customParseFormat from "dayjs/plugin/customParseFormat";
import utc from "dayjs/plugin/utc";

dayjs.extend(utc);
// The Overview also loads this plugin through the event log dialog.
dayjs.extend(customParseFormat);

jest.mock("victory", () => {
  const MockVictoryComponent = ({ children }) => <div>{children}</div>;
  const MockVictoryGroup = ({ children, data }) => (
    <div data-testid="series" data-points={JSON.stringify(data)}><div data-testid="series-data">{JSON.stringify(data)}</div>{children}</div>
  );

  return {
    VictoryAxis: ({ dependentAxis, domain }) => dependentAxis ? <div data-testid="y-domain">{JSON.stringify(domain)}</div> : null,
    VictoryChart: MockVictoryComponent,
    VictoryGroup: MockVictoryGroup,
    VictoryLabel: MockVictoryComponent,
    VictoryLegend: ({ data }) => <div>{data.map(({ name }) => <span key={name}>{name}</span>)}</div>,
    VictoryLine: MockVictoryComponent,
    VictoryScatter: ({ name }) => <div>{name}</div>,
    VictoryTooltip: MockVictoryComponent,
    VictoryVoronoiContainer: MockVictoryComponent,
    VictoryTheme: jest.requireActual("victory").VictoryTheme,
    TextSize: jest.requireActual("victory").TextSize,
    createContainer: () => MockVictoryComponent,
  };
});

import Chart, { resolveUnitColor, thinSeriesData } from "../components/Chart";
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
  expect(subscribeToTopic).toHaveBeenCalledWith("pioreactor/unit1/exp1/temperature", expect.any(Function), "Chart");

  rerender(<Chart {...props} unit="unit2" />);

  expect(unsubscribeFromTopic).toHaveBeenCalledWith("pioreactor/unit1/exp1/temperature", "Chart");
  await waitFor(() =>
    expect(subscribeToTopic).toHaveBeenCalledWith("pioreactor/unit2/exp1/temperature", expect.any(Function), "Chart"),
  );

  unmount();
  expect(unsubscribeFromTopic).toHaveBeenCalledWith("pioreactor/unit2/exp1/temperature", "Chart");
});

test("uses the wildcard unit in overview chart topics", async () => {
  const { subscribeToTopic } = renderChart();

  await waitFor(() => expect(subscribeToTopic).toHaveBeenCalled());
  expect(subscribeToTopic).toHaveBeenCalledWith("pioreactor/+/exp1/temperature", expect.any(Function), "Chart");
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


test("keeps small reflectance values visible instead of rounding to zero", () => {
  const { formatChartValue } = require("../utils/chartValues.js");
  expect(formatChartValue(7.45279e-7, 3)).toBe("7.45e-7");
  expect(formatChartValue(0.125, 3)).toBe("0.125");
});

test.each([false, true].flatMap((historical) => [0, 45, 90, 135, 180].map((angle) => [historical, angle, undefined]).concat([[historical, null, "ir_b"], [historical, 90, "ir_a"]])))
("uses recorded geometry despite REF config (history=%s, angle=%s)", async (historical, angle, signal) => {
  const history = historical ? {
    series: ["unit1-1"],
    data: [[{ x: "2026-09-01T01:00:00Z", y: 7.45279e-7, angle, signal }]],
  } : { series: [], data: [] };
  const { subscribeToTopic } = renderChart({
    chartKey: "optical_density", dataSource: "od_readings", topic: "od_reading/od1",
    payloadKey: "od", isPartitionedBySensor: true,
    config: { "od_config.photodiode_channel": { "1": "REF" } },
    yAxisDomain: [0.001, 0.05],
  }, history);
  await waitFor(() => expect(subscribeToTopic).toHaveBeenCalled());
  await act(async () => {});
  if (!historical) {
    const callback = subscribeToTopic.mock.calls.at(-1)[1];
    jest.useFakeTimers();
    act(() => callback("pioreactor/unit1/exp1/od_reading/od1", JSON.stringify({
      calibrated: 0, od: 7.45279e-7, signal, angle: angle == null ? null : String(angle), timestamp: "2026-09-01T01:00:00Z",
    }), { retain: false }));
    act(() => jest.advanceTimersByTime(5000));
    jest.useRealTimers();
  }
  await waitFor(() => expect(screen.getByTestId("series-data").textContent).toContain("7.45279e-7"));
  expect(screen.getByTestId("y-domain").textContent).toBe("null");
  expect(screen.getByText(`unit1-${signal ?? `${angle}°`}`)).toBeTruthy();
});


test("keeps historical geometry changes and mixed units separate", async () => {
  renderChart({
    chartKey: "optical_density", dataSource: "od_readings", topic: "od_reading/od1",
    payloadKey: "od", isPartitionedBySensor: true,
  }, {
    series: ["unit1-1", "unit2-1"],
    data: [
      [{ x: "2026-09-01T01:00:00Z", y: 0.1, angle: 45 },
       { x: "2026-09-01T02:00:00Z", y: 0.2, angle: 135 }],
      [{ x: "2026-09-01T01:00:00Z", y: 7e-7, angle: 0 }],
    ],
  });
  await waitFor(() => expect(screen.getAllByTestId("series-data")).toHaveLength(3));
  for (const name of ["unit1-45°", "unit1-135°", "unit2-0°"]) {
    expect(screen.getByText(name)).toBeTruthy();
  }
});

test("labels unmatched raw history by channel without guessing geometry", async () => {
  renderChart({
    chartKey: "raw_optical_density", dataSource: "raw_od_readings", topic: "od_reading/raw_od1",
    payloadKey: "od", isPartitionedBySensor: true, unit: "unit1",
    config: { "od_config.photodiode_channel": { "1": "90" } },
  }, {
    series: ["unit1-1"],
    data: [[{ x: "2026-09-01T01:00:00Z", y: 0.1, angle: null }]],
  });
  await waitFor(() => expect(screen.getByText("unit1-channel 1")).toBeTruthy());
});
