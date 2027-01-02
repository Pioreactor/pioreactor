import { useEffect, useId, useState } from "react";

// Returns a counter to use as an effect dependency. It changes after recorded
// jobs or settings change, so the caller can refetch them from the database.
export default function useJobHistoryRefresh({
  client, subscribeToTopic, unsubscribeFromTopic, experiment, unit, enabled = true,
}) {
  const key = useId();
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    if (!enabled || !client || !experiment) return;
    const topics = ["job_setting_changed", "job_run"].map((event) =>
      `pioreactor/${unit || "+"}/${experiment}/events/${event}`
    );
    let timer;
    // Combine bursts, and allow the leader's 100 ms SQLite batch to commit.
    function refreshSoon() {
      clearTimeout(timer);
      timer = setTimeout(() => setRefresh((count) => count + 1), 500);
    }
    subscribeToTopic(topics, refreshSoon, key);
    client.on?.("connect", refreshSoon);
    return () => {
      clearTimeout(timer);
      unsubscribeFromTopic(topics, key);
      client.off?.("connect", refreshSoon);
    };
  }, [client, enabled, experiment, key, subscribeToTopic, unit, unsubscribeFromTopic]);

  return refresh;
}
