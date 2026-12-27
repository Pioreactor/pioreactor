import { MemoryRouter } from "react-router";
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

  test("only an empty pump inventory links to the unit's hardware card", () => {
    const controls = (props) => (
      <MemoryRouter>
        <InstalledPumpControls unit="worker1" {...props} />
      </MemoryRouter>
    );
    const {rerender} = render(controls({}));
    expect(screen.queryByRole("link")).toBeNull();
    rerender(controls({error: "Could not access pumps."}));
    expect(screen.getByText("Could not access pumps.")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
    rerender(controls({pumps: []}));
    expect(screen.getByRole("link", {name: "Add a pump in Inventory"})).toHaveAttribute("href", "/inventory/worker1#hardware-card");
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
    expect(url).toContain("/workers/worker1/jobs/run/job_name/pump/");
    expect(JSON.parse(request.body)).toMatchObject({args: ["harvest"], options: {duration: 2, source_of_event: "UI"}});
  });

  test("a named inflow can fill to max without an automation role", () => {
    global.fetch.mockResolvedValue({ ok: true });
    const controls = (volume) => (
      <SnackbarProvider>
        <InstalledPumpControls
          unit="worker1" experiment="experiment1" jobs={{}}
          currentVolumeMl={volume} thresholdMl={18}
          pumps={[{id: "pump_1", name: "water", port: "2", tracking: "inflow"}]}
        />
      </SnackbarProvider>
    );
    const {rerender} = render(controls(17));
    expect(screen.queryByText(/port 2|inflow/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("radio", {name: "Fill to max"}));
    fireEvent.click(screen.getByRole("button", {name: "Start"}));
    const [url, request] = global.fetch.mock.calls[0];
    expect(url).toContain("/jobs/run/job_name/pump/");
    expect(JSON.parse(request.body)).toMatchObject({args: ["water"], options: {continuously: null, source_of_event: "UI"}});
    rerender(controls(18));
    expect(screen.getByRole("button", {name: "Start"})).toBeDisabled();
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
