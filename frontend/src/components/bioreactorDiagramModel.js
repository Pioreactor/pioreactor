import { isAerationPump } from '../hooks/usePumps';

export function getBioreactorTubeLayout({ bioreactor, size, volume, maxVolume, pumps = [], dutyCyclesByChannel = {} }) {
  const vialBottomY = bioreactor.y + bioreactor.height;
  const liquidHeight = (volume / size) * bioreactor.height;
  const liquidSurfaceY = vialBottomY - liquidHeight;
  const tubeTopY = bioreactor.y - 53;
  const wasteTubeTipY = pumps.some(pump => pump.role === 'waste')
    ? vialBottomY - (maxVolume / size) * bioreactor.height
    : null;

  // Keep role positions fixed. Fill spare tubes in PWM port order.
  const spare = pumps.filter(p => !p.role && !isAerationPump(p)).sort((a, b) => a.port - b.port);
  const tubes = ['waste', 'media', 'alt_media', 'air'].map((id, index) => {
    const assigned = id === 'air' ? pumps.find(isAerationPump) : pumps.find(p => p.role === id);
    const pump = assigned ?? spare.shift();
    const air = id === 'air' && assigned;
    const tipY = air ? vialBottomY - 100 : (id === 'waste' && wasteTubeTipY !== null ? wasteTubeTipY : tubeTopY + 100);
    const x = bioreactor.x + (bioreactor.width * (4 - index)) / 5 - 10;
    return {
      id,
      pump,
      active: Boolean(pump && dutyCyclesByChannel[pump.port] > 0),
      label: pump?.name ?? '',
      tipY,
      x,
      y: tubeTopY,
      width: 20,
      radius: 3,
      airStone: air ? { x: x - 4, y: tipY - 4, width: 28, height: 40, radius: 5 } : undefined,
    };
  });

  return { liquidHeight, liquidSurfaceY, wasteTubeTipY, tubes };
}
