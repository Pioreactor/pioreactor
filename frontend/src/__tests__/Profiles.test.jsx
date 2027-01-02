import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { TextDecoder, TextEncoder } from "util";

global.TextEncoder = TextEncoder;
global.TextDecoder = TextDecoder;

// jsdom doesn't implement Blob.text(), which browsers do
Blob.prototype.text ??= function text() {
  return new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.readAsText(this);
  });
};

const { MemoryRouter, Route, Routes, useLocation } = require("react-router");

const mockStartProfile = jest.fn();
const mockStopProfile = jest.fn();
const mockConfirm = jest.fn();
let mockRunningProfiles = [];

jest.mock("../providers/ExperimentContext", () => ({
  useExperiment: () => ({
    experimentMetadata: { experiment: "exp-1" },
    allExperiments: [{ experiment: "exp-1", description: "", tags: [] }],
    updateExperiment: jest.fn(),
    setAllExperiments: jest.fn(),
  }),
}));

jest.mock("../providers/RunningProfilesContext", () => ({
  RunningProfilesProvider: ({ children }) => <>{children}</>,
  useRunningProfiles: () => ({
    runningProfiles: mockRunningProfiles,
    loading: false,
    stopProfile: mockStopProfile,
    startProfile: mockStartProfile,
  }),
}));

jest.mock("material-ui-confirm", () => ({
  useConfirm: () => mockConfirm,
}));

jest.mock("../components/ManageExperimentMenu", () => () => <div data-testid="manage-experiment-menu" />);
jest.mock("../components/SelectButton", () => ({ onClick, disabled, onChange }) => (
  <>
    <button onClick={onClick} disabled={disabled} type="button">
      Run profile
    </button>
    <button
      onClick={() => onChange({ target: { value: "execute_dry_run" } })}
      type="button"
    >
      Choose dry-run
    </button>
  </>
));
jest.mock("../components/DisplaySourceCode", () => ({ sourceCode }) => <pre>{sourceCode}</pre>);
jest.mock("../components/DisplayProfile", () => ({
  DisplayProfile: ({ data }) => <div>Preview: {data.experiment_profile_name}</div>,
}));

const { Profiles } = require("../Profiles");

const profileSources = {
  "profile-a.yaml": `version: "1.0"
experiment_profile_name: Profile A
metadata:
  author: Alice
`,
  "profile-b.yaml": `version: "1.0"
experiment_profile_name: Profile B
metadata:
  author: Bob
`,
  "profile with space.yaml": `version: "1.0"
experiment_profile_name: Profile With Space
metadata:
  author: Carol
`,
};

const profilesResponse = [
  {
    file: "profile-a.yaml",
    fullpath: "/tmp/profile-a.yaml",
    experimentProfile: { version: "1.0", experiment_profile_name: "Profile A" },
  },
  {
    file: "profile-b.yaml",
    fullpath: "/tmp/profile-b.yaml",
    experimentProfile: { version: "1.0", experiment_profile_name: "Profile B" },
  },
  {
    file: "profile with space.yaml",
    fullpath: "/tmp/profile with space.yaml",
    experimentProfile: { version: "1.0", experiment_profile_name: "Profile With Space" },
  },
];

let recentRunsResponse = [];
let uploadResponse = null;
let listedProfiles = profilesResponse;

function NewProfileLocationState() {
  const location = useLocation();
  return <pre data-testid="new-profile-state">{JSON.stringify(location.state)}</pre>;
}

function renderProfiles(initialEntry = "/experiment-profiles/profile-a.yaml") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/experiment-profiles/new" element={<NewProfileLocationState />} />
        <Route path="/experiment-profiles/:profileFilename" element={<Profiles title="Profiles" />} />
      </Routes>
    </MemoryRouter>,
  );
}

async function chooseProfileAction(name) {
  fireEvent.click(screen.getByRole("button", { name: /more actions for/i }));
  const item = await screen.findByRole("menuitem", { name });
  await waitFor(() => expect(item).not.toHaveAttribute("aria-disabled"));
  fireEvent.click(item);
}

function countFetches(url) {
  return global.fetch.mock.calls.filter(([calledUrl]) => calledUrl === url).length;
}

describe("Profiles", () => {
  beforeEach(() => {
    mockStartProfile.mockReset();
    mockStopProfile.mockReset();
    mockConfirm.mockReset().mockResolvedValue({ confirmed: true, reason: "confirm" });
    mockRunningProfiles = [];
    recentRunsResponse = [];
    uploadResponse = { ok: true };
    listedProfiles = profilesResponse;
    global.fetch = jest.fn((url, options = {}) => {
      if (url === "/api/experiment_profiles" && options.method === "POST") {
        return Promise.resolve(uploadResponse);
      }

      if (url === "/api/experiment_profiles") {
        return Promise.resolve({
          ok: true,
          json: async () => listedProfiles,
        });
      }

      if (url === "/api/experiments/exp-1/experiment_profiles/recent") {
        return Promise.resolve({
          ok: true,
          json: async () => recentRunsResponse,
        });
      }

      if (url === "/api/experiments/exp-1/experiment_profiles/running") {
        return Promise.resolve({
          ok: true,
          json: async () => [],
        });
      }

      if (
        url === "/api/experiment_profiles/profile%20with%20space.yaml"
        && options.method === "DELETE"
      ) {
        return Promise.resolve({ ok: false });
      }

      if (url in {
        "/api/experiment_profiles/profile-a.yaml": true,
        "/api/experiment_profiles/profile-b.yaml": true,
        "/api/experiment_profiles/profile%20with%20space.yaml": true,
      }) {
        const filename = decodeURIComponent(url.split("/").pop());
        return Promise.resolve({
          ok: true,
          text: async () => profileSources[filename],
        });
      }

      throw new Error(`Unexpected fetch: ${url}`);
    });
  });

  test("reuses the loaded profile source for view source and duplicate", async () => {
    renderProfiles();

    await screen.findByText("Preview: Profile A");
    await waitFor(() => expect(countFetches("/api/experiment_profiles/profile-a.yaml")).toBe(1));

    fireEvent.click(screen.getByRole("button", { name: /view source/i }));

    await screen.findByText(/experiment_profile_name: Profile A/);
    expect(countFetches("/api/experiment_profiles/profile-a.yaml")).toBe(1);

    await chooseProfileAction("Duplicate");

    const duplicatedState = JSON.parse((await screen.findByTestId("new-profile-state")).textContent);
    expect(duplicatedState).toEqual({
      initialCode: profileSources["profile-a.yaml"],
      initialFilename: "profile-a_copy",
    });
    expect(countFetches("/api/experiment_profiles/profile-a.yaml")).toBe(1);
  });

  test("changes selection through the route without refetching the profile list", async () => {
    renderProfiles();

    await screen.findByText("Preview: Profile A");
    await waitFor(() => expect(countFetches("/api/experiment_profiles")).toBe(1));

    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(await screen.findByRole("option", { name: "Profile B" }));

    await screen.findByText("Preview: Profile B");
    await waitFor(() => expect(countFetches("/api/experiment_profiles/profile-b.yaml")).toBe(1));

    expect(countFetches("/api/experiment_profiles")).toBe(1);
    expect(countFetches("/api/experiment_profiles/profile-a.yaml")).toBe(1);
  });

  test.each(["cancel", "natural", "unmount"])("does not delete a profile on %s", async (reason) => {
    mockConfirm.mockResolvedValue({ confirmed: false, reason });
    renderProfiles("/experiment-profiles/profile%20with%20space.yaml");
    await screen.findByText("Preview: Profile With Space");

    await chooseProfileAction("Delete");
    await waitFor(() => expect(mockConfirm).toHaveBeenCalled());
    expect(global.fetch.mock.calls.some(([, options]) => options?.method === "DELETE")).toBe(false);
  });

  test.each([
    [false, "cancel"], [false, "natural"], [false, "unmount"], [true, "confirm"],
  ])("stopping a profile requires confirmation: %s / %s", async (confirmed, reason) => {
    mockConfirm.mockResolvedValue({ confirmed, reason });
    mockRunningProfiles = [{
      job_id: "e12d9312-515f-461b-8fc5-22e336b05cf8",
      settings: {
        experiment_profile_name: "Running profile",
        profile_filename: "profile-a.yaml",
        start_time_utc: "2026-10-20T12:00:00Z",
      },
    }];
    renderProfiles();
    await screen.findByText("Preview: Profile A");

    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(mockConfirm).toHaveBeenCalled());
    if (confirmed) {
      expect(mockStopProfile).toHaveBeenCalledWith("e12d9312-515f-461b-8fc5-22e336b05cf8");
    } else {
      expect(mockStopProfile).not.toHaveBeenCalled();
    }
  });

  test("encodes profile filenames when viewing and duplicating profiles", async () => {
    renderProfiles("/experiment-profiles/profile%20with%20space.yaml");

    await screen.findByText("Preview: Profile With Space");
    expect(countFetches("/api/experiment_profiles/profile%20with%20space.yaml")).toBe(1);

    fireEvent.click(screen.getByRole("button", { name: /view source/i }));
    await screen.findByText(/experiment_profile_name: Profile With Space/);

    await chooseProfileAction("Duplicate");

    const duplicatedState = JSON.parse((await screen.findByTestId("new-profile-state")).textContent);
    expect(duplicatedState).toEqual({
      initialCode: profileSources["profile with space.yaml"],
      initialFilename: "profile with space_copy",
    });
    expect(countFetches("/api/experiment_profiles/profile%20with%20space.yaml")).toBe(1);
  });

  test("encodes profile filenames in delete requests", async () => {
    renderProfiles("/experiment-profiles/profile%20with%20space.yaml");

    await screen.findByText("Preview: Profile With Space");
    await chooseProfileAction("Delete");

    await waitFor(() => {
      expect(global.fetch).toHaveBeenCalledWith(
        "/api/experiment_profiles/profile%20with%20space.yaml",
        { method: "DELETE" },
      );
    });
  });

  test("downloads the loaded profile source under its filename", async () => {
    let downloadedBlob = null;
    let downloadedName = null;
    window.URL.createObjectURL = jest.fn((blob) => {
      downloadedBlob = blob;
      return "blob:profile";
    });
    window.URL.revokeObjectURL = jest.fn();
    const clickSpy = jest.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function click() {
      downloadedName = this.getAttribute("download");
    });

    renderProfiles("/experiment-profiles/profile%20with%20space.yaml");
    await screen.findByText("Preview: Profile With Space");
    await chooseProfileAction("Download");

    expect(downloadedName).toBe("profile with space.yaml");
    expect(await downloadedBlob.text()).toBe(profileSources["profile with space.yaml"]);
    expect(countFetches("/api/experiment_profiles/profile%20with%20space.yaml")).toBe(1);
    clickSpy.mockRestore();
  });

  test("uploads a YAML file as a new profile and selects it", async () => {
    const uploadedSource = `version: "1.0"
experiment_profile_name: Uploaded
`;
    profileSources["uploaded.yaml"] = uploadedSource;
    renderProfiles();
    await screen.findByText("Preview: Profile A");

    listedProfiles = [
      {
        file: "uploaded.yaml",
        fullpath: "/tmp/uploaded.yaml",
        experimentProfile: { version: "1.0", experiment_profile_name: "Uploaded" },
      },
      ...profilesResponse,
    ];
    const fetchMock = global.fetch;
    global.fetch = jest.fn((url, options) => (
      url === "/api/experiment_profiles/uploaded.yaml"
        ? Promise.resolve({ ok: true, text: async () => uploadedSource })
        : fetchMock(url, options)
    ));

    fireEvent.change(screen.getByLabelText(/upload profile/i), {
      target: { files: [new File([uploadedSource], "uploaded.yml", { type: "application/x-yaml" })] },
    });

    await screen.findByText("Preview: Uploaded");
    const [, uploadOptions] = fetchMock.mock.calls.find(([, options]) => options?.method === "POST");
    expect(JSON.parse(uploadOptions.body)).toEqual({ body: uploadedSource, filename: "uploaded.yaml" });
    delete profileSources["uploaded.yaml"];
  });

  test("shows upload validation errors and can open the upload in the editor", async () => {
    const uploadedSource = "experiment_profile_name: Broken\n";
    uploadResponse = {
      ok: false,
      headers: { get: () => "application/json" },
      json: async () => ({
        error: "Validation error.",
        diagnostics: [{ severity: "error", message: "Unknown job `foo`.", path: "common.jobs.foo" }],
      }),
    };
    renderProfiles();
    await screen.findByText("Preview: Profile A");

    fireEvent.change(screen.getByLabelText(/upload profile/i), {
      target: { files: [new File([uploadedSource], "broken.yaml")] },
    });

    await screen.findByText("Validation error. Unknown job `foo`. (common.jobs.foo)");

    fireEvent.click(screen.getByRole("button", { name: /open in editor/i }));

    const editorState = JSON.parse((await screen.findByTestId("new-profile-state")).textContent);
    expect(editorState).toEqual({ initialCode: uploadedSource, initialFilename: "broken" });
  });

  test("re-enables the run button when profile start fails", async () => {
    mockStartProfile.mockRejectedValueOnce(new Error("Unable to queue profile"));
    renderProfiles();

    await screen.findByText("Preview: Profile A");

    const runButton = screen.getByRole("button", { name: /run profile/i });
    fireEvent.click(runButton);

    expect(runButton).toBeDisabled();

    await screen.findByText("Unable to queue profile");
    await waitFor(() => expect(runButton).not.toBeDisabled());
  });

  test("re-enables the run button after each successful start", async () => {
    mockStartProfile.mockResolvedValue();
    renderProfiles();

    await screen.findByText("Preview: Profile A");

    const runButton = screen.getByRole("button", { name: /run profile/i });
    fireEvent.click(runButton);

    expect(runButton).toBeDisabled();
    await waitFor(() => expect(runButton).not.toBeDisabled());

    fireEvent.click(runButton);

    expect(runButton).toBeDisabled();
    await waitFor(() => expect(runButton).not.toBeDisabled());
    expect(mockStartProfile).toHaveBeenNthCalledWith(1, "/tmp/profile-a.yaml", "exp-1", false);
    expect(mockStartProfile).toHaveBeenNthCalledWith(2, "/tmp/profile-a.yaml", "exp-1", false);
  });

  test("re-enables the run button after a successful dry-run", async () => {
    mockStartProfile.mockResolvedValueOnce();
    renderProfiles();

    await screen.findByText("Preview: Profile A");

    fireEvent.click(screen.getByRole("button", { name: /choose dry-run/i }));

    const runButton = screen.getByRole("button", { name: /run profile/i });
    fireEvent.click(runButton);

    expect(runButton).toBeDisabled();
    await waitFor(() => expect(runButton).not.toBeDisabled());
    expect(mockStartProfile).toHaveBeenCalledWith("/tmp/profile-a.yaml", "exp-1", true);
  });

  test("renders recent profile runs with UTC timestamps", async () => {
    recentRunsResponse = [
      {
        experiment_profile_name: "Profile A",
        started_at: "2026-01-01T00:00:00.000Z",
      },
    ];

    renderProfiles();

    await screen.findByText("Preview: Profile A");
    await waitFor(() => expect(screen.getAllByText("Profile A").length).toBeGreaterThan(1));
    await screen.findByText(/Dec 31|Jan 1/);
  });
});
