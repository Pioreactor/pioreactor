import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { TextDecoder, TextEncoder } from "util";
import dayjs from "dayjs";
import utc from "dayjs/plugin/utc";
import customParseFormat from "dayjs/plugin/customParseFormat";

dayjs.extend(utc);

global.TextEncoder = TextEncoder;
global.TextDecoder = TextDecoder;

const { MemoryRouter } = require("react-router");
const LogTableByUnit = require("../components/LogTableByUnit").default;
const LogTable = require("../components/LogTable").default;
const PaginatedLogsTable = require("../components/PaginatedLogsTable").default;

jest.mock("../providers/MQTTContext", () => ({
  useMQTT: jest.fn(),
}));

jest.mock("../components/RecordEventLogDialog", () => ({ onSubmit }) => (
  <button
    onClick={() =>
      onSubmit({
        pioreactor_unit: "unit1",
        experiment: "exp1",
        message: "manual event",
        source: "UI",
        level: "INFO",
        timestamp: "2026-06-01T12:00:00.000Z",
        task: "operator",
      })
    }
  >
    Submit mock log
  </button>
));

const { useMQTT } = require("../providers/MQTTContext");

describe("LogTableByUnit", () => {
  beforeEach(() => {
    global.fetch = jest.fn(() =>
      Promise.resolve({
        ok: true,
        json: () => Promise.resolve([]),
      })
    );
  });

  afterEach(() => {
    jest.clearAllMocks();
  });

  test.each([["$experiment", "/inventory/unit1"], ["exp1", "/pioreactors/unit1"]])(
    "links paginated log rows for %s to the corresponding unit page",
    async (experiment, href) => {
      useMQTT.mockReturnValue({client: null});
      const log = {timestamp: "2026-03-20T17:14:00Z", pioreactor_unit: "unit1", level: "INFO", task: "app", message: "Ready"};
      global.fetch = jest.fn(async () => ({ok: true, json: async () => [log]}));
      render(
        <MemoryRouter>
          <PaginatedLogsTable pioreactorUnit="unit1" experiment={experiment} logLevel="INFO" />
        </MemoryRouter>
      );
      expect(await screen.findByRole("link", {name: "unit1"})).toHaveAttribute("href", href);
    }
  );

  test("subscribes to live debug log topics when level is debug", async () => {
    const subscribeToTopic = jest.fn();
    const unsubscribeFromTopic = jest.fn();

    useMQTT.mockReturnValue({
      client: {},
      subscribeToTopic,
      unsubscribeFromTopic,
    });

    render(
      <MemoryRouter>
        <LogTableByUnit experiment="$experiment" unit="leader" level="debug" />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/workers/leader/experiments/%24experiment/recent_logs?min_level=debug"
      )
    );

    const subscribedTopics = subscribeToTopic.mock.calls.flatMap(([topics]) => topics);

    expect(subscribedTopics).toContain("pioreactor/leader/$experiment/logs/+/debug");
  });

  test("does not subscribe to system logs for a concrete experiment", async () => {
    const subscribeToTopic = jest.fn();
    const unsubscribeFromTopic = jest.fn();

    useMQTT.mockReturnValue({
      client: {},
      subscribeToTopic,
      unsubscribeFromTopic,
    });

    render(
      <MemoryRouter>
        <LogTableByUnit experiment="exp1" unit="unit1" />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/workers/unit1/experiments/exp1/recent_logs?min_level=info"
      )
    );

    const subscribedTopics = subscribeToTopic.mock.calls.flatMap(([topics]) => topics);

    expect(subscribedTopics.some((topic) => topic.includes("/$experiment/"))).toBe(false);
  });

  test("omits URL routing fields from manually submitted log bodies", async () => {
    useMQTT.mockReturnValue({
      client: {},
      subscribeToTopic: jest.fn(),
      unsubscribeFromTopic: jest.fn(),
    });

    render(
      <MemoryRouter>
        <LogTableByUnit experiment="exp1" unit="unit1" />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/workers/unit1/experiments/exp1/recent_logs?min_level=info"
      )
    );
    global.fetch.mockResolvedValue({ ok: true });
    fireEvent.click(screen.getByRole("button", { name: "Submit mock log" }));

    expect(global.fetch).toHaveBeenCalledWith(
      "/api/workers/unit1/experiments/exp1/logs",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          message: "manual event",
          source: "UI",
          level: "INFO",
          timestamp: "2026-06-01T12:00:00.000Z",
          task: "operator",
        }),
      })
    );
  });

  test("re-sorts MQTT log events by timestamp after out-of-order delivery", async () => {
    const subscribeToTopic = jest.fn();
    const unsubscribeFromTopic = jest.fn();

    useMQTT.mockReturnValue({
      client: {},
      subscribeToTopic,
      unsubscribeFromTopic,
    });

    const { container } = render(
      <MemoryRouter>
        <LogTableByUnit experiment="exp1" unit="unit1" />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/workers/unit1/experiments/exp1/recent_logs?min_level=info"
      )
    );

    const onMessage = subscribeToTopic.mock.calls[0][1];

    await act(async () => {
      onMessage(
        "pioreactor/unit1/exp1/logs/app/info",
        Buffer.from(
          JSON.stringify({
            timestamp: "2026-03-23T10:00:01.000Z",
            message: "first live event",
            task: "app",
            level: "info",
          })
        )
      );
    });

    await act(async () => {
      onMessage(
        "pioreactor/unit1/exp1/logs/app/info",
        Buffer.from(
          JSON.stringify({
            timestamp: "2026-03-23T10:00:00.000Z",
            message: "late older event",
            task: "app",
            level: "info",
          })
        )
      );
    });

    await act(async () => {
      onMessage(
        "pioreactor/unit1/exp1/logs/app/info",
        Buffer.from(
          JSON.stringify({
            timestamp: "2026-03-23T10:00:02.000Z",
            message: "newest live event",
            task: "app",
            level: "info",
          })
        )
      );
    });

    const bodyRows = Array.from(container.querySelectorAll("tbody tr"));

    expect(bodyRows).toHaveLength(3);
    expect(bodyRows[0]).toHaveTextContent("newest live event");
    expect(bodyRows[1]).toHaveTextContent("first live event");
    expect(bodyRows[2]).toHaveTextContent("late older event");
    expect(screen.getByText("newest live event")).toBeInTheDocument();
  });

  test("keeps the shared experiment log table sorted after out-of-order MQTT delivery", async () => {
    const subscribeToTopic = jest.fn();
    const unsubscribeFromTopic = jest.fn();

    useMQTT.mockReturnValue({
      client: {},
      subscribeToTopic,
      unsubscribeFromTopic,
    });

    const { container } = render(
      <MemoryRouter>
        <LogTable
          units={["unit1"]}
          byDuration={false}
          experiment="exp1"
          config={{ logging: { ui_log_level: "info" } }}
          relabelMap={{}}
        />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/experiments/exp1/recent_logs?min_level=info"
      )
    );

    expect(subscribeToTopic).toHaveBeenCalledTimes(1);
    expect(subscribeToTopic).toHaveBeenCalledWith(
      [
        "pioreactor/+/exp1/logs/+/info",
        "pioreactor/+/exp1/logs/+/notice",
        "pioreactor/+/exp1/logs/+/warning",
        "pioreactor/+/exp1/logs/+/error",
        "pioreactor/+/exp1/logs/+/critical",
      ],
      expect.any(Function),
      "LogTable"
    );

    const onMessage = subscribeToTopic.mock.calls[0][1];

    await act(async () => {
      onMessage(
        "pioreactor/unit1/exp1/logs/app/info",
        Buffer.from(
          JSON.stringify({
            timestamp: "2026-03-23T10:00:01.000Z",
            message: "first experiment event",
            task: "app",
            level: "info",
          })
        )
      );
    });

    await act(async () => {
      onMessage(
        "pioreactor/unit1/exp1/logs/app/info",
        Buffer.from(
          JSON.stringify({
            timestamp: "2026-03-23T10:00:00.000Z",
            message: "late older experiment event",
            task: "app",
            level: "info",
          })
        )
      );
    });

    await act(async () => {
      onMessage(
        "pioreactor/unit1/exp1/logs/app/info",
        Buffer.from(
          JSON.stringify({
            timestamp: "2026-03-23T10:00:02.000Z",
            message: "newest experiment event",
            task: "app",
            level: "info",
          })
        )
      );
    });

    const bodyRows = Array.from(container.querySelectorAll("tbody tr"));

    expect(bodyRows).toHaveLength(3);
    expect(bodyRows[0]).toHaveTextContent("newest experiment event");
    expect(bodyRows[1]).toHaveTextContent("first experiment event");
    expect(bodyRows[2]).toHaveTextContent("late older experiment event");
  });

  test("subscribes paginated logs to the selected level and above, resubscribing when it changes", async () => {
    const subscribeToTopic = jest.fn();
    const unsubscribeFromTopic = jest.fn();

    useMQTT.mockReturnValue({
      client: {},
      subscribeToTopic,
      unsubscribeFromTopic,
    });

    const infoTopics = ["info", "notice", "warning", "error", "critical"].map(
      (level) => `pioreactor/unit1/exp1/logs/+/${level}`
    );
    const noticeTopics = infoTopics.slice(1);

    const { rerender } = render(
      <MemoryRouter>
        <PaginatedLogsTable
          pioreactorUnit="unit1"
          experiment="exp1"
          relabelMap={{}}
          logLevel="INFO"
        />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/workers/unit1/experiments/exp1/logs?min_level=INFO",
        expect.objectContaining({ signal: expect.any(AbortSignal) })
      )
    );
    expect(subscribeToTopic).toHaveBeenCalledWith(infoTopics, expect.any(Function), "PagLogTable");

    rerender(
      <MemoryRouter>
        <PaginatedLogsTable
          pioreactorUnit="unit1"
          experiment="exp1"
          relabelMap={{}}
          logLevel="NOTICE"
        />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/workers/unit1/experiments/exp1/logs?min_level=NOTICE",
        expect.objectContaining({ signal: expect.any(AbortSignal) })
      )
    );
    expect(unsubscribeFromTopic).toHaveBeenCalledWith(infoTopics, "PagLogTable");
    expect(subscribeToTopic).toHaveBeenLastCalledWith(noticeTopics, expect.any(Function), "PagLogTable");

    const onMessage = subscribeToTopic.mock.calls.at(-1)[1];
    await act(async () => {
      onMessage(
        "pioreactor/unit1/exp1/logs/app/error",
        Buffer.from(
          JSON.stringify({
            timestamp: "2026-03-23T10:00:01.000Z",
            message: "visible error event",
            task: "app",
            level: "error",
          })
        )
      );
    });

    expect(await screen.findByText("visible error event")).toBeInTheDocument();
  });

  test("searches on the server and keeps non-matching live logs out", async () => {
    const subscribeToTopic = jest.fn();
    useMQTT.mockReturnValue({ client: {}, subscribeToTopic, unsubscribeFromTopic: jest.fn() });

    render(
      <MemoryRouter>
        <PaginatedLogsTable pioreactorUnit="unit1" experiment="exp1" relabelMap={{}} logLevel="INFO" search="dosing automation" />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/workers/unit1/experiments/exp1/logs?min_level=INFO&q=dosing%20automation",
        expect.objectContaining({ signal: expect.any(AbortSignal) })
      )
    );
    expect(await screen.findByText('No logs match "dosing automation".')).toBeInTheDocument();

    const onMessage = subscribeToTopic.mock.calls.at(-1)[1];
    const send = (message, task) =>
      onMessage(
        `pioreactor/unit1/exp1/logs/${task}/info`,
        Buffer.from(JSON.stringify({ timestamp: "2026-03-23T10:00:01.000Z", message, task, level: "info" }))
      );
    await act(async () => {
      send("Started stirring", "stirring");
      send("Pump 2 stalled", "dosing_automation");
    });

    expect(await screen.findByText("Pump 2 stalled")).toBeInTheDocument();
    expect(screen.queryByText("Started stirring")).not.toBeInTheDocument();
  });

  test("shows an error until a retry successfully returns no logs", async () => {
    useMQTT.mockReturnValue({ client: null });
    let failed = true;
    global.fetch.mockImplementation(async url => ({
      ok: !failed || !url.includes("/logs?"),
      json: async () => [],
    }));
    render(<MemoryRouter><PaginatedLogsTable experiment="exp1" logLevel="INFO" /></MemoryRouter>);

    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load logs");
    expect(screen.queryByText(/No logs yet/)).not.toBeInTheDocument();
    failed = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/No logs yet/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  test("keeps loaded logs when an older page fails and retries that page", async () => {
    useMQTT.mockReturnValue({ client: null });
    const log = { timestamp: "2026-03-20T17:14:00Z", pioreactor_unit: "unit1", level: "INFO", task: "app" };
    let failed = true;
    global.fetch.mockImplementation(async url => {
      if (!url.includes("/logs?")) return { ok: true, json: async () => [] };
      if (url.includes("skip=100")) {
        if (failed) throw new Error("Network error");
        return { ok: true, json: async () => Array.from({ length: 50 }, (_, i) => ({ ...log, message: "older event " + i })) };
      }
      return { ok: true, json: async () => Array.from({ length: 100 }, (_, i) => ({ ...log, message: "row " + i })) };
    });
    render(<MemoryRouter><PaginatedLogsTable experiment="exp1" logLevel="INFO" /></MemoryRouter>);
    await screen.findByText("row 0");
    fireEvent.click(screen.getByRole("button", { name: "Load older logs" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load older logs");
    expect(screen.getByText("row 0")).toBeInTheDocument();
    failed = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("older event 49")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Load older logs" })).toBeDisabled();
    expect(screen.getByText("row 99")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  test("caps live paginated log rows", async () => {
    const subscribeToTopic = jest.fn();

    useMQTT.mockReturnValue({
      client: {},
      subscribeToTopic,
      unsubscribeFromTopic: jest.fn(),
    });

    const { container } = render(
      <MemoryRouter>
        <PaginatedLogsTable
          pioreactorUnit="unit1"
          experiment="exp1"
          relabelMap={{}}
          logLevel="INFO"
        />
      </MemoryRouter>
    );

    await waitFor(() => expect(subscribeToTopic).toHaveBeenCalled());
    const onMessage = subscribeToTopic.mock.calls.at(-1)[1];

    await act(async () => {
      for (let index = 0; index < 505; index += 1) {
        onMessage(
          "pioreactor/unit1/exp1/logs/app/info",
          Buffer.from(
            JSON.stringify({
              timestamp: "2026-03-23T10:00:00.000Z",
              message: `live event ${index}`,
              task: "app",
              level: "info",
            })
          )
        );
      }
    });

    const bodyRows = container.querySelectorAll("tbody tr");
    expect(bodyRows).toHaveLength(500);
    expect(bodyRows[0]).toHaveTextContent("live event 504");
    expect(bodyRows[499]).toHaveTextContent("live event 5");
  });

  test("shows valid times for live and millisecond-free paginated log rows", async () => {
    // The Logs page loads customParseFormat (via RecordEventLogDialog), which makes formatted parsing strict.
    dayjs.extend(customParseFormat);
    const subscribeToTopic = jest.fn();

    useMQTT.mockReturnValue({
      client: {},
      subscribeToTopic,
      unsubscribeFromTopic: jest.fn(),
    });
    global.fetch.mockImplementation((url) =>
      Promise.resolve({
        ok: true,
        json: () =>
          Promise.resolve(
            url.startsWith("/api/workers/unit1/")
              ? [{ timestamp: "2026-03-20T17:14:00Z", pioreactor_unit: "unit1", level: "INFO", message: "stored event", task: "app" }]
              : []
          ),
      })
    );

    const { container } = render(
      <MemoryRouter>
        <PaginatedLogsTable pioreactorUnit="unit1" experiment="exp1" relabelMap={{}} logLevel="INFO" />
      </MemoryRouter>
    );

    await waitFor(() => expect(screen.getByText("stored event")).toBeInTheDocument());
    const onMessage = subscribeToTopic.mock.calls.at(-1)[1];
    await act(async () => {
      onMessage(
        "pioreactor/unit1/exp1/logs/app/info",
        Buffer.from(
          JSON.stringify({ timestamp: "2026-03-23T10:00:00.000Z", message: "live event", task: "app", level: "info" })
        )
      );
    });

    const bodyRows = Array.from(container.querySelectorAll("tbody tr"));
    expect(bodyRows).toHaveLength(2);
    bodyRows.forEach((row) => expect(row).not.toHaveTextContent("Invalid Date"));
    expect(bodyRows[0]).toHaveTextContent(dayjs.utc("2026-03-23T10:00:00.000Z").local().format("YYYY-MM-DD HH:mm:ss"));
    expect(bodyRows[1]).toHaveTextContent(dayjs.utc("2026-03-20T17:14:00Z").local().format("YYYY-MM-DD HH:mm:ss"));
  });
});
