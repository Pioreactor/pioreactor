export function getPwmDutyCyclesByLoad(dutyCyclesByChannel, pwmConfig = {}) {
  const dutyCyclesByLoad = {};
  for (const [channel, dutyCycle] of Object.entries(dutyCyclesByChannel)) {
    const load = pwmConfig[channel];
    if (load) {
      dutyCyclesByLoad[load] = Number(dutyCycle);
    }
  }
  return dutyCyclesByLoad;
}

export function getBioreactorTubeLayout({ bioreactor, size, volume, maxVolume, pwmConfig = {} }) {
  const vialBottomY = bioreactor.y + bioreactor.height;
  const liquidHeight = (volume / size) * bioreactor.height;
  const liquidSurfaceY = vialBottomY - liquidHeight;
  const tubeTopY = bioreactor.y - 53;
  const configuredLoads = new Set(Object.values(pwmConfig));
  const wasteTubeTipY = configuredLoads.has('waste')
    ? vialBottomY - (maxVolume / size) * bioreactor.height
    : null;
  // The registry supplies this load even when the Air Bubbler plugin is not installed.
  const hasAirBubbler = configuredLoads.has('air_bubbler');

  // A tube's load is its config identity, never its displayed label.
  const tubes = [
    { id: 'waste', label: configuredLoads.has('waste') ? 'efflux' : '', load: 'waste', tipY: wasteTubeTipY ?? tubeTopY + 100 },
    { id: 'media', label: configuredLoads.has('media') ? 'media' : '', load: 'media', tipY: tubeTopY + 100 },
    { id: 'alt_media', label: configuredLoads.has('alt_media') ? 'alt-media' : '', load: 'alt_media', tipY: tubeTopY + 100 },
    {
      id: 'air',
      label: hasAirBubbler ? 'air-bubbler' : '',
      load: hasAirBubbler ? 'air_bubbler' : null,
      tipY: hasAirBubbler
        ? vialBottomY - 100
        : tubeTopY + 100,
    },
  ].map((tube, index) => ({
    ...tube,
    x: bioreactor.x + (bioreactor.width * (4 - index)) / 5 - 10,
    y: tubeTopY,
    width: 20,
    radius: 3,
  }));

  if (hasAirBubbler) {
    const airTube = tubes.find(tube => tube.id === 'air');
    airTube.airStone = {
      x: airTube.x - 4,
      y: airTube.tipY - 4,
      width: airTube.width + 8,
      height: 40,
      radius: 5,
    };
  }

  return { liquidHeight, liquidSurfaceY, wasteTubeTipY, tubes };
}
