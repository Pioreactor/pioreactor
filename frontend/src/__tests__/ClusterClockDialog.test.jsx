import { fireEvent, render, screen } from "@testing-library/react";
import ClusterClockDialog from "../components/ClusterClockDialog";

import { MemoryRouter } from "react-router";

const originalFetch = global.fetch;
afterEach(() => {
  global.fetch = originalFetch;
  jest.restoreAllMocks();
});

test("shows the workers that failed to sync after the leader clock was set", async () => {
  jest.spyOn(console, "error").mockImplementation(() => {});
  const responses = {
    "/api/units/$broadcast/system/utc_clock": { result_url_path: "/clock-read" },
    "/clock-read": { status: "succeeded", result: { leader: {ok: true, value: {}}, healthy: {ok: true, value: {}} } },
    "/api/system/utc_clock": { result_url_path: "/clock-update" },
    "/clock-update": {
      status: "succeeded",
      result: {
        healthy: { ok: true, value: true },
        offline: { ok: false, error: { message: "Unit unreachable" } },
        older: { ok: true, value: false },
      },
    },
  };
  global.fetch = jest.fn(async (url) => ({ ok: true, status: 200, json: async () => responses[url] }));

  render(<MemoryRouter><ClusterClockDialog open onClose={jest.fn()} /></MemoryRouter>);
  await screen.findByRole("table");
  expect(screen.getByRole("link", {name: "leader"})).toHaveAttribute("href", "/inventory/leader");
  expect(screen.getByRole("link", {name: "healthy"})).toHaveAttribute("href", "/inventory/healthy");
  fireEvent.click(screen.getByRole("button", { name: "Update clocks" }));

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Clock sync failed on offline, older.");
  expect(alert).not.toHaveTextContent("healthy");
});
