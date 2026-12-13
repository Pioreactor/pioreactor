import { fireEvent, render, screen } from "@testing-library/react";
import ClusterClockDialog from "../components/ClusterClockDialog";

jest.mock("react-router", () => ({
  Link: ({ children }) => <span>{children}</span>,
}));

const originalFetch = global.fetch;
afterEach(() => {
  global.fetch = originalFetch;
  jest.restoreAllMocks();
});

test("shows the workers that failed to sync after the leader clock was set", async () => {
  jest.spyOn(console, "error").mockImplementation(() => {});
  const responses = {
    "/api/units/$broadcast/system/utc_clock": { result_url_path: "/clock-read" },
    "/clock-read": { status: "succeeded", result: {} },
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

  render(<ClusterClockDialog open onClose={jest.fn()} leaderHostname="leader" />);
  await screen.findByRole("table");
  fireEvent.click(screen.getByRole("button", { name: "Update clocks" }));

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Clock sync failed on offline, older.");
  expect(alert).not.toHaveTextContent("healthy");
});
