import { useEffect, useState } from "react";

export default function useAvailableModels(enabled = true) {
  const [models, setModels] = useState(null);

  useEffect(() => {
    if (!enabled) return;
    let ignore = false;
    fetch("/api/models")
      .then(response => {
        if (!response.ok) throw new Error(response.statusText);
        return response.json();
      })
      .then(data => {
        if (!ignore) setModels(data.models);
      })
      .catch(() => {
        if (!ignore) setModels([]);
      });
    return () => { ignore = true; };
  }, [enabled]);

  return models;
}
