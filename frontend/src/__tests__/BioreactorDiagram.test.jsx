import { act, cleanup, fireEvent, render } from "@testing-library/react";

const mockSubscribeToTopic = jest.fn();
const mockUnsubscribeFromTopic = jest.fn();
const mockClient = {};

jest.mock("../providers/MQTTContext", () => ({
  useMQTT: () => ({
    client: mockClient,
    subscribeToTopic: mockSubscribeToTopic,
    unsubscribeFromTopic: mockUnsubscribeFromTopic,
  }),
}));

const BioreactorDiagram = require("../components/BioreactorDiagram").default;
const { getBioreactorTubeLayout } = require("../components/bioreactorDiagramModel");

const config = {
  PWM: {
    1: "stirring",
    5: "heating",
  },
  bioreactor: {
    initial_volume_ml: 14,
    efflux_tube_volume_ml: 18,
  },
};

const feed = {model: "peristaltic-v1.0", port: "2", name: "glucose", role: "media", tracking: "inflow"};
const waste = {model: "peristaltic-v1.0", port: "4", name: "drain", role: "waste", tracking: "outflow"};
const air = {model: "aeration-pump-v1.0", name: "Aeration", port: "4"};

describe("BioreactorDiagram model", () => {
  test("fills spare positions by PWM port without inferring a waste tube from tracking", () => {
    const layout = getBioreactorTubeLayout({
      bioreactor: { x: 100, y: 65, width: 200, height: 400 },
      size: 20, volume: 14, maxVolume: 20,
      pumps: [{...waste, role: null}, {...feed, role: null}],
    });
    expect(layout.tubes.map(t => t.label)).toEqual(["glucose", "drain", "", ""]);
    expect(layout.wasteTubeTipY).toBeNull();
  });

  test.each([
    [20, 400, 14],
    [40, 500, 20],
  ])("places a %i mL air stone below the liquid surface and inside the vial", (size, height, volume) => {
    const bioreactor = { x: 100, y: 65, width: 200, height };
    const layout = getBioreactorTubeLayout({
      bioreactor,
      size,
      volume,
      maxVolume: size,
      pumps: [air],
    });
    const airTube = layout.tubes.find(tube => tube.id === "air");

    expect(airTube.label).toBe("Aeration");
    expect(airTube.pump).toBe(air);
    expect(airTube.tipY).toBeGreaterThan(layout.liquidSurfaceY);
    expect(airTube.airStone.y + airTube.airStone.height).toBeLessThan(
      bioreactor.y + bioreactor.height,
    );
  });

  test("leaves the spare tube unchanged without the air-bubbler plugin", () => {
    const bioreactor = { x: 100, y: 65, width: 200, height: 400 };
    const layout = getBioreactorTubeLayout({
      bioreactor,
      size: 20,
      volume: 14,
      maxVolume: 20,
    });
    const airTube = layout.tubes.find(tube => tube.id === "air");

    expect(airTube.label).toBe("");
    expect(airTube.pump).toBeUndefined();
    expect(airTube.airStone).toBeUndefined();
  });
});

function renderDiagram(props = {}) {
  return render(
    <BioreactorDiagram
      experiment="experiment-1"
      unit="unit-1"
      config={config}
      size={20}
      {...props}
    />,
  );
}

describe("BioreactorDiagram SVG", () => {
  let originalCancelAnimationFrame;
  let originalRequestAnimationFrame;
  let originalMatchMedia;
  let frames;
  let nextFrameId;

  beforeEach(() => {
    originalRequestAnimationFrame = window.requestAnimationFrame;
    originalCancelAnimationFrame = window.cancelAnimationFrame;
    originalMatchMedia = window.matchMedia;
    frames = new Map();
    nextFrameId = 0;
    window.requestAnimationFrame = jest.fn(callback => {
      frames.set(++nextFrameId, callback);
      return nextFrameId;
    });
    window.cancelAnimationFrame = jest.fn(id => frames.delete(id));
    window.matchMedia = jest.fn(query => ({
      matches: false,
      media: query,
      addEventListener: jest.fn(),
      removeEventListener: jest.fn(),
    }));
  });

  afterEach(() => {
    cleanup();
    window.requestAnimationFrame = originalRequestAnimationFrame;
    window.cancelAnimationFrame = originalCancelAnimationFrame;
    window.matchMedia = originalMatchMedia;
    jest.clearAllMocks();
  });

  function sendTelemetry(setting, payload) {
    act(() => {
      mockSubscribeToTopic.mock.calls[0][1](
        `pioreactor/unit-1/experiment-1/${setting}`,
        JSON.stringify(payload),
      );
    });
  }

  function advanceFrame(timestamp) {
    const [id, callback] = frames.entries().next().value;
    frames.delete(id);
    act(() => callback(timestamp));
  }

  test.each([20, 40])(
    "renders the %i mL geometry with the efflux tip aligned to its marker",
    (size) => {
      const diagram = renderDiagram({
        size, liquidVolume: 10, maxVolume: 15,
        pumps: [waste],
      });
      const svg = diagram.getByRole("img", {name: "Bioreactor diagram"});
      expect(diagram.getByText("10 mL")).toBeInTheDocument();
      expect(diagram.getByText("15 mL")).toBeInTheDocument();
      const tube = svg.querySelector('[data-tube="waste"] rect');
      const marker = svg.querySelector('line[stroke-dasharray="4 3"]');
      expect(Number(tube.getAttribute("y")) + Number(tube.getAttribute("height"))).toBe(
        Number(marker.getAttribute("y1")),
      );
      expect(window.requestAnimationFrame).not.toHaveBeenCalled();
    },
  );

  test.each([20, 40])("shows only a short spare tube without waste on the %i mL model", size => {
    const diagram = renderDiagram({size, liquidVolume: 10, maxVolume: 15});
    const svg = diagram.getByRole("img", {name: "Bioreactor diagram"});
    const tubeHeight = id => svg.querySelector(`[data-tube="${id}"] rect`).getAttribute("height");
    expect(tubeHeight("waste")).toBe(tubeHeight("media"));
    expect(svg.querySelector('line[stroke-dasharray="4 3"]')).toBeNull();
    expect(diagram.queryByText("15 mL")).toBeNull();
    expect(diagram.getByText("10 mL")).toBeInTheDocument();
  });

  test("animates the stir bar, then resets and stops when stirring stops", () => {
    const diagram = renderDiagram();
    const svg = diagram.getByRole("img", {name: "Bioreactor diagram"});
    const stirBar = svg.querySelector('[data-part="stir-bar"]');
    const initialWidth = stirBar.getAttribute("width");
    const initialX = stirBar.getAttribute("x");
    sendTelemetry("pwms/channel_dc", {timestamp: "2026-01-01T00:00:00.000Z", channels: {1: 10}});
    advanceFrame(0);
    advanceFrame(100);
    expect(Number(stirBar.getAttribute("width"))).toBeLessThan(Number(initialWidth));
    expect(Number(stirBar.getAttribute("width"))).toBeGreaterThan(0);
    expect(Number(stirBar.getAttribute("x")) + Number(stirBar.getAttribute("width")) / 2).toBeCloseTo(
      Number(initialX) + Number(initialWidth) / 2,
    );

    // Unrelated telemetry must not restart the animation.
    const scheduledFrames = window.requestAnimationFrame.mock.calls.length;
    sendTelemetry("temperature_automation/temperature", {temperature: 31});
    expect(window.requestAnimationFrame).toHaveBeenCalledTimes(scheduledFrames);
    expect(window.cancelAnimationFrame).not.toHaveBeenCalled();

    sendTelemetry("pwms/channel_dc", {timestamp: "2026-01-01T00:00:00.000Z", channels: {1: 0}});
    expect(stirBar).toHaveAttribute("width", initialWidth);
    expect(stirBar).toHaveAttribute("x", initialX);
    expect(frames.size).toBe(0);
    expect(svg.querySelector("desc")).toHaveTextContent("Stirring off");
  });

  test("cancels the animation and unsubscribes on unmount", () => {
    const diagram = renderDiagram();
    sendTelemetry("pwms/channel_dc", {timestamp: "2026-01-01T00:00:00.000Z", channels: {1: 10}});
    advanceFrame(0);
    diagram.unmount();
    expect(frames.size).toBe(0);
    expect(mockUnsubscribeFromTopic).toHaveBeenCalledTimes(1);
    expect(mockUnsubscribeFromTopic).toHaveBeenCalledWith(
      mockSubscribeToTopic.mock.calls[0][0], "BioreactorDiagram",
    );
  });

  test.each([20, 40])("updates the %i mL telemetry and shows the pump warning outside the SVG", (size) => {
    const diagram = renderDiagram({size, pumps: [feed]});
    const svg = diagram.getByRole("img", {name: "Bioreactor diagram"});
    const led = svg.querySelector('[data-led="A"] rect');
    const heater = svg.querySelector('[data-part="heater"] rect');
    const mediaTube = svg.querySelector('[data-tube="media"] rect');
    const initialFills = [led, heater, mediaTube].map(element => element.getAttribute("fill"));
    sendTelemetry("leds/intensity", {A: 30, B: 0, C: 0, D: 0});
    sendTelemetry("temperature_automation/temperature", {temperature: 31});
    sendTelemetry("growth_rate_calculating/od_filtered", {od_filtered: 0.8});
    sendTelemetry("pwms/channel_dc", {timestamp: "2026-01-01T00:00:00.000Z", channels: {2: 25, 5: 50}});
    expect(diagram.getByText("Temp: 31°C")).toBeInTheDocument();
    expect(diagram.getByText("nOD: 0.8")).toBeInTheDocument();
    const warning = diagram.getByRole("alert");
    expect(warning).toBeVisible();
    expect(svg.contains(warning)).toBe(false);
    expect(svg.nextElementSibling).toBe(warning);
    [led, heater, mediaTube].forEach((element, index) => {
      expect(element.getAttribute("fill")).not.toBe(initialFills[index]);
    });
    diagram.rerender(
      <BioreactorDiagram experiment="experiment-1" unit="unit-1" config={config} size={size} pumps={[feed]} liquidVolume={15} />,
    );
    expect(diagram.getByText("15 mL")).toBeInTheDocument();
    sendTelemetry("pwms/channel_dc", {timestamp: "2026-01-01T00:00:00.000Z", channels: {}});
    expect(diagram.getByText(/diagram above may not be an accurate/i)).not.toBeVisible();
    expect(window.requestAnimationFrame).not.toHaveBeenCalled();
  });

  test("does not animate a non-finite RPM estimate", () => {
    renderDiagram();
    sendTelemetry("pwms/channel_dc", {timestamp: "2026-01-01T00:00:00.000Z", channels: {1: "not-a-number"}});
    expect(window.requestAnimationFrame).not.toHaveBeenCalled();
  });

  test("honors reduced motion while still reporting stirring as on", () => {
    window.matchMedia.mockImplementation(query => ({
      matches: true, media: query, addEventListener: jest.fn(), removeEventListener: jest.fn(),
    }));
    const diagram = renderDiagram({pumps: [feed]});
    sendTelemetry("pwms/channel_dc", {channels: {1: 10, 2: 35}});
    expect(window.requestAnimationFrame).not.toHaveBeenCalled();
    expect(diagram.getByRole("img").querySelector("desc")).toHaveTextContent("Stirring on");
  });

  test("uses pump names while preserving role positions and custom pump activity", () => {
    const diagram = renderDiagram({
      config: {...config, PWM: {2: "waste", 3: "air_bubbler", 4: "media"}},
      pumps: [waste, feed, {port: "3", name: "water", tracking: "untracked", model: "generic-pwm"}],
    });
    const svg = diagram.getByRole("img");
    expect(svg.querySelector('[data-tube="media"] text')).toHaveTextContent("glucose");
    expect(svg.querySelector('[data-tube="waste"] text')).toHaveTextContent("drain");
    const custom = svg.querySelector('[data-tube="alt_media"]');
    expect(custom.querySelector("text")).toHaveTextContent("water");
    expect(custom.querySelector("path")).toBeNull();
    const inlet = svg.querySelector('[data-tube="media"]');
    const outlet = svg.querySelector('[data-tube="waste"]');
    expect(inlet.querySelector("g").getAttribute("transform")).toContain("scale(1 1)");
    expect(outlet.querySelector("g").getAttribute("transform")).toContain("scale(1 -1)");
    sendTelemetry("pwms/channel_dc", {channels: {2: 15}});
    expect(inlet).toHaveAttribute("stroke-width", "4");
    expect(svg.querySelector("animateTransform")).toBeNull();
    sendTelemetry("pwms/channel_dc", {channels: {3: 25}});
    expect(custom).toHaveAttribute("stroke-width", "4");
    expect(diagram.getByRole("alert")).toBeVisible();
  });

  test("keeps a long pump name available on the short spare tube", async () => {
    const name = "water_for_dilution";
    const diagram = renderDiagram({pumps: [{...feed, role: null, name}]});
    const tube = diagram.getByRole("img").querySelector('[data-tube="waste"]');
    expect(tube.querySelector("rect")).toHaveAttribute("height", "100");
    fireEvent.mouseOver(tube);
    const tooltip = await diagram.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(name);
    expect(tooltip).toHaveTextContent("Peristaltic · PWM port 2");
    expect(tooltip).toHaveTextContent("Inflow · Idle");
    sendTelemetry("pwms/channel_dc", {channels: {2: 20}});
    expect(tooltip).toHaveTextContent("Inflow · Running");
    expect(tube.querySelector("text")).toHaveTextContent("water_f…");
  });

  test("highlights an installed air bubbler without showing the liquid-pump warning", () => {
    const diagram = renderDiagram({pumps: [air]});
    const svg = diagram.getByRole("img", {name: "Bioreactor diagram"});
    const airStone = svg.querySelector('[data-tube="air"] rect:last-child');
    const initialFill = airStone.getAttribute("fill");
    sendTelemetry("pwms/channel_dc", {timestamp: "2026-01-01T00:00:00.000Z", channels: {4: 35}});
    expect(airStone.getAttribute("fill")).not.toBe(initialFill);
    expect(diagram.getByText(/diagram above may not be an accurate/i)).not.toBeVisible();
    sendTelemetry("pwms/channel_dc", {timestamp: "2026-01-01T00:00:00.000Z", channels: {}});
    expect(airStone).toHaveAttribute("fill", initialFill);
    expect(diagram.getByText(/diagram above may not be an accurate/i)).not.toBeVisible();
  });
});
