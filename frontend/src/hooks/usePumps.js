import { useEffect, useReducer, useState } from "react";

export const AERATION_MODEL = "aeration-pump-v1.0";
export const isAerationPump = (pump) => pump.model === AERATION_MODEL;

export function pumpHardwareLabel(pump) {
  const port = `PWM port ${pump.port}`;
  if (isAerationPump(pump)) return port;
  const model = pump.model === "generic-pwm" ? "Generic PWM pump" : "Peristaltic";
  return `${model} (${port})`;
}

async function requestPumps(unit, change, signal) {
  const response = await fetch(`/api/workers/${encodeURIComponent(unit)}/pumps`, {
    signal,
    cache: "no-store",
    ...(change && {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(change),
    }),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.message || data.error?.message || (typeof data.error === "string" && data.error) || "Could not access pumps.");
  if (!Array.isArray(data?.pumps) || !Array.isArray(data?.ports)) throw new Error("Pump inventory is unavailable.");
  return data;
}

export default function usePumps(unit) {
  const [result, setResult] = useState(null);
  const [revision, refresh] = useReducer(n => n + 1, 0);
  useEffect(() => {
    if (!unit) return;
    const controller = new AbortController();
    requestPumps(unit, null, controller.signal)
      .then((data) => setResult({ unit, data }))
      .catch((error) => {
        if (!controller.signal.aborted) setResult({ unit, error: error.message });
      });
    return () => controller.abort();
  }, [unit, revision]);
  async function changePump(change) {
    const data = await requestPumps(unit, change);
    setResult({ unit, data });
  }
  const current = result?.unit === unit ? result : null;
  const dosingPumps = current?.data?.pumps.filter((p) => !isAerationPump(p));
  return { ...current, dosingPumps, changePump, refresh };
}
