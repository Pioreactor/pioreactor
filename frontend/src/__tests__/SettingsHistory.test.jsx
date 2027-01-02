import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { getJobDescriptors } from "../utils/jobs";
import SettingsHistory from "../SettingsHistory";

jest.mock("../utils/jobs", () => ({ getJobDescriptors: jest.fn() }));

const mockMQTT = {
  client: { on: jest.fn(), off: jest.fn() },
  subscribeToTopic: jest.fn(),
  unsubscribeFromTopic: jest.fn(),
};
jest.mock("../providers/MQTTContext", () => ({ useMQTT: () => mockMQTT }));

let mockExperiment;
jest.mock("../providers/ExperimentContext", () => ({
  useExperiment: () => ({ allExperiments: [], experimentMetadata: { experiment: mockExperiment } }),
}));
jest.mock("../utils/config", () => ({
  getRelabelMap: (setLabels) => setLabels({ worker1: "Control" }),
}));

const base = {
  job_name: "stirring", setting: "target_rpm", pioreactor_unit: "worker1", job_id: "id",
  timestamp: "2026-12-01T12:00:00Z", unit: "RPM",
};
const data = {
  options: [base],
  total: 3,
  changes: [
    { ...base, sequence: 3, change_type: "removed", has_previous: true, previous_value: 500 },
    { ...base, sequence: 2, change_type: "updated", has_previous: true, previous_value: 0, value: 500 },
    { ...base, sequence: 1, change_type: "initial", value: 0 },
  ],
};

function renderHistory() {
  return <MemoryRouter><SettingsHistory title="Settings history" /></MemoryRouter>;
}

beforeEach(() => {
  mockExperiment = "Trial #1";
  getJobDescriptors.mockResolvedValue([]);
  global.fetch = jest.fn().mockResolvedValue({ ok: true, json: async () => data });
});

test("shows initial and effective values, filters by historical unit, and links to both exports", async () => {
  const user = userEvent.setup();
  render(renderHistory());
  const table = await screen.findByRole("table");
  expect(within(table).getByRole("columnheader", { name: "Time" })).toBeInTheDocument();
  expect(within(table).getAllByRole("link", { name: "Control / worker1" })[0]).toHaveAttribute("href", "/pioreactors/worker1");
  expect(within(table).getAllByRole("row")[1]).toHaveTextContent("500 RPM → Removed");
  expect(within(table).getAllByRole("row")[2]).toHaveTextContent("0 RPM → 500 RPM");
  expect(within(table).getAllByRole("row")[3]).toHaveTextContent("Initial 0 RPM");
  const href = screen.getByRole("link", { name: "Export history" }).getAttribute("href");
  const query = new URL(href, "http://localhost").searchParams;
  expect(query.get("experiment")).toBe("Trial #1");
  expect(query.get("datasets")).toBe("job_setting_changes,job_runs");
  await user.click(screen.getByRole("combobox", { name: /Pioreactor/ }));
  await user.click(screen.getByRole("option", { name: "Control (worker1)" }));
  expect(global.fetch).toHaveBeenLastCalledWith(
    "/api/experiments/Trial%20%231/job_setting_changes?pioreactor_unit=worker1&limit=50",
    expect.anything(),
  );
  await user.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(global.fetch).toHaveBeenLastCalledWith(
    "/api/experiments/Trial%20%231/job_setting_changes?limit=50", expect.anything(),
  );
});

test("does not carry changes into another experiment, and retries errors", async () => {
  const user = userEvent.setup();
  const { rerender } = render(renderHistory());
  await screen.findByRole("table");
  mockExperiment = "Other";
  global.fetch.mockResolvedValueOnce({ ok: false }).mockResolvedValueOnce({
    ok: true, json: async () => ({ options: [], total: 0, changes: [] }),
  });
  rerender(renderHistory());
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load");
  expect(screen.queryByText("Removed")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText(/No settings recorded/)).toBeInTheDocument();
});

test("loads older changes under the standalone header and keeps them after live updates", async () => {
  const user = userEvent.setup();
  const older = { ...base, job_id: "older", sequence: 1, change_type: "initial", value: 250 };
  const newest = { ...base, sequence: 4, change_type: "initial", value: 650 };
  const response = (changes, total) => ({ ok: true, json: async () => ({ ...data, changes, total }) });
  global.fetch.mockResolvedValueOnce(response(data.changes, 4))
    .mockResolvedValueOnce(response([...data.changes, older], 4))
    .mockResolvedValueOnce(response([newest, ...data.changes, older], 5));
  render(renderHistory());
  const table = await screen.findByRole("table");
  expect(screen.getByRole("heading", { name: "Settings history" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Manage experiment" })).toBeInTheDocument();
  expect(screen.queryByText(/Back to experiment logs|Rows per page/i)).not.toBeInTheDocument();
  const button = screen.getByRole("button", { name: "Load older changes" });
  await user.click(button);
  expect(global.fetch).toHaveBeenLastCalledWith(expect.stringContaining("limit=100"), expect.anything());
  expect(table).toHaveTextContent("250 RPM");
  expect(button).toBeDisabled();
  const [, notify] = mockMQTT.subscribeToTopic.mock.calls.at(-1);
  notify();
  await screen.findByText("650 RPM");
  expect(global.fetch).toHaveBeenLastCalledWith(expect.stringContaining("limit=100"), expect.anything());
  expect(table).toHaveTextContent("250 RPM");
  expect(within(table).getAllByRole("row")).toHaveLength(6);
});

test("coalesces MQTT changes and reloads previous values without clearing the table", async () => {
  const { unmount } = render(renderHistory());
  const table = await screen.findByRole("table");
  expect(screen.queryByRole("button", { name: "Refresh" })).not.toBeInTheDocument();
  const [topics, notify, key] = mockMQTT.subscribeToTopic.mock.calls.at(-1);
  expect(topics).toContain("pioreactor/+/Trial #1/events/job_setting_changed");
  const update = { ...base, sequence: 4, change_type: "updated", has_previous: true, previous_value: 500, value: 600 };
  global.fetch.mockResolvedValueOnce({
    ok: true, json: async () => ({ ...data, changes: [update, ...data.changes], total: 4 }),
  });
  jest.useFakeTimers();
  try {
    notify();
    notify();
    await act(async () => { await jest.runOnlyPendingTimersAsync(); });
    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(table).toHaveTextContent("500 RPM → 600 RPM");
    notify();
    unmount();
    await jest.runOnlyPendingTimersAsync();
    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(mockMQTT.unsubscribeFromTopic).toHaveBeenCalledWith(topics, key);
  } finally {
    jest.useRealTimers();
  }
});

test("uses job labels for rows and filters while submitting raw keys", async () => {
  const user = userEvent.setup();
  getJobDescriptors.mockResolvedValue([
    { job_name: "stirring", display_name: "Magnetic stirring", published_settings: [{ key: "target_rpm", label: "Target stir RPM" }] },
    { job_name: "pump", display_name: "Pump", published_settings: [{ key: "target_rpm", label: "Pump speed" }] },
  ]);
  const options = [base, { ...base, job_name: "pump" }];
  global.fetch.mockResolvedValue({ ok: true, json: async () => ({ ...data, options }) });
  render(renderHistory());
  const table = await screen.findByRole("table");
  expect(table).toHaveTextContent("Magnetic stirring");
  expect(table).toHaveTextContent("Target stir RPM");
  await user.click(screen.getByRole("combobox", { name: /Setting/ }));
  await user.click(screen.getByRole("option", { name: "Pump speed / Target stir RPM" }));
  await user.click(screen.getByRole("combobox", { name: /Activity/ }));
  await user.click(screen.getByRole("option", { name: "Magnetic stirring" }));
  expect(screen.getByRole("combobox", { name: /Setting/ })).toHaveTextContent(/^Target stir RPM$/);
  expect(global.fetch).toHaveBeenLastCalledWith(
    expect.stringContaining("setting=target_rpm&job_name=stirring"), expect.anything(),
  );
});

test("falls back to readable keys if descriptors cannot be loaded", async () => {
  getJobDescriptors.mockRejectedValue(new Error("Unavailable"));
  render(renderHistory());
  const table = await screen.findByRole("table");
  expect(table).toHaveTextContent("Stirring");
  expect(table).toHaveTextContent("Target RPM");
});
