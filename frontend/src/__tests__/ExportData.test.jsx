import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { TextDecoder, TextEncoder } from "util";

global.TextEncoder = TextEncoder;
global.TextDecoder = TextDecoder;

jest.mock("../utils/tasks", () => ({
  fetchTaskResult: jest.fn(),
}));
jest.mock("../providers/ExperimentContext", () => ({
  useExperiment: jest.fn(),
}));

const { MemoryRouter, Route, Routes } = require("react-router");
const { useExperiment } = require("../providers/ExperimentContext");
const { fetchTaskResult } = require("../utils/tasks");
const ExportData = require("../ExportData").default;

function renderExportData(initialEntry = "/export-data") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/export-data" element={<ExportData title="Pioreactor ~ Export data" />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("ExportData", () => {
  let consoleErrorSpy;

  beforeEach(() => {
    consoleErrorSpy = jest.spyOn(console, "error").mockImplementation(() => {});
    fetchTaskResult.mockReset();
    useExperiment.mockReturnValue({
      allExperiments: [{ experiment: "exp-1" }, { experiment: "$experiment" }],
    });

    global.fetch = jest.fn((url) => {
      if (url === "/api/datasets/exportable") {
        return Promise.resolve({
          ok: false,
          status: 400,
          json: async () => ({ error: "Could not read exportable datasets." }),
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });
  });

  afterEach(() => {
    jest.restoreAllMocks();
  });

  test("shows the API error when exportable datasets fail to load", async () => {
    renderExportData();

    expect(await screen.findByText("Could not read exportable datasets.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^export$/i })).toBeDisabled();
    expect(consoleErrorSpy).toHaveBeenCalled();
    expect(global.fetch.mock.calls.some(([url]) => url === "/api/experiments")).toBe(false);
  });

  test("renders the experiments already loaded by the experiment provider", async () => {
    renderExportData();

    fireEvent.mouseDown(screen.getByRole("combobox", { name: /^Experiment/ }));

    expect(await screen.findByRole("option", { name: "exp-1" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "<System>" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "$experiment" })).not.toBeInTheDocument();
    expect(global.fetch.mock.calls.some(([url]) => url === "/api/experiments")).toBe(false);
  });

  test.each([
    ["", true],
    ["&partition_by_unit=true", true],
    ["&partition_by_unit=false", false],
  ])("keeps the partition checkbox and export payload in sync for %s", async (query, initiallyChecked) => {
    global.fetch = jest.fn(async (url) => ({
      ok: true,
      json: async () => url === "/api/datasets/exportable"
        ? [{ dataset_name: "od_readings", display_name: "OD readings", description: "Optical density readings.", source: "app" }]
        : {},
    }));
    fetchTaskResult.mockResolvedValue({ result: { filename: "export.zip" } });
    jest.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    renderExportData(`/export-data?experiment=exp-1&datasets=od_readings${query}`);
    await screen.findByRole("checkbox", { name: "OD readings" });
    const partitionCheckbox = screen.getByRole("checkbox", { name: "One CSV per Pioreactor" });
    expect(partitionCheckbox.checked).toBe(initiallyChecked);

    for (const checked of [!initiallyChecked, initiallyChecked, !initiallyChecked]) {
      fireEvent.click(partitionCheckbox);
      expect(partitionCheckbox.checked).toBe(checked);

      fireEvent.click(screen.getByRole("button", { name: /^export 1$/i }));
      await waitFor(() => {
        expect(screen.getByRole("button", { name: /^export 1$/i })).toBeEnabled();
      });
      const request = fetchTaskResult.mock.calls.at(-1)[1];
      expect(JSON.parse(request.fetchOptions.body).partition_by_unit).toBe(checked);
    }
  });

  test("preserves a comma-containing experiment from the URL", async () => {
    useExperiment.mockReturnValue({
      allExperiments: [{ experiment: "E coli, 37C" }],
    });
    global.fetch = jest.fn((url) => {
      if (url === "/api/datasets/exportable") {
        return Promise.resolve({
          ok: false,
          status: 400,
          json: async () => ({ error: "Could not read exportable datasets." }),
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });

    renderExportData("/export-data?experiment=E%20coli%2C%2037C");

    await waitFor(() => {
      expect(screen.getByRole("combobox", { name: /^Experiment/ })).toHaveTextContent("E coli, 37C");
    });
  });

  test("shows a durable success alert when USB export completes", async () => {
    global.fetch = jest.fn((url) => {
      if (url === "/api/datasets/exportable") {
        return Promise.resolve({
          ok: true,
          json: async () => [
            {
              dataset_name: "od_readings",
              display_name: "OD readings",
              description: "Optical density readings.",
              source: "app",
            },
          ],
        });
      }

      if (url === "/unit_api/usb") {
        return Promise.resolve({
          ok: true,
          json: async () => ({ active_mount: { writable: true } }),
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });
    fetchTaskResult.mockResolvedValue({ result: { filename: "export.zip" } });

    renderExportData();

    fireEvent.mouseDown(await screen.findByRole("combobox", { name: /^Experiment/ }));
    fireEvent.click(await screen.findByRole("option", { name: "exp-1" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: "OD readings" }));

    const selectButtonParts = await screen.findAllByRole("button");
    fireEvent.click(selectButtonParts[1]);
    fireEvent.click(await screen.findByRole("option", { name: "Export to USB" }));
    fireEvent.click(screen.getByRole("button", { name: "Export to USB" }));

    expect(await screen.findByText("Export saved to USB as export.zip.")).toBeInTheDocument();
    await waitFor(() => {
      expect(fetchTaskResult).toHaveBeenCalledWith(
        "/api/datasets/exportable/export-to-usb",
        expect.objectContaining({
          fetchOptions: expect.objectContaining({ method: "POST" }),
        }),
      );
    });
  });

  test("downloads a completed browser export with the returned filename", async () => {
    global.fetch = jest.fn((url) => {
      if (url === "/api/datasets/exportable") {
        return Promise.resolve({
          ok: true,
          json: async () => [
            {
              dataset_name: "od_readings",
              display_name: "OD readings",
              description: "Optical density readings.",
              source: "app",
            },
          ],
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });
    const filename = "export 100% & ready.zip";
    fetchTaskResult.mockResolvedValue({ result: { filename } });
    const originalCreateElement = document.createElement.bind(document);
    let downloadLink;
    jest.spyOn(document, "createElement").mockImplementation((tagName, options) => {
      const element = originalCreateElement(tagName, options);
      if (tagName === "a") {
        downloadLink = element;
      }
      return element;
    });
    jest.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    renderExportData();

    fireEvent.mouseDown(await screen.findByRole("combobox", { name: /^Experiment/ }));
    fireEvent.click(await screen.findByRole("option", { name: "exp-1" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: "OD readings" }));
    fireEvent.click(screen.getByRole("button", { name: /^export 1$/i }));

    await waitFor(() => {
      expect(downloadLink).toBeDefined();
      expect(downloadLink.getAttribute("download")).toBe(filename);
      expect(downloadLink.getAttribute("href")).toBe("/exports/export%20100%25%20%26%20ready.zip");
      expect(downloadLink.click).toHaveBeenCalled();
    });
  });

  test("converts local time filters to UTC before exporting", async () => {
    global.fetch = jest.fn((url) => {
      if (url === "/api/datasets/exportable") {
        return Promise.resolve({
          ok: true,
          json: async () => [
            {
              dataset_name: "od_readings",
              display_name: "OD readings",
              description: "Optical density readings.",
              source: "app",
            },
          ],
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });
    fetchTaskResult.mockResolvedValue({ result: { filename: "export.zip" } });
    jest.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

    renderExportData();

    fireEvent.mouseDown(await screen.findByRole("combobox", { name: /^Experiment/ }));
    fireEvent.click(await screen.findByRole("option", { name: "exp-1" }));
    fireEvent.click(await screen.findByRole("checkbox", { name: "OD readings" }));
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /^Time range/ }));
    fireEvent.click(await screen.findByRole("option", { name: "Custom range" }));
    fireEvent.change(screen.getByLabelText("Start time"), {
      target: { value: "2025-11-02T01:30" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^export 1$/i }));

    await waitFor(() => {
      const request = fetchTaskResult.mock.calls[0][1];
      const body = JSON.parse(request.fetchOptions.body);
      expect(body.experiment).toBe("exp-1");
      expect(body.experiments).toBeUndefined();
      expect(body.start_time).toBe(new Date("2025-11-02T01:30").toISOString());
      expect(body.end_time).toBeNull();
    });
  });
  test("shows the focused dataset's columns", async () => {
    global.fetch = jest.fn((url) => {
      if (url === "/api/datasets/exportable") {
        return Promise.resolve({
          ok: true,
          json: async () => [
            {
              dataset_name: "od_readings",
              display_name: "OD readings",
              description: "Optical density readings.",
              source: "app",
              column_descriptions: { od_reading: "Calibrated optical density.", angle: "Photodiode angle." },
              column_units: { angle: "degrees" },
            },
            {
              dataset_name: "logs",
              display_name: "Pioreactor logs",
              description: "Logs from all Pioreactors.",
              source: "app",
              column_descriptions: { message: "Log message." },
            },
            {
              dataset_name: "flow_rates",
              display_name: "Flow rates",
              description: "From a plugin.",
              source: "flow-plugin",
            },
          ],
        });
      }

      throw new Error(`Unexpected fetch call: ${url}`);
    });

    renderExportData("/export-data?experiment=exp-1&datasets=logs");

    // The first selected dataset is shown in the detail pane.
    expect(await screen.findByRole("heading", { name: "Pioreactor logs" })).toBeInTheDocument();
    expect(screen.getByText("Log message.")).toBeInTheDocument();

    expect(screen.getByRole("button", { name: "Flow rates" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "OD readings" }));
    expect(await screen.findByRole("heading", { name: "OD readings" })).toBeInTheDocument();
    expect(screen.getByText("Photodiode angle. (degrees)")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("checkbox", { name: "OD readings" }));
    expect(screen.getByRole("checkbox", { name: "OD readings" }).checked).toBe(true);
    expect(screen.getByRole("button", { name: /^export 2$/i })).toBeEnabled();
  });
});
