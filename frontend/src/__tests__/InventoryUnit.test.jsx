import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { TextDecoder, TextEncoder } from "util";
import { EventEmitter } from "events";

global.TextEncoder = TextEncoder;
global.TextDecoder = TextDecoder;

const mockMQTT = {client: new EventEmitter(), subscribeToTopic: jest.fn(), unsubscribeFromTopic: jest.fn()};
jest.mock("../providers/MQTTContext", () => ({
  useMQTT: () => mockMQTT,
}));

const mockConfirm = jest.fn();
jest.mock("material-ui-confirm", () => ({useConfirm: () => mockConfirm}));
beforeEach(() => {
  mockConfirm.mockReset().mockResolvedValue({confirmed: true, reason: "confirm"});
});

jest.mock("../components/LogTableByUnit", () => ({unit}) => <div>Logs for {unit}</div>);
jest.mock("../components/CalibrationSessionDialog", () => ({onComplete, onClose}) => (
  <button onClick={() => { onComplete(); onClose(); }}>Finish calibration</button>
));

jest.mock("../utils/download", () => ({downloadBlob: jest.fn()}));
const {downloadBlob} = require("../utils/download");
const {MemoryRouter, Routes, Route, useLocation} = require("react-router");
const InventoryUnit = require("../InventoryUnit").default;

function Location() {
  const {pathname, search, hash} = useLocation();
  return <span>{pathname}{search}{hash}</span>;
}

function renderPage(path) {
  const config = {"cluster.topology": {leader_hostname: "leader"}};
  const page = <InventoryUnit config={config}/>;
  render(
    <MemoryRouter initialEntries={[path]}>
      <Location/>
      <Routes>
        <Route path="/leader" element={page}/>
        <Route path="/inventory/:pioreactorUnit" element={page}/>
      </Routes>
    </MemoryRouter>
  );
}

function response(value) {
  return {ok: true, json: async () => value};
}

function setupLeader(workers) {
  global.fetch = jest.fn(async url => {
    if (url.endsWith("/pumps")) return response({pumps: [], ports: ["2","3","4"], hat: "1.5"});
    if (url === "/api/workers") return response(workers);
    if (url === "/api/models") return response({models});
    if (url === "/api/jobs/descriptors") return response([]);
    if (url === "/unit_api/system/path/") return response({dirs: [], files: ["leader.ini"]});
    if (url === "/unit_api/system/ipv4") return response({ipv4_address: "192.168.1.5"});
    if (url === "/unit_api/long_running_jobs/running") return response([]);
    if (url === "/unit_api/system/web_server/status") return response({state: "ready"});
    return response({});
  });
  renderPage("/leader?source=test#usb-card");
}

test("shows the model selector when the leader is also a worker", async () => {
  setupLeader([{pioreactor_unit: "leader", is_active: 1, ...models[0]}]);
  expect(await screen.findByRole("button", {name: "Model"})).toHaveTextContent("Pioreactor 40ml v1.5");
  expect(screen.getByRole("heading", {level: 1})).toHaveTextContent("40");
  fireEvent.click(screen.getByRole("button", {name: "Manage"}));
  expect(await screen.findByRole("menuitem", {name: "Set inactive"})).toBeInTheDocument();
});

test("redirects the leader shortcut and preserves USB deep links", async () => {
  setupLeader([]);
  expect(await screen.findByText("192.168.1.5")).toBeInTheDocument();
  expect(screen.getByText("/inventory/leader?source=test#usb-card")).toBeInTheDocument();
  expect(screen.queryByText("Manage inventory")).toBeNull();
  expect(screen.queryByText("Model and hardware")).toBeNull();
  expect(screen.queryByRole("button", {name: "Self-test"})).toBeNull();
  fireEvent.click(screen.getByRole("button", {name: "Identify"}));
  expect(global.fetch).toHaveBeenCalledWith("/api/workers/leader/blink", {method: "POST"});
  expect(screen.getByText("USB drive")).toBeInTheDocument();
  expect(await screen.findByRole("link", {name: "leader.ini"})).toHaveAttribute("href", "/unit_api/system/path/leader.ini");
  expect(await screen.findByText("mqtt_to_db_streaming")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", {name: "Manage"}));
  expect(await screen.findByRole("menuitem", {name: "Reboot"})).toBeInTheDocument();
  expect(screen.getByRole("menuitem", {name: "Edit configuration"})).toHaveAttribute("href", "/config/leader");
  expect(screen.getByRole("menuitem", {name: "Manage plugins"})).toHaveAttribute("href", "/plugins/leader");
  expect(screen.queryByRole("menuitem", {name: "View calibrations"})).toBeNull();
  expect(screen.queryByRole("menuitem", {name: /Set (in)?active/})).toBeNull();
});

const models = [
  {model_name: "pioreactor_40ml", model_version: "1.5", display_name: "Pioreactor 40ml v1.5", reactor_capacity_ml: 40},
  {model_name: "custom", model_version: "2.0", display_name: "Custom reactor", reactor_capacity_ml: 25, is_contrib: true},
];

function setupWorker(camera = response({detection_status: "detected"}), hat = "1.5", pumps = [], ports = ["2","3","4"]) {
  global.fetch = jest.fn(async url => {
    if (url.endsWith("/pumps")) return response({pumps, ports, hat});
    if (url === "/api/workers") return response([{pioreactor_unit: "worker1", is_active: 1, ...models[0]}]);
    if (url === "/api/models") return response({models});
    if (url === "/api/jobs/descriptors") return response([]);
    if (url === "/api/workers/worker1/camera/experiments/%24experiment/status") return camera;
    if (url === "/api/workers/worker1/is_active") return response({status: "success"});
    if (url === "/api/workers/worker1/model") return response({status: "success"});
    if (url === "/api/units/worker1/system/path/") return response({dirs: ["a #", "restricted"], files: []});
    if (url === "/api/units/worker1/system/path/a%20%23") return response({dirs: [], files: ["test?%.txt"]});
    if (url === "/api/units/worker1/system/path/restricted") return {ok: false, status: 403};
    if (url === "/api/units/worker1/zipped_dot_pioreactor") return {ok: true, blob: async () => new Blob()};
    if (url === "/api/units/worker1/import_zipped_dot_pioreactor") return {ok: true, status: 202};
    if (url.startsWith("/api/units/worker1/")) return response({result_url_path: "/task" + url});
    let value = {total_bytes: 100, available_bytes: 50};
    if (url.endsWith("/ipv4")) value = {ipv4_address: "192.168.1.6"};
    if (url.endsWith("/running")) value = [{job_name: "monitor", experiment: "$experiment"}];
    return response({status: "succeeded", result: {worker1: {ok: true, value}}});
  });
  renderPage("/inventory/worker1");
}

test("links system and hardware shortcuts to the selected worker", async () => {
  setupWorker();
  fireEvent.click(await screen.findByRole("button", {name: "Manage"}));
  expect(await screen.findByRole("menuitem", {name: "Edit configuration"})).toHaveAttribute("href", "/config/worker1");
  expect(screen.getByRole("menuitem", {name: "Manage plugins"})).toHaveAttribute("href", "/plugins/worker1");
  expect(screen.getByRole("menuitem", {name: "View calibrations"})).toHaveAttribute("href", "/calibrations/worker1");
});

test("shows HAT details from the selected unit’s monitor and clears unavailable values", async () => {
  mockMQTT.subscribeToTopic.mockClear();
  setupWorker();
  await screen.findByText("HAT version");
  const [, onMonitor] = mockMQTT.subscribeToTopic.mock.calls.find(
    ([topic]) => topic === "pioreactor/worker1/$experiment/monitor/+",
  );
  const topic = "pioreactor/worker1/$experiment/monitor/versions";
  const serial = "073e1eb4-89ec-4afa-bf8a-c0b4ada1d511";
  act(() => onMonitor(topic, JSON.stringify({hat: "1.3", firmware: "0.6", hat_serial: serial})));
  expect(screen.getByText("1.3")).toBeInTheDocument();
  expect(screen.getByText("0.6")).toBeInTheDocument();
  expect(screen.getByText(serial)).toBeInTheDocument();

  const missing = "00000000-0000-0000-0000-000000000000";
  act(() => onMonitor(topic, JSON.stringify({hat: "", firmware: "", hat_serial: missing})));
  expect(screen.queryByText(missing)).toBeNull();
  expect(screen.queryByText(serial)).toBeNull();
});

test.each([
  [response({detection_status: "detected"}), "Detected"],
  [response({detection_status: "detected", mock: true}), "Simulated"],
])("shows a camera when detected or simulated", async (camera, label) => {
  setupWorker(camera);
  expect(await screen.findByText(label)).toBeInTheDocument();
  expect(screen.getByText("Camera")).toBeInTheDocument();
  expect(screen.queryByText("View snapshots")).toBeNull();
  expect(screen.queryByText("Precision temperature sensor")).toBeNull();
  expect(screen.queryByText("OLED display")).toBeNull();
});

test.each([
  response({detection_status: "configured_camera_not_detected"}),
  response({detection_status: "unknown"}),
  {...response({error: "Offline"}), ok: false},
])("hides Accessories without a camera or self-test results", async camera => {
  setupWorker(camera);
  await screen.findByRole("button", {name: "Model"});
  expect(screen.queryByText("Camera")).toBeNull();
  expect(screen.queryByRole("heading", {name: "Accessories"})).toBeNull();
});

test("shows only retained accessory results for this worker and removes cleared results", async () => {
  mockMQTT.subscribeToTopic.mockClear();
  setupWorker(response({detection_status: "unknown"}));
  await screen.findByRole("button", {name: "Model"});
  const sensor = "pioreactor/worker1/$experiment/self_test/test_mlx90632_is_present";
  const oled = "pioreactor/worker1/$experiment/self_test/test_oled_display_is_present";
  const [topics, publish] = mockMQTT.subscribeToTopic.mock.calls.find(
    ([topics]) => Array.isArray(topics) && topics.includes(sensor),
  );
  expect(topics).toContain(oled);
  act(() => publish(sensor, "1"));
  expect(screen.getByText("Precision temperature sensor")).toBeInTheDocument();
  expect(screen.getByText("Passed")).toBeInTheDocument();
  expect(screen.queryByText("OLED display")).toBeNull();
  act(() => publish(oled, "0"));
  expect(screen.getByText("OLED display")).toBeInTheDocument();
  expect(screen.getByText("Failed")).toBeInTheDocument();
  expect(screen.queryByText("Camera")).toBeNull();
  act(() => publish(sensor, ""));
  expect(screen.queryByText("Precision temperature sensor")).toBeNull();
  expect(screen.getByText("Failed")).toBeInTheDocument();
  act(() => mockMQTT.client.emit("connect"));
  expect(screen.queryByText("Accessories")).toBeNull();
  act(() => publish(oled, "1"));
  expect(screen.getByText("Passed")).toBeInTheDocument();
  act(() => publish(oled, ""));
  expect(screen.queryByText("Accessories")).toBeNull();
});

test("shows one loading indicator per pending resource", async () => {
  global.fetch = jest.fn(url => url === "/api/workers"
    ? Promise.resolve(response([{pioreactor_unit: "worker1"}]))
    : new Promise(() => {}));
  renderPage("/inventory/worker1");
  await screen.findByRole("progressbar", {name: "Loading models"});
  expect(screen.getAllByRole("progressbar").map(bar => bar.getAttribute("aria-label")).sort()).toEqual([
    "Loading USB drives",
    "Loading directory",
    "Loading long-running jobs",
    "Loading models",
    "Loading pumps",
    "Loading system space",
  ]);
});

test("identifies the selected worker and opens its self-test dialog", async () => {
  setupWorker();
  fireEvent.click(await screen.findByRole("button", {name: "Identify"}));
  expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/blink", {method: "POST"});
  fireEvent.click(screen.getByRole("button", {name: "Self-test"}));
  expect(await screen.findByRole("dialog")).toHaveTextContent("worker1");
  expect(global.fetch).toHaveBeenCalledWith(
    "/api/workers/worker1/camera/experiments/%24experiment/status",
    expect.objectContaining({signal: expect.any(AbortSignal)}),
  );
});

test("changes worker status from Manage in either direction", async () => {
  setupWorker();
  for (const [label, value] of [["Set inactive", 0], ["Set active", 1]]) {
    const selfTest = await screen.findByRole("button", {name: "Self-test"});
    await waitFor(() => expect(selfTest.disabled).toBe(Boolean(value)));
    fireEvent.click(await screen.findByRole("button", {name: "Manage"}));
    fireEvent.click(await screen.findByRole("menuitem", {name: label}));
    await waitFor(() => expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/is_active", expect.objectContaining({
      method: "PUT",
      body: JSON.stringify({is_active: value}),
    })));
  }
});

test("changes the model for the selected worker", async () => {
  setupWorker();
  expect(await screen.findByRole("heading", {name: "Model and hardware"})).toBeInTheDocument();
  const model = await screen.findByRole("button", {name: "Model"});
  expect(model).toHaveTextContent("Pioreactor 40ml v1.5");
  fireEvent.click(model);
  fireEvent.click(await screen.findByRole("button", {name: /Custom reactor/}));
  await waitFor(() => expect(model).toHaveTextContent("Custom reactor"));
  expect(await screen.findByRole("heading", {level: 1})).toHaveTextContent("25");
  expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/model", expect.objectContaining({
    method: "PUT",
    body: JSON.stringify({model_name: "custom", model_version: "2.0"}),
  }));
});

test("keeps the previous model when a model change fails", async () => {
  setupWorker();
  const model = await screen.findByRole("button", {name: "Model"});
  fireEvent.click(model);
  global.fetch.mockResolvedValueOnce({ok: false, json: async () => ({error: "Stop activities first."})});
  fireEvent.click(await screen.findByRole("button", {name: /Custom reactor/}));
  await waitFor(() => expect(model).toHaveTextContent("Pioreactor 40ml v1.5"));
});

test("browses worker directories and clears stale files when access is denied", async () => {
  setupWorker();
  fireEvent.click(await screen.findByText("a #"));
  expect(await screen.findByRole("link", {name: "test?%.txt"})).toHaveAttribute(
    "href", "/api/units/worker1/system/path/a%20%23/test%3F%25.txt",
  );
  fireEvent.click(screen.getByText("Parent directory"));
  fireEvent.click(await screen.findByText("restricted"));
  expect(await screen.findByRole("alert")).toHaveTextContent("File access denied on worker1");
  expect(screen.queryByText("test?%.txt")).toBeNull();
  expect(screen.queryByText("Directory is empty.")).toBeNull();
});

test("exports and imports archives on the selected worker", async () => {
  setupWorker();
  fireEvent.click(await screen.findByText("Export system archive"));
  await waitFor(() => expect(downloadBlob).toHaveBeenCalledWith(expect.any(Blob), "worker1_dot_pioreactor.zip"));
  const alert = jest.spyOn(window, "alert").mockImplementation(() => {});
  const input = document.querySelector('input[type="file"]');
  const select = jest.spyOn(input, "click");
  fireEvent.click(screen.getByText("Import system archive"));
  await waitFor(() => expect(select).toHaveBeenCalled());
  const archive = new File(["data"], "worker1.zip", {type: "application/zip"});
  fireEvent.change(input, {target: {files: [archive]}});
  await waitFor(() => expect(alert).toHaveBeenCalledWith(expect.stringContaining("Import queued on worker1")));
  const [, options] = global.fetch.mock.calls.find(([url]) => url === "/api/units/worker1/import_zipped_dot_pioreactor");
  expect(options.method).toBe("POST");
  expect(options.body.get("archive")).toBe(archive);
  alert.mockRestore();
});

test("reads and restarts jobs only on the selected worker", async () => {
  setupWorker();
  expect(await screen.findByText("192.168.1.6")).toBeInTheDocument();
  expect(screen.getByText("Logs for worker1")).toBeInTheDocument();
  expect(screen.getByRole("link", {name: "Back to inventory"})).toHaveAttribute("href", "/inventory");
  expect(await screen.findByText("Disk")).toBeInTheDocument();
  expect(screen.getByText("Memory")).toBeInTheDocument();
  fireEvent.click(await screen.findByLabelText("More actions for monitor"));
  fireEvent.click(await screen.findByText("Restart"));
  await waitFor(() => expect(global.fetch).toHaveBeenCalledWith(
    "/api/units/worker1/jobs/stop/job_name/monitor/experiments/%24experiment", {method: "POST"},
  ));
  expect(screen.queryByText("mqtt_to_db_streaming")).toBeNull();
  expect(screen.queryByText("web server and queue")).toBeNull();
  expect(await screen.findByText("No USB drives detected.")).toBeInTheDocument();
  expect(global.fetch).toHaveBeenCalledWith("/api/units/worker1/usb", {});
  expect(screen.getByText("System file browser")).toBeInTheDocument();
  expect(global.fetch.mock.calls.some(([url]) => url.startsWith("/unit_api/"))).toBe(false);
});

test("does not mount controls for an unknown or broadcast target", async () => {
  global.fetch = jest.fn(async () => response([{pioreactor_unit: "worker1"}]));
  renderPage("/inventory/$broadcast");
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not find");
  expect(global.fetch).toHaveBeenCalledTimes(1);
});

test("offers only installable models and installs Peristaltic on the selected worker", async () => {
  setupWorker();
  fireEvent.click(await screen.findByRole("button", {name: "Add pump"}));
  const tiles = within(screen.getByRole("dialog")).getAllByRole("button").filter((b) => b.hasAttribute("aria-pressed"));
  expect(tiles.map((b) => b.textContent.trim())).toEqual(["Peristaltic", "Aeration"]);
  fireEvent.click(screen.getByRole("button", {name: "Aeration"}));
  fireEvent.click(screen.getByRole("button", {name: "Change model"}));
  expect(screen.getByRole("button", {name: "Aeration"})).toHaveAttribute("aria-pressed", "true");
  fireEvent.click(screen.getByRole("button", {name: "Peristaltic"}));
  expect(screen.getByRole("combobox", {name: "PWM port"})).toHaveTextContent("2");
  expect(screen.getByRole("combobox", {name: "Role in built-in automations"})).toHaveTextContent("Not assigned");
  expect(screen.getByText(/run this pump manually or by name in profiles/)).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText(/Pump name/), {target: {value: "glucose"}});
  const values = {name: "glucose", port: "2", tracking: "inflow", role: null};
  global.fetch.mockResolvedValueOnce(response({pumps: [{...values, id: "pump_1"}], ports: ["3","4"], hat:"1.5"}));
  fireEvent.click(screen.getByRole("button", {name: "Add pump"}));
  expect(await screen.findByText("glucose")).toBeInTheDocument();
  expect(screen.getByText("Peristaltic · PWM port 2")).toBeInTheDocument();
  expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/pumps", expect.objectContaining({
    method: "POST", body: JSON.stringify({action: "add", pump_id: "", values: {port:"2",name:"glucose",tracking:"inflow",role:null}})
  }));
});

test("installs and edits a generic PWM pump using the liquid pump form", async () => {
  setupWorker();
  fireEvent.click(await screen.findByRole("button", {name: "Add pump"}));
  fireEvent.click(screen.getByRole("button", {name: "More", expanded: false}));
  fireEvent.click(screen.getByRole("button", {name: "Generic PWM pump"}));
  fireEvent.click(screen.getByRole("button", {name: "Change model"}));
  expect(screen.getByRole("button", {name: "Generic PWM pump", pressed: true})).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", {name: "More", expanded: true}));
  expect(screen.queryByRole("button", {name: "Generic PWM pump"})).toBeNull();
  fireEvent.click(screen.getByRole("button", {name: "More"}));
  fireEvent.click(screen.getByRole("button", {name: "Generic PWM pump"}));
  expect(screen.getByText(/Calibrate it before use/)).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText(/Pump name/), {target: {value: "feed"}});
  const values = {model: "generic-pwm", port: "2", name: "feed", tracking: "inflow", role: null};
  global.fetch.mockResolvedValueOnce(response({pumps: [{...values, id: "pump_1"}], ports: ["3","4"], hat: "1.5"}));
  fireEvent.click(screen.getByRole("button", {name: "Add pump"}));
  expect(await screen.findByText("Generic PWM pump · PWM port 2")).toBeInTheDocument();
  expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/pumps", expect.objectContaining({
    method: "POST", body: JSON.stringify({action: "add", pump_id: "", values})
  }));
  expect(screen.getByRole("button", {name: "Calibrate"})).toBeEnabled();
  fireEvent.click(screen.getByRole("button", {name: "Edit"}));
  expect(within(screen.getByRole("dialog")).getByText("Generic PWM pump")).toBeInTheDocument();
  expect(screen.getByLabelText(/Pump name/)).toHaveValue("feed");
});

test.each([
  ["Wash   water", "wash_water"],
  ["wash-water.2", "wash_water_2"],
  [" wash", "wash"],
])("corrects the pump name %p to %p as it is typed", async (typed, corrected) => {
  setupWorker();
  fireEvent.click(await screen.findByRole("button", {name: "Add pump"}));
  fireEvent.click(screen.getByRole("button", {name: "Peristaltic"}));
  fireEvent.change(screen.getByLabelText(/Pump name/), {target: {value: typed}});
  expect(screen.getByLabelText(/Pump name/)).toHaveValue(corrected);
});

test.each([
  ["media", "Inflow", "Media"],
  ["alt_media", "Inflow", "Alternate media"],
  ["waste", "Outflow", "Waste"],
])("automatically assigns tracking and role for %s", async (name, tracking, role) => {
  setupWorker();
  fireEvent.click(await screen.findByRole("button", {name: "Add pump"}));
  fireEvent.click(screen.getByRole("button", {name: "Peristaltic"}));
  fireEvent.change(screen.getByLabelText(/Pump name/), {target: {value: name}});
  expect(screen.getByRole("combobox", {name: "Volume tracking"})).toHaveTextContent(tracking);
  expect(screen.getByRole("combobox", {name: "Role in built-in automations"})).toHaveTextContent(role);
  const values = {port: "2", name, tracking: tracking.toLowerCase(), role: name};
  global.fetch.mockResolvedValueOnce(response({pumps: [{...values, id: "pump_1"}], ports: ["3","4"], hat: "1.5"}));
  fireEvent.click(screen.getByRole("button", {name: "Add pump"}));
  await screen.findByText(name);
  expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/pumps", expect.objectContaining({
    method: "POST", body: JSON.stringify({action: "add", pump_id: "", values})
  }));
});

test("restores manual choices after a reserved name and refuses occupied roles", async () => {
  setupWorker(undefined, "1.5", [feed], ["2", "4"]);
  fireEvent.click(await screen.findByRole("button", {name: "Add pump"}));
  fireEvent.click(screen.getByRole("button", {name: "More", expanded: false}));
  fireEvent.click(screen.getByRole("button", {name: "Generic PWM pump"}));
  const input = screen.getByLabelText(/Pump name/);
  const tracking = screen.getByRole("combobox", {name: "Volume tracking"});
  fireEvent.mouseDown(tracking);
  fireEvent.click(await screen.findByRole("option", {name: "Untracked"}));
  fireEvent.change(input, {target: {value: "waste"}});
  expect(tracking).toHaveTextContent("Outflow");
  expect(tracking).toHaveAttribute("aria-disabled", "true");
  fireEvent.change(input, {target: {value: "waste_water"}});
  expect(tracking).toHaveTextContent("Untracked");
  expect(screen.getByRole("combobox", {name: "Role in built-in automations"})).toHaveTextContent("Not assigned");
  fireEvent.change(input, {target: {value: "media"}});
  expect(screen.getByText(/role already in use/)).toBeInTheDocument();
  expect(screen.getByRole("button", {name: "Add pump"})).toBeDisabled();
});

test("limits pump names to 64 characters and allows the _pump suffix", async () => {
  setupWorker();
  fireEvent.click(await screen.findByRole("button", {name: "Add pump"}));
  fireEvent.click(screen.getByRole("button", {name: "Peristaltic"}));
  fireEvent.change(screen.getByLabelText(/Pump name/), {target: {value: "a".repeat(65)}});
  expect(screen.getByRole("button", {name: "Add pump"})).toBeDisabled();
  fireEvent.change(screen.getByLabelText(/Pump name/), {target: {value: "Feed pump"}});
  expect(screen.getByLabelText(/Pump name/)).toHaveValue("feed_pump");
  expect(screen.getByRole("button", {name: "Add pump"})).toBeEnabled();
});

const feed = {id: "pump_feed", name: "Feed", port: "3", tracking: "inflow", role: "media"};

test.each([
  {...feed, has_active_calibration: false},
  {id: "air", name: "Aeration", model: "aeration-pump-v1.0", port: "3"},
])("removes $name without confirmation when there is no active calibration", async (pump) => {
  setupWorker(undefined, "1.2", [pump], ["2", "4"]);
  const remove = await screen.findByRole("button", {name: "Remove"});
  global.fetch.mockResolvedValueOnce(response({pumps: [], ports: ["2", "3", "4"], hat: "1.2"}));
  fireEvent.click(remove);
  await waitFor(() => expect(remove).not.toBeInTheDocument());
  expect(mockConfirm).not.toHaveBeenCalled();
});

test("cancelling removal keeps a pump with an active calibration", async () => {
  setupWorker(undefined, "1.2", [{...feed, has_active_calibration: true}], ["2", "4"]);
  mockConfirm.mockResolvedValueOnce({confirmed: false});
  const remove = await screen.findByRole("button", {name: "Remove"});
  await act(async () => { fireEvent.click(remove); });
  expect(mockConfirm).toHaveBeenCalledWith(expect.objectContaining({title: "Remove Feed?"}));
  expect(global.fetch).not.toHaveBeenCalledWith("/api/workers/worker1/pumps", expect.objectContaining({method: "POST"}));
});

test("refreshes the calibration action when a pump calibration finishes", async () => {
  setupWorker(undefined, "1.2", [feed], ["2", "4"]);
  fireEvent.click(await screen.findByRole("button", {name: "Calibrate"}));
  global.fetch.mockResolvedValueOnce(response({
    pumps: [{...feed, has_active_calibration: true}], ports: ["2", "4"], hat: "1.2",
  }));
  fireEvent.click(screen.getByRole("button", {name: "Finish calibration"}));
  expect(await screen.findByRole("button", {name: "Recalibrate"})).toBeEnabled();
});

test.each(["1.0", "1.1", "1.2"])("picks a PWM port from the HAT v%s drawing or its list", async (hat) => {
  setupWorker(undefined, hat, [feed], ["2"]);
  fireEvent.click(await screen.findByRole("button", {name: "Add pump"}));
  fireEvent.click(screen.getByRole("button", {name: "Peristaltic"}));
  expect(screen.queryByRole("combobox", {name: "PWM port"})).toBeNull();
  expect(screen.getByRole("radio", {name: "Port 2 Available"})).toBeChecked();
  expect(screen.getByRole("radio", {name: "Port 3 Used by Feed"})).toBeDisabled();
  expect(screen.getByRole("radio", {name: "Port 4 Unavailable"})).toBeDisabled();
  expect(screen.queryByRole("radio", {name: /Port 1/})).toBeNull();
  expect(document.querySelector('img[src$="/hat-pwm-ports.svg"]')).toBeInTheDocument();
  fireEvent.click(document.querySelector('polygon[data-port="3"]'));
  expect(screen.getByRole("radio", {name: /Port 2/})).toBeChecked();
});

test("saves the port clicked on the HAT drawing", async () => {
  setupWorker(undefined, "1.2", [feed], ["1", "2", "4"]);
  fireEvent.click(await screen.findByRole("button", {name: "Edit"}));
  expect(document.querySelector('img[src$="/hat-pwm-ports-open.svg"]')).toBeInTheDocument();
  expect(screen.getByRole("radio", {name: "Port 3 Available"})).toBeChecked();
  fireEvent.click(screen.getByRole("radio", {name: /Port 1/}));
  expect(document.querySelector('polygon[data-port="1"]')).toHaveClass("selected");
  fireEvent.click(document.querySelector('polygon[data-port="4"]'));
  expect(screen.getByRole("radio", {name: /Port 4/})).toBeChecked();
  fireEvent.click(screen.getByRole("button", {name: "Save changes"}));
  await waitFor(() => expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/pumps", expect.objectContaining({
    method: "POST",
    body: JSON.stringify({action: "edit", pump_id: "pump_feed", values: {port: "4", name: "Feed", tracking: "inflow", role: "media"}}),
  })));
});


test("adds and edits an aeration pump with only its PWM port", async () => {
  setupWorker(undefined, "1.2");
  fireEvent.click(await screen.findByRole("button", {name: "Add pump"}));
  fireEvent.click(screen.getByRole("button", {name: "Aeration"}));
  expect(screen.queryByLabelText(/Pump name/)).toBeNull();
  expect(screen.queryByText("Volume tracking")).toBeNull();
  expect(screen.queryByText("Role in built-in automations")).toBeNull();
  fireEvent.click(screen.getByRole("radio", {name: "Port 3 Available"}));
  const values = {model: "aeration-pump-v1.0", port: "3"};
  const airPump = {...values, name: "Aeration", id: "airPump"};
  global.fetch.mockResolvedValueOnce(response({pumps: [airPump], ports: ["2","4"], hat: "1.2"}));
  fireEvent.click(screen.getByRole("button", {name: "Add pump"}));
  expect(await screen.findByText("PWM port 3")).toBeInTheDocument();
  expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/pumps", expect.objectContaining({
    method: "POST", body: JSON.stringify({action: "add", pump_id: "", values}),
  }));
  expect(screen.queryByRole("button", {name: "Calibrate"})).toBeNull();
  fireEvent.click(screen.getByRole("button", {name: "Edit"}));
  expect(screen.getByRole("radio", {name: "Port 3 Available"})).toBeChecked();
  fireEvent.click(screen.getByRole("button", {name: "Cancel"}));
  fireEvent.click(screen.getByRole("button", {name: "Add pump"}));
  expect(screen.getByRole("button", {name: /Aeration Already installed/})).toBeDisabled();
});

test.each(["1.2", "1.5"])("swaps ports with another pump on HAT v%s when every port is used", async (hat) => {
  const pumps = [feed, {id: "pump_waste", name: "drain", port: "2", tracking: "outflow", role: "waste"}];
  setupWorker(undefined, hat, pumps, []);
  fireEvent.click((await screen.findAllByRole("button", {name: "Edit"}))[0]);
  if (hat === "1.2") {
    fireEvent.click(screen.getByRole("radio", {name: "Port 2 Swap with drain"}));
  } else {
    fireEvent.mouseDown(screen.getByRole("combobox", {name: "PWM port"}));
    fireEvent.click(screen.getByRole("option", {name: "2 (swap with drain)"}));
  }
  expect(screen.getByText("drain will move to port 3. Check that the wiring matches.")).toBeInTheDocument();
  global.fetch.mockResolvedValueOnce(response({pumps: [{...feed, port: "2"}, {...pumps[1], port: "3"}], ports: [], hat}));
  fireEvent.click(screen.getByRole("button", {name: "Save changes"}));
  expect(await screen.findByText("Peristaltic · PWM port 2")).toBeInTheDocument();
  expect(global.fetch).toHaveBeenCalledWith("/api/workers/worker1/pumps", expect.objectContaining({
    body: JSON.stringify({action: "edit", pump_id: "pump_feed", values: {port: "2", name: "Feed", tracking: "inflow", role: "media"}}),
  }));
});
