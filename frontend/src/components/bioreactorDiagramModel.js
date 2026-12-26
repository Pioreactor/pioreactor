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

export function getBioreactorTubeLayout({ bioreactor, size, volume, maxVolume, pwmConfig = {}, pumps = [] }) {
  const vialBottomY = bioreactor.y + bioreactor.height;
  const liquidHeight = (volume / size) * bioreactor.height;
  const liquidSurfaceY = vialBottomY - liquidHeight;
  const tubeTopY = bioreactor.y - 53;
  const configuredLoads = new Set(Object.values(pwmConfig));
  const names = new Map(pumps.map(pump => [pwmConfig[pump.port], pump.name]));
  const wasteTubeTipY = configuredLoads.has('waste')
    ? vialBottomY - (maxVolume / size) * bioreactor.height
    : null;
  // The registry supplies this load even when the Air Bubbler plugin is not installed.
  const hasAirBubbler = configuredLoads.has('air_bubbler');

  // Keep role positions fixed. Fill spare tubes in PWM port order.
  const spareLoads = Object.values(pwmConfig).filter(load => load?.startsWith('pump:'));
  const tubes = [
    { id: 'waste', load: 'waste', fallback: 'efflux', tipY: wasteTubeTipY },
    { id: 'media', load: 'media', fallback: 'media' },
    { id: 'alt_media', load: 'alt_media', fallback: 'alt-media' },
    { id: 'air', load: 'air_bubbler', fallback: 'Aeration kit', tipY: hasAirBubbler ? vialBottomY - 100 : null },
  ].map((tube, index) => {
    const assigned = configuredLoads.has(tube.load);
    const load = assigned ? tube.load : spareLoads.shift() ?? null;
    return {
      id: tube.id,
      load,
      label: names.get(load) ?? (assigned ? tube.fallback : load?.slice('pump:'.length) ?? ''),
      tipY: tube.tipY ?? tubeTopY + 100,
      x: bioreactor.x + (bioreactor.width * (4 - index)) / 5 - 10,
      y: tubeTopY,
      width: 20,
      radius: 3,
    };
  });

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
