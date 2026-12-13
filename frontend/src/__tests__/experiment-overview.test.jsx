import { act, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";

jest.mock("../providers/ExperimentContext", () => ({
  useExperiment: jest.fn(),
}));

jest.mock("../providers/MQTTContext", () => ({
  useMQTT: jest.fn(),
}));

jest.mock("../utils/config", () => ({
  getConfig: jest.fn((setCallback) => {
    setCallback({
      "ui.overview.cards": {
        dosings: "1",
      },
      "ui.overview.charts": {
        optical_density: "1",
        temperature: "1",
      },
    });
    return Promise.resolve();
  }),
  getRelabelMap: jest.fn((setCallback) => setCallback({})),
}));

jest.mock("../components/LogTable", () => () => null);
jest.mock("../components/ExperimentSummary", () => () => null);
jest.mock("../components/Chart", () => ({ chartKey }) => <div data-testid="chart">{chartKey}</div>);
jest.mock("../components/ChartPreferencesControl", () => () => null);
jest.mock("../Profiles", () => ({
  RunningProfilesContainer: () => null,
}));
jest.mock("../providers/RunningProfilesContext", () => ({
  RunningProfilesProvider: ({ children }) => children,
}));
jest.mock("../components/TimeControls", () => ({
  TimeFormatSwitch: () => null,
  TimeWindowSwitch: () => null,
}));

const { useExperiment } = require("../providers/ExperimentContext");
const { useMQTT } = require("../providers/MQTTContext");
const { getConfig, getRelabelMap } = require("../utils/config");
const Overview = require("../ExperimentOverview").default;

describe("ExperimentOverview", () => {
  let contextValue;

  beforeEach(() => {
    getConfig.mockImplementation((setCallback) => {
      setCallback({
        "ui.overview.cards": { dosings: "1" },
        "ui.overview.charts": {
          optical_density: "1",
          temperature: "1",
        },
      });
      return Promise.resolve();
    });
    contextValue = {
      experimentMetadata: {
        experiment: "exp1",
        description: "Initial description",
        created_at: "2026-03-01T12:00:00Z",
        started_at: "2026-03-01T12:00:00Z",
        delta_hours: 10,
      },
      updateExperiment: jest.fn(),
    };

    useExperiment.mockImplementation(() => contextValue);
    useMQTT.mockReturnValue({
      client: null,
      subscribeToTopic: jest.fn(),
      unsubscribeFromTopic: jest.fn(),
    });

    global.fetch = jest.fn((url) => {
      if (url === "/api/charts/descriptors") {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve([
            {
              chart_key: "optical_density",
              title: "Optical density",
            },
            {
              chart_key: "temperature",
              title: "Temperature",
            },
          ]),
        });
      }

      if (url.endsWith("/chart_preferences")) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            overview_chart_keys: ["temperature", "optical_density"],
            pioreactor_chart_keys: null,
          }),
        });
      }

      if (url.endsWith("/historical_worker_assignments")) {
        return Promise.resolve({ ok: true, json: async () => [
          { pioreactor_unit: "unit10", is_currently_assigned_to_experiment: 0 },
          { pioreactor_unit: "unit2", is_currently_assigned_to_experiment: 1 },
        ] });
      }
      if (url.includes("/media_rates?")) {
        return Promise.resolve({ ok: true, json: async () => ({ all: { mediaRate: 0, altMediaRate: 0 } }) });
      }
      if (url.endsWith("/workers")) {
        return Promise.resolve({
          ok: true,
          json: () =>
            Promise.resolve([
              {
                pioreactor_unit: "unit2",
                is_active: 1,
              },
            ]),
        });
      }

      throw new Error(`Unexpected fetch: ${url}`);
    });
  });

  afterEach(() => {
    jest.resetAllMocks();
  });

  test("shares assignment history with Dosing and reuses it after a description edit", async () => {
    const { rerender } = render(<Overview title="Pioreactor ~ Overview" />, { wrapper: MemoryRouter });

    const table = await screen.findByRole("table", { name: "media throughput" });
    expect(within(table).getAllByRole("link").map(link => link.textContent)).toEqual(["unit2", "unit10"]);

    contextValue = {
      ...contextValue,
      experimentMetadata: {
        ...contextValue.experimentMetadata,
        description: "Updated description",
      },
    };

    rerender(<Overview title="Pioreactor ~ Overview" />);

    const urls = global.fetch.mock.calls.map(([url]) => url);
    expect(urls.filter(url => url.endsWith("/workers"))).toHaveLength(1);
    expect(urls.filter(url => url.endsWith("/historical_worker_assignments"))).toHaveLength(1);
    expect(getRelabelMap).toHaveBeenCalledTimes(1);
  });

  test("keeps the new experiment's history error when the previous history resolves late", async () => {
    const handleFetch = global.fetch.getMockImplementation();
    let finishOldHistory;
    global.fetch.mockImplementation(url => {
      if (url === "/api/experiments/exp1/historical_worker_assignments") {
        return new Promise(resolve => { finishOldHistory = resolve; });
      }
      if (url === "/api/experiments/exp2/historical_worker_assignments") {
        return Promise.resolve({ ok: false, statusText: "Unavailable" });
      }
      return handleFetch(url);
    });
    const { rerender } = render(<Overview />, { wrapper: MemoryRouter });
    expect(await screen.findByRole("progressbar", { name: "Loading dosing data" })).toBeInTheDocument();
    contextValue.experimentMetadata = { ...contextValue.experimentMetadata, experiment: "exp2" };
    rerender(<Overview />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Unable to load Pioreactor assignment history.");
    await act(async () => finishOldHistory({ ok: true, json: async () => [{ pioreactor_unit: "old-unit" }] }));
    expect(screen.getByRole("alert")).toHaveTextContent("Unable to load Pioreactor assignment history.");
    expect(screen.getAllByTestId("chart")).toHaveLength(2);
  });

  test("renders charts in the saved experiment order", async () => {
    render(<Overview title="Pioreactor ~ Overview" />, { wrapper: MemoryRouter });

    await waitFor(() => expect(screen.getAllByTestId("chart")).toHaveLength(2));
    expect(screen.getAllByTestId("chart").map((chart) => chart.textContent)).toEqual([
      "temperature",
      "optical_density",
    ]);
  });
});
