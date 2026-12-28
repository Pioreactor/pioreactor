import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { TextDecoder, TextEncoder } from "util";

global.TextEncoder = TextEncoder;
global.TextDecoder = TextDecoder;

const mockNavigate = jest.fn();
const mockSubscribeToTopic = jest.fn();
const mockUnsubscribeFromTopic = jest.fn();
let mockExperimentMetadata = { experiment: "exp1" };

jest.mock("react-router", () => {
  const actual = jest.requireActual("react-router");
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

jest.mock("../providers/ExperimentContext", () => ({
  useExperiment: () => ({
    experimentMetadata: mockExperimentMetadata,
    allExperiments: [mockExperimentMetadata],
    selectExperiment: jest.fn(),
    setAllExperiments: jest.fn(),
    updateExperiment: jest.fn(),
  }),
}));

jest.mock("notistack", () => ({
  useSnackbar: () => ({
    enqueueSnackbar: jest.fn(),
  }),
}));

jest.mock("material-ui-confirm", () => ({
  useConfirm: () => jest.fn(() => Promise.resolve({ confirmed: true, reason: "confirm" })),
}));

jest.mock("../providers/MQTTContext", () => ({
  useMQTT: () => ({
    client: {},
    subscribeToTopic: mockSubscribeToTopic,
    unsubscribeFromTopic: mockUnsubscribeFromTopic,
  }),
}));

const { MemoryRouter } = require("react-router");
const { default: Pioreactors, AssignPioreactors, PioreactorCard } = require("../Pioreactors");
const { resetDescriptorCaches } = require("../utils/jobs");

const assignmentWorkers = [
  {
    pioreactor_unit: "unit-1",
    experiment: null,
  },
  {
    pioreactor_unit: "unit-2",
    experiment: "exp1",
  },
];

function renderAssignPioreactors() {
  return render(
    <MemoryRouter>
      <AssignPioreactors experiment="exp1" />
    </MemoryRouter>,
  );
}

function renderPioreactors() {
  return render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter>
        <Pioreactors title="Pioreactor ~ Pioreactors" />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

function createDeferred() {
  let resolve;
  const promise = new Promise((resolvePromise) => {
    resolve = resolvePromise;
  });

  return { promise, resolve };
}

function worker(pioreactorUnit) {
  return {
    pioreactor_unit: pioreactorUnit,
    is_active: 1,
    model_name: "pioreactor_40ml",
    model_version: "1.0",
  };
}

function jsonResponse(data) {
  return Promise.resolve({
    ok: true,
    json: async () => data,
  });
}

function sharedConfigResponse() {
  return Promise.resolve({
    ok: true,
    text: async () => "[leds]\nA=shared_led\n",
  });
}

describe("AssignPioreactors", () => {
  beforeEach(() => {
    mockNavigate.mockReset();
    global.fetch = jest.fn((url, options = {}) => {
      if (url === "/api/workers/assignments") {
        return Promise.resolve({
          ok: true,
          json: async () => assignmentWorkers,
        });
      }

      if (url === "/api/experiments/exp1/workers" && options.method === "PUT") {
        return Promise.resolve({
          ok: true,
          json: async () => ({}),
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });
  });

  afterEach(() => {
    jest.resetAllMocks();
  });

  test("selects and reassigns all ten units from another experiment", async () => {
    const workers = Array.from({ length: 10 }, (_, index) => ({
      pioreactor_unit: `unit-${index + 1}`,
      experiment: "exp2",
    }));
    global.fetch.mockImplementation((url) => {
      if (url === "/api/workers/assignments") {
        return jsonResponse(workers);
      }
      return jsonResponse({});
    });
    const currentAssignment = /Currently assigned to exp2$/;
    const pendingReassignment = /Will be unassigned from exp2 and re-assigned to exp1$/;

    renderAssignPioreactors();
    fireEvent.click(screen.getByRole("button", { name: /assign pioreactors/i }));
    const selectAll = await screen.findByRole("checkbox", { name: "Select all" });
    expect(screen.getAllByRole("checkbox", { name: currentAssignment })).toHaveLength(workers.length);

    fireEvent.click(selectAll);
    expect(screen.getAllByRole("checkbox").every((checkbox) => checkbox.checked)).toBe(true);
    expect(screen.getAllByRole("checkbox", { name: pendingReassignment })).toHaveLength(workers.length);

    const unit1 = screen.getByRole("checkbox", { name: /^unit-1 / });
    fireEvent.click(unit1);
    expect(selectAll).not.toBeChecked();
    expect(selectAll).toHaveAttribute("data-indeterminate", "true");
    expect(unit1).toHaveAccessibleName(currentAssignment);

    fireEvent.click(selectAll);
    fireEvent.click(selectAll);
    expect(screen.getAllByRole("checkbox").every((checkbox) => !checkbox.checked)).toBe(true);
    expect(screen.getAllByRole("checkbox", { name: currentAssignment })).toHaveLength(workers.length);

    fireEvent.click(unit1);
    expect(unit1).toHaveAccessibleName(pendingReassignment);

    fireEvent.click(selectAll);
    fireEvent.click(screen.getByRole("button", { name: "Assign 10" }));
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledWith(0));

    const mutations = global.fetch.mock.calls.filter(([, options]) => options?.method);
    expect(mutations).toHaveLength(10);
    expect(mutations.map(([, options]) => JSON.parse(options.body).pioreactor_unit).sort())
      .toEqual(workers.map((worker) => worker.pioreactor_unit).sort());
    mutations.forEach(([url, options]) => {
      expect(url).toBe("/api/experiments/exp1/workers");
      expect(options.method).toBe("PUT");
    });
  });

  test("select all preserves current assignments and only submits new assignments", async () => {
    renderAssignPioreactors();
    fireEvent.click(screen.getByRole("button", { name: /assign pioreactors/i }));
    const selectAll = await screen.findByRole("checkbox", { name: "Select all" });
    expect(selectAll).toHaveAttribute("data-indeterminate", "true");

    fireEvent.click(selectAll);
    expect(screen.getByRole("checkbox", { name: /unit-2/i })).toBeChecked();
    expect(screen.queryByRole("checkbox", { name: /Will be unassigned from/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Assign 1" }));
    await waitFor(() => expect(mockNavigate).toHaveBeenCalledWith(0));

    const mutations = global.fetch.mock.calls.filter(([, options]) => options?.method);
    expect(mutations).toHaveLength(1);
    expect(JSON.parse(mutations[0][1].body)).toEqual({ pioreactor_unit: "unit-1" });
  });

  test("closes and refreshes after successful assignment changes", async () => {
    renderAssignPioreactors();

    fireEvent.click(screen.getByRole("button", { name: /assign pioreactors/i }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /unit-1/i }));
    fireEvent.click(screen.getByRole("button", { name: "Assign 1" }));

    await waitFor(() => {
      expect(mockNavigate).toHaveBeenCalledWith(0);
    });
  });

  test("keeps the dialog open and shows an error when assignment update returns non-OK", async () => {
    global.fetch = jest.fn((url, options = {}) => {
      if (url === "/api/workers/assignments") {
        return Promise.resolve({
          ok: true,
          json: async () => assignmentWorkers,
        });
      }

      if (url === "/api/experiments/exp1/workers" && options.method === "PUT") {
        return Promise.resolve({
          ok: false,
          status: 404,
          statusText: "Not Found",
          json: async () => ({ error: "Worker assignment changed." }),
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });

    renderAssignPioreactors();

    fireEvent.click(screen.getByRole("button", { name: /assign pioreactors/i }));
    fireEvent.click(await screen.findByRole("checkbox", { name: /unit-1/i }));
    fireEvent.click(screen.getByRole("button", { name: "Assign 1" }));

    expect(
      await screen.findByText("Some Pioreactor assignments could not be updated. Please refresh and try again."),
    ).toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: /assign pioreactors/i })).toBeInTheDocument();
    expect(mockNavigate).not.toHaveBeenCalled();
  });
});

describe("Pioreactors unit configuration loading", () => {
  beforeEach(() => {
    mockExperimentMetadata = { experiment: "exp1" };
    resetDescriptorCaches();
    jest.spyOn(console, "error").mockImplementation(() => {});
  });

  afterEach(() => {
    jest.restoreAllMocks();
    jest.resetAllMocks();
  });

  test("distinguishes a worker request failure from an empty assignment list", async () => {
    let failed = true;
    global.fetch = jest.fn(url => {
      if (url === "/api/config/shared") return sharedConfigResponse();
      if (url === "/api/models") return jsonResponse({ models: [] });
      if (url === "/api/experiments/exp1/workers" && failed) return Promise.resolve({ ok: false });
      return jsonResponse([]);
    });

    renderPioreactors();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the Pioreactors");
    expect(screen.queryByText(/No Pioreactors assigned/)).not.toBeInTheDocument();
    failed = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/No Pioreactors assigned/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  test("shows camera self-tests only on detected units in the bulk controls", async () => {
    const selfTestDefinition = {
      job_name: "self_test",
      display_name: "Self-test",
      display: false,
      source: "app",
      published_settings: [
        { key: "all_tests_passed", type: "boolean", display: false },
        { key: "test_pioreactor_HAT_present", type: "boolean", display: false },
        { key: "test_camera_capture", type: "boolean", display: false },
      ],
    };
    global.fetch = jest.fn((url) => {
      if (url === "/api/config/shared") {
        return Promise.resolve({ ok: true, text: async () => "[camera]\nenabled=0\n" });
      }
      if (url === "/api/experiments/exp1/workers") {
        return jsonResponse([worker("unit-1"), worker("unit-2")]);
      }
      if (url === "/api/models") {
        return jsonResponse({ models: [] });
      }
      if (url === "/api/jobs/descriptors" || url.endsWith("/jobs/descriptors")) {
        return jsonResponse([selfTestDefinition]);
      }
      if (url === "/api/settings/descriptors" || url.endsWith("/settings/descriptors")) {
        return jsonResponse([]);
      }
      if (url === "/api/experiments/exp1/unit_labels") {
        return jsonResponse({});
      }
      if (url.startsWith("/api/config/units/")) {
        return jsonResponse({ configs: { "unit-1": {}, "unit-2": {} } });
      }
      if (url === "/api/experiments/exp1/cameras") {
        return jsonResponse({ cameras: {
          "unit-1": { ok: true, value: { detection_status: "detected" } },
          "unit-2": { ok: true, value: { detection_status: "configured_camera_not_detected" } },
        } });
      }
      throw new Error(`Unexpected fetch call: ${url}`);
    });

    renderPioreactors();
    await screen.findAllByText("unit-1");
    expect(global.fetch.mock.calls.some(([url]) => url.endsWith("/cameras"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Control all Pioreactors" }));
    fireEvent.click(screen.getByRole("tab", { name: "Self-test" }));

    const cameraCheck = await screen.findByText("Camera captures an image");
    const unit1Results = cameraCheck.closest(".MuiAccordion-root");
    expect(within(unit1Results).getByText("unit-1")).toBeInTheDocument();
    expect(screen.getAllByText("Camera captures an image")).toHaveLength(1);
    expect(screen.getAllByText("Pioreactor HAT is detected")).toHaveLength(2);
  });

  test("uses one filtered bulk request while preserving unit failures and shared fallback", async () => {
    const workers = [worker("unit-1"), worker("unit-2")];

    global.fetch = jest.fn((url) => {
      if (url === "/api/config/shared") {
        return sharedConfigResponse();
      }
      if (url === "/api/experiments/exp1/workers") {
        return jsonResponse(workers);
      }
      if (url === "/api/models") {
        return jsonResponse({ models: [] });
      }
      if (url === "/api/jobs/descriptors" || url === "/api/settings/descriptors") {
        return jsonResponse([]);
      }
      if (url === "/api/experiments/exp1/unit_labels") {
        return jsonResponse({});
      }
      if (url === "/api/workers/unit-1/jobs/descriptors" || url === "/api/workers/unit-2/jobs/descriptors") {
        return jsonResponse([]);
      }
      if (url === "/api/workers/unit-1/settings/descriptors" || url === "/api/workers/unit-2/settings/descriptors") {
        return jsonResponse([]);
      }
      if (url === "/api/config/units/$broadcast?unit=unit-1&unit=unit-2") {
        return jsonResponse({
          configs: {
            "unit-1": { leds: { A: "unit1_led" } },
            "extra-unit": { leds: { A: "extra_led" } },
          },
          errors: {
            "unit-2": { error: { message: "Could not reach unit-2." } },
            "extra-error": { error: { message: "Could not reach extra-error." } },
          },
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });

    renderPioreactors();

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/config/units/$broadcast?unit=unit-1&unit=unit-2",
      );
    });
    expect(
      global.fetch.mock.calls.filter(([url]) => url.startsWith("/api/config/units/")),
    ).toHaveLength(1);

    expect((await screen.findAllByText("unit-1")).length).toBeGreaterThan(0);
    expect((await screen.findAllByText("unit-2")).length).toBeGreaterThan(0);
    expect(screen.queryByText("extra-unit")).not.toBeInTheDocument();
    expect(console.error).toHaveBeenCalledWith(
      "Fetching unit configuration failed for unit-2:",
      { error: { message: "Could not reach unit-2." } },
    );
    expect(console.error).not.toHaveBeenCalledWith(
      "Fetching unit configuration failed for extra-error:",
      expect.anything(),
    );
  });

  test("ignores an older bulk response after the experiment workers change", async () => {
    const oldConfigRequest = createDeferred();
    const newConfigRequest = createDeferred();

    global.fetch = jest.fn((url) => {
      if (url === "/api/config/shared") {
        return sharedConfigResponse();
      }
      if (url === "/api/experiments/exp1/workers") {
        return jsonResponse([worker("unit-1")]);
      }
      if (url === "/api/experiments/exp2/workers") {
        return jsonResponse([worker("unit-2")]);
      }
      if (url === "/api/models") {
        return jsonResponse({ models: [] });
      }
      if (url === "/api/jobs/descriptors" || url === "/api/settings/descriptors") {
        return jsonResponse([]);
      }
      if (url === "/api/experiments/exp1/unit_labels" || url === "/api/experiments/exp2/unit_labels") {
        return jsonResponse({});
      }
      if (url.endsWith("/jobs/descriptors") || url.endsWith("/settings/descriptors")) {
        return jsonResponse([]);
      }
      if (url === "/api/config/units/$broadcast?unit=unit-1") {
        return oldConfigRequest.promise;
      }
      if (url === "/api/config/units/$broadcast?unit=unit-2") {
        return newConfigRequest.promise;
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });

    const view = renderPioreactors();

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith("/api/config/units/$broadcast?unit=unit-1");
    });

    mockExperimentMetadata = { experiment: "exp2" };
    view.rerender(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <Pioreactors title="Pioreactor ~ Pioreactors" />
        </MemoryRouter>
      </ThemeProvider>,
    );

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith("/api/config/units/$broadcast?unit=unit-2");
    });
    await act(async () => {
      newConfigRequest.resolve({
        ok: true,
        json: async () => ({ configs: { "unit-2": { leds: { A: "new_led" } } }, errors: {} }),
      });
    });

    expect((await screen.findAllByText("unit-2")).length).toBeGreaterThan(0);

    await act(async () => {
      oldConfigRequest.resolve({
        ok: true,
        json: async () => ({
          configs: { "unit-1": { leds: { A: "old_led" } } },
          errors: { "unit-1": { error: { message: "Stale unit-1 failure." } } },
        }),
      });
    });

    await waitFor(() => {
      expect((screen.getAllByText("unit-2")).length).toBeGreaterThan(0);
      expect(console.error).not.toHaveBeenCalledWith(
        "Fetching unit configuration failed for unit-1:",
        expect.anything(),
      );
    });
  });
});

describe("PioreactorCard live-update flash", () => {
  beforeEach(() => {
    resetDescriptorCaches();
    mockSubscribeToTopic.mockClear();
    mockUnsubscribeFromTopic.mockClear();
    global.fetch = jest.fn((url) => {
      if (url === "/api/workers/unit-1/jobs/descriptors") {
        return Promise.resolve({
          ok: true,
          json: async () => ([
            {
              job_name: "stirring",
              display_name: "Stirring",
              display: true,
              description: "Stirring control",
              source: "app",
              published_settings: [
                {
                  key: "target_rpm",
                  type: "numeric",
                  display: true,
                  default: 0,
                  unit: "rpm",
                  label: "Target RPM",
                },
              ],
            },
          ]),
        });
      }

      if (url === "/api/workers/unit-1/settings/descriptors") {
        return Promise.resolve({ ok: true, json: async () => [] });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });
  });

  afterEach(() => {
    jest.resetAllMocks();
  });

  test("loads the selected unit's pumps only when its dialog opens", async () => {
    render(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <PioreactorCard unit="unit-1" experiment="experiment-1" isUnitActive config={{PWM: {}, leds: {}}} />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const button = await screen.findByRole("button", {name: "Pumps"});
    expect(global.fetch).not.toHaveBeenCalledWith("/api/workers/unit-1/pumps", expect.anything());
    global.fetch.mockResolvedValueOnce({ok: true, json: async () => ({pumps: [], ports: ["2"]})});
    fireEvent.click(button);
    expect(await screen.findByText("No pumps installed.")).toBeInTheDocument();
    expect(global.fetch).toHaveBeenCalledWith("/api/workers/unit-1/pumps", expect.anything());
    fireEvent.click(screen.getByRole("button", {name: "Add pump"}));
    expect(await screen.findByRole("button", {name: "Peristaltic"})).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", {name: "Close"}));
    await waitFor(() => expect(screen.getByRole("button", {name: "Add pump"})).toBeVisible());
    fireEvent.click(screen.getByRole("button", {name: "Close"}));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  test("subscribes only to monitor state telemetry", async () => {
    render(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <PioreactorCard
            unit="unit-1"
            experiment="experiment-1"
            isUnitActive={true}
            config={{ PWM: {}, leds: {} }}
            initialLabel="Unit 1"
          />
        </MemoryRouter>
      </ThemeProvider>,
    );

    await waitFor(() => {
      expect(mockSubscribeToTopic.mock.calls.some((call) => call[2] === "PioreactorCardMonitor")).toBe(true);
    });
    const monitorSubscription = mockSubscribeToTopic.mock.calls.find(
      (call) => call[2] === "PioreactorCardMonitor",
    );

    expect(monitorSubscription[0]).toEqual(["pioreactor/unit-1/$experiment/monitor/$state"]);
  });

  test("keeps hydration and rounded repeats quiet, then flashes visible live changes", async () => {
    render(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <PioreactorCard
            unit="unit-1"
            experiment="experiment-1"
            isUnitActive={true}
            config={{ PWM: {}, leds: {} }}
            initialLabel="Unit 1"
          />
        </MemoryRouter>
      </ThemeProvider>,
    );

    await waitFor(() => {
      expect(mockSubscribeToTopic.mock.calls.some((call) => call[2] === "PioreactorCardDynamic")).toBe(true);
    });
    const dynamicSubscription = mockSubscribeToTopic.mock.calls.find(
      (call) => call[2] === "PioreactorCardDynamic",
    );
    const onMessage = dynamicSubscription[1];
    const statePillBeforeHydration = screen.getByText("Off");
    const settingPillBeforeHydration = screen.getByText("0 rpm");

    act(() => {
      onMessage(
        "pioreactor/unit-1/experiment-1/stirring/$state",
        Buffer.from("ready"),
        { retain: true },
      );
      onMessage(
        "pioreactor/unit-1/experiment-1/stirring/target_rpm",
        Buffer.from("100"),
        { retain: false },
      );
    });

    expect(screen.getByText("On")).toBe(statePillBeforeHydration);
    expect(screen.getByText("100 rpm")).toBe(settingPillBeforeHydration);

    act(() => {
      onMessage(
        "pioreactor/unit-1/experiment-1/stirring/target_rpm",
        Buffer.from("100.001"),
        { retain: false },
      );
    });
    expect(screen.getByText("100 rpm")).toBe(settingPillBeforeHydration);

    act(() => {
      onMessage(
        "pioreactor/unit-1/experiment-1/stirring/$state",
        Buffer.from("sleeping"),
        { retain: false },
      );
      onMessage(
        "pioreactor/unit-1/experiment-1/stirring/target_rpm",
        Buffer.from("101"),
        { retain: false },
      );
    });

    await waitFor(() => {
      expect(screen.getByText("Paused")).not.toBe(statePillBeforeHydration);
      expect(screen.getByText("101 rpm")).not.toBe(settingPillBeforeHydration);
    });
    const flashedStatePill = screen.getByText("Paused");
    const flashedSettingPill = screen.getByText("101 rpm");

    act(() => {
      onMessage(
        "pioreactor/unit-1/experiment-1/stirring/$state",
        Buffer.from("sleeping"),
        { retain: false },
      );
      onMessage(
        "pioreactor/unit-1/experiment-1/stirring/target_rpm",
        Buffer.from("101"),
        { retain: false },
      );
    });

    expect(screen.getByText("Paused")).toBe(flashedStatePill);
    expect(screen.getByText("101 rpm")).toBe(flashedSettingPill);
  });
});
