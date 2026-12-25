import { fireEvent, render, screen } from "@testing-library/react";
import { parseLogMessage, splitTraceback } from "../utils/logMessage";

const mockSelectExperiment = jest.fn();

jest.mock("../providers/ExperimentContext", () => ({
  useExperiment: () => ({
    allExperiments: [{ experiment: "exp1" }],
    selectExperiment: mockSelectExperiment,
  }),
}));

const { MemoryRouter } = require("react-router");
const LogMessage = require("../components/LogMessage").default;

describe("parseLogMessage", () => {
  test("returns plain text when there are no backticks", () => {
    expect(parseLogMessage("stirring is blocking until disconnected.")).toEqual([
      { type: "text", text: "stirring is blocking until disconnected." },
    ]);
  });

  test("classifies spans by the preceding keyword", () => {
    const segments = parseLogMessage(
      "Saved calibration `od-cal-1`, estimator `fusion-1`, for experiment `exp 1` on worker `xr9`."
    );
    expect(segments.filter((segment) => segment.type !== "text")).toEqual([
      { type: "calibration", text: "od-cal-1" },
      { type: "estimator", text: "fusion-1" },
      { type: "experiment", text: "exp 1" },
      { type: "pioreactor", text: "xr9" },
    ]);
  });

  test("classifies plugins by the preceding keyword", () => {
    expect(parseLogMessage("Successfully installed plugin `relay-plugin`.")[1]).toEqual({
      type: "plugin",
      text: "relay-plugin",
    });
  });

  test("accepts plural keywords such as Worker(s)", () => {
    expect(parseLogMessage("Worker(s) `xr1` not found.")[1]).toEqual({ type: "pioreactor", text: "xr1" });
  });

  test("classifies known units and the row experiment without a keyword", () => {
    const segments = parseLogMessage("There exists profile actions for `xr1`, but it's not assigned to `exp1`.", {
      units: new Set(["xr1"]),
      experiment: "exp1",
    });
    expect(segments).toEqual([
      { type: "text", text: "There exists profile actions for " },
      { type: "pioreactor", text: "xr1" },
      { type: "text", text: ", but it's not assigned to " },
      { type: "experiment", text: "exp1" },
      { type: "text", text: "." },
    ]);
  });

  test("renders unknown spans as code", () => {
    expect(parseLogMessage("Executing `pio run stirring`.")[1]).toEqual({ type: "code", text: "pio run stirring" });
  });

  test("keeps messages with unbalanced backticks as plain text", () => {
    const message = "SQL that failed: `SELECT 1` with values `";
    expect(parseLogMessage(message)).toEqual([{ type: "text", text: message }]);
  });
});

describe("LogMessage", () => {
  test.each(["stirring", "media_pump", "alt_media_pump", "waste_pump", "od", "od45", "od90", "od135", "od180"])(
    "links %s calibrations to the logging unit's calibration page",
    (device) => {
      render(
        <MemoryRouter>
          <LogMessage message={`Saved ${device} calibration \`cal #1\`.`} unit="xr1" />
        </MemoryRouter>
      );
      expect(screen.getByRole("link", { name: "cal #1" })).toHaveAttribute(
        "href", `/calibrations/xr1/${device}/cal%20%231`
      );
    }
  );

  test("links the sentence-cased stirring calibration warning", () => {
    render(
      <MemoryRouter>
        <LogMessage message="Stirring calibration `Cal-1` was made at 5.0 V." unit="Pioreactor5" />
      </MemoryRouter>
    );
    expect(screen.getByRole("link", { name: "Cal-1" })).toHaveAttribute(
      "href", "/calibrations/Pioreactor5/stirring/Cal-1"
    );
  });

  test.each([
    ["Saved calibration `cal-1`.", "xr1"],
    ["Saved pump calibration `cal-1`.", "xr1"],
    ["Saved custom_pump calibration `cal-1`.", "xr1"],
    ["Saved stirring calibration `cal-1`.", undefined],
  ])("keeps calibration chips without an exact device or unit as labels: %s", (message, unit) => {
    const { container } = render(
      <MemoryRouter>
        <LogMessage message={message} unit={unit} />
      </MemoryRouter>
    );
    expect(container.querySelector('[data-calibration-name="cal-1"]')).not.toBeNull();
    expect(screen.queryByRole("link", { name: "cal-1" })).toBeNull();
  });

  test("links units mentioned in system messages to inventory", () => {
    render(
      <MemoryRouter>
        <LogMessage message="Updated `leader`." units={new Set(["leader"])} experiment="$experiment" />
      </MemoryRouter>
    );
    expect(screen.getByRole("link", {name: "leader"})).toHaveAttribute("href", "/inventory/leader");
  });

  test("renders entity chips and keeps the surrounding text", () => {
    const { container } = render(
      <MemoryRouter>
        <LogMessage message="Removed calibration `cal-1` from `xr1`." units={new Set(["xr1"])} />
      </MemoryRouter>
    );

    expect(container.querySelector('[data-calibration-name="cal-1"]')).not.toBeNull();
    expect(screen.getByRole("link", { name: "xr1" })).toHaveAttribute("href", "/pioreactors/xr1");
    expect(container.textContent).toBe("Removed calibration cal-1 from xr1.");
  });

  test("links known experiments to their overview and leaves unknown ones as labels", () => {
    render(
      <MemoryRouter>
        <LogMessage message="Moved from experiment `exp1` to experiment `deleted-exp`." />
      </MemoryRouter>
    );

    const experimentLink = screen.getByRole("link", { name: "exp1" });
    expect(experimentLink).toHaveAttribute("href", "/overview");
    fireEvent.click(experimentLink);
    expect(mockSelectExperiment).toHaveBeenCalledWith("exp1");
    expect(screen.queryByRole("link", { name: "deleted-exp" })).toBeNull();
  });

  test("links plugins to the Plugins page for the logging Pioreactor", () => {
    const { container, rerender } = render(
      <MemoryRouter>
        <LogMessage message="Successfully installed plugin `relay-plugin`." unit="xr1" />
      </MemoryRouter>
    );

    expect(container.querySelector('[data-plugin-name="relay-plugin"]')).not.toBeNull();
    expect(screen.getByRole("link", { name: "relay-plugin" })).toHaveAttribute("href", "/plugins/xr1");

    rerender(
      <MemoryRouter>
        <LogMessage message="Successfully installed plugin `relay-plugin`." />
      </MemoryRouter>
    );
    expect(screen.queryByRole("link", { name: "relay-plugin" })).toBeNull();
    expect(container.querySelector('[data-plugin-name="relay-plugin"]')).not.toBeNull();
  });
});

const LGPIO_TRACEBACK = [
  "Skipping LED / button controls: setup failed.",
  "Traceback (most recent call last):",
  '  File "/opt/pioreactor/venv/lib/python3.13/site-packages/pioreactor/background_jobs/monitor.py", line 181, in __init__',
  "    self._setup_GPIO()",
  "    ~~~~~~~~~~~~~~~~^^",
  "ModuleNotFoundError: No module named 'lgpio'",
].join("\n");

describe("splitTraceback", () => {
  test("leaves messages without a traceback alone", () => {
    expect(splitTraceback("Ready.")).toEqual({ summary: "Ready.", exceptionLine: null, traceback: null });
  });

  test("separates the summary, exception line, and a tidied traceback", () => {
    expect(splitTraceback(LGPIO_TRACEBACK)).toEqual({
      summary: "Skipping LED / button controls: setup failed.",
      exceptionLine: "ModuleNotFoundError: No module named 'lgpio'",
      traceback: [
        "Traceback (most recent call last):",
        '  File "pioreactor/background_jobs/monitor.py", line 181, in __init__',
        "    self._setup_GPIO()",
        "ModuleNotFoundError: No module named 'lgpio'",
      ].join("\n"),
    });
  });

  test("omits the exception line when the summary already says it", () => {
    const message = "Found extra property in setting `some_key`.\nTraceback (most recent call last):\n  File \"x.py\", line 1\nValueError: Found extra property in setting `some_key`.";
    expect(splitTraceback(message).exceptionLine).toBeNull();
  });
});

describe("LogMessage tracebacks", () => {
  test("hides the traceback behind a toggle", () => {
    render(
      <MemoryRouter>
        <LogMessage message={LGPIO_TRACEBACK} />
      </MemoryRouter>
    );

    expect(screen.getByText("ModuleNotFoundError: No module named 'lgpio'")).toBeInTheDocument();
    expect(screen.queryByText(/self\._setup_GPIO/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Show traceback" }));
    expect(screen.getByText(/self\._setup_GPIO/)).toBeInTheDocument();
  });

  test("omits the traceback toggle when showTraceback is false", () => {
    render(
      <MemoryRouter>
        <LogMessage message={LGPIO_TRACEBACK} showTraceback={false} />
      </MemoryRouter>
    );

    expect(screen.getByText("ModuleNotFoundError: No module named 'lgpio'")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show traceback" })).toBeNull();
  });
});
