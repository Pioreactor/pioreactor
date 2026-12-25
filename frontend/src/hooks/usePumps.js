import { useEffect, useState } from "react";
import { resetDescriptorCaches } from "../utils/jobs";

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
  useEffect(() => {
    if (!unit) return;
    const controller = new AbortController();
    requestPumps(unit, null, controller.signal)
      .then((data) => setResult({ unit, data }))
      .catch((error) => {
        if (!controller.signal.aborted) setResult({ unit, error: error.message });
      });
    return () => controller.abort();
  }, [unit]);
  async function changePump(change) {
    const data = await requestPumps(unit, change);
    resetDescriptorCaches();
    setResult({ unit, data });
  }
  return { ...(result?.unit === unit && result), changePump };
}
