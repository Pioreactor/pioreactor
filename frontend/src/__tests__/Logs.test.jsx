import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

const mockNavigate = jest.fn();
const mockUseParams = jest.fn();
const mockUseExperiment = jest.fn();

jest.mock("react-router", () => {
  const actual = jest.requireActual("react-router");
  return {
    ...actual,
    useNavigate: () => mockNavigate,
    useParams: () => mockUseParams(),
  };
});

jest.mock("../providers/ExperimentContext", () => ({
  useExperiment: () => mockUseExperiment(),
}));

jest.mock("../components/ManageExperimentMenu", () => () => null);
const mockTableProps = jest.fn();
jest.mock("../components/PaginatedLogsTable", () => (props) => {
  mockTableProps(props);
  return null;
});
jest.mock("../utils/config", () => ({
  getRelabelMap: jest.fn(),
}));

const { Link, MemoryRouter } = require("react-router");
const Logs = require("../Logs").default;

function renderLogs() {
  return render(
    <MemoryRouter>
      <Logs title="Pioreactor ~ Logs" />
    </MemoryRouter>,
  );
}

describe("Logs", () => {
  let currentExperimentMetadata;

  beforeEach(() => {
    currentExperimentMetadata = { experiment: "exp-1" };
    mockNavigate.mockReset();
    mockUseParams.mockReturnValue({});
    mockUseExperiment.mockImplementation(() => ({
      experimentMetadata: currentExperimentMetadata,
    }));
    global.fetch = jest.fn(() =>
      Promise.resolve({
        ok: true,
        json: async () => [
          { pioreactor_unit: "unit-1" },
          { pioreactor_unit: "unit-2" },
        ],
      }),
    );
  });

  afterEach(() => {
    jest.resetAllMocks();
  });

  test("passes the search to the table once typing pauses", async () => {
    const user = userEvent.setup();
    renderLogs();

    await user.type(screen.getByRole("textbox", { name: "Search logs" }), "pump");

    await waitFor(() =>
      expect(mockTableProps).toHaveBeenLastCalledWith(expect.objectContaining({ search: "pump" })),
    );
  });

  test("navigation replaces a pending search without reloading worker metadata", async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/logs?q=pump"]}>
        <Link to="/logs?q=heater">Saved search</Link>
        <Logs title="Pioreactor ~ Logs" />
      </MemoryRouter>,
    );
    const input = screen.getByRole("textbox", { name: "Search logs" });
    await user.type(input, "s");
    await user.click(screen.getByText("Saved search"));
    expect(input).toHaveValue("heater");
    expect(mockTableProps).toHaveBeenLastCalledWith(expect.objectContaining({ search: "heater" }));
    expect(global.fetch).toHaveBeenCalledTimes(1);
  });

  test("records a new event against the current unit and experiment", async () => {
    const user = userEvent.setup();
    const { rerender } = renderLogs();

    await waitFor(() => expect(global.fetch).toHaveBeenCalled());
    expect(screen.getByRole("combobox", { name: /^Log level/ })).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: /^Pioreactor/ })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Record event" }));
    await user.click(within(screen.getByRole("dialog")).getAllByRole("combobox")[0]);
    await user.click(await screen.findByRole("option", { name: "unit-1" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    currentExperimentMetadata = { experiment: "exp-2" };
    mockUseParams.mockReturnValue({ pioreactorUnit: "unit-2" });
    rerender(
      <MemoryRouter>
        <Logs title="Pioreactor ~ Logs" />
      </MemoryRouter>,
    );

    await user.click(screen.getByRole("button", { name: "Record event" }));
    await user.type(screen.getByRole("textbox", { name: /message/i }), "Fresh event");
    await user.click(screen.getByRole("button", { name: "Record event" }));

    await waitFor(() =>
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/workers/unit-2/experiments/exp-2/logs",
        expect.objectContaining({ method: "POST" }),
      ),
    );
  });
});
