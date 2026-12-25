import InstalledPumpControls from "../components/InstalledPumpControls";
import { fireEvent, render, screen } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import ActionLEDForm from "../components/ActionLEDForm";

describe("Hardware action forms", () => {
  const originalFetch = global.fetch;

  beforeEach(() => {
    global.fetch = jest.fn();
  });

  afterEach(() => {
    global.fetch = originalFetch;
  });

  test("independent pumps submit their own name and duration", () => {
    global.fetch.mockResolvedValue({ ok: true });
    render(
      <SnackbarProvider>
        <InstalledPumpControls
          unit="worker1" experiment="experiment1" jobs={{}}
          pumps={[
            {id: "pump_1", name: "feed", port: "2", tracking: "inflow"},
            {id: "pump_2", name: "harvest", port: "3", tracking: "outflow"},
          ]}
        />
      </SnackbarProvider>,
    );
    fireEvent.click(screen.getAllByRole("radio", {name: "Duration"})[1]);
    const durations = screen.getAllByLabelText("Pump duration in seconds");
    expect(durations[0]).toBeDisabled();
    fireEvent.change(durations[1], {target: {value: "2"}});
    fireEvent.click(screen.getAllByRole("button", {name: "Start"})[1]);
    const [url, request] = global.fetch.mock.calls[0];
    expect(url).toContain("/workers/worker1/jobs/run/job_name/run_pump/");
    expect(JSON.parse(request.body).options).toEqual({name: "harvest", duration: 2, source_of_event: "UI"});
  });

  test("rejects malformed LED decimals and submits a valid intensity", () => {
    global.fetch.mockResolvedValue({ ok: true });
    render(
      <SnackbarProvider>
        <ActionLEDForm unit="worker1" experiment="experiment1" channel="A" />
      </SnackbarProvider>,
    );
    const input = screen.getByRole("textbox", { name: /intensity/i });
    const update = screen.getByRole("button", { name: "Update" });

    for (const value of ["12.5.6", "10..5", ".", "101", "-1"]) {
      fireEvent.change(input, { target: { value } });
      expect(update).toBeDisabled();
      expect(input).toHaveAttribute("aria-invalid", "true");
    }
    expect(global.fetch).not.toHaveBeenCalled();

    for (const value of ["0", "100", ".5", "12.5"]) {
      fireEvent.change(input, { target: { value } });
      expect(update).toBeEnabled();
    }
    fireEvent.click(update);
    expect(JSON.parse(global.fetch.mock.calls[0][1].body).options.A).toBe(12.5);
  });

});
