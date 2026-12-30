import { useCallback, useEffect, useState } from "react";
import { useMQTT } from "../providers/MQTTContext";
import { fetchTaskResult, getUnitTaskResult } from "../utils/tasks";

// A job announces its new state slightly before the unit's list of running jobs changes.
const SETTLE_DELAY_MS = 1000;
// Catches jobs that crash, or are slow to clean up, without announcing it.
const RECHECK_WHILE_RUNNING_MS = 10000;

// Names of the activities running on a unit. Always-on jobs, like monitor, are left out, which
// matches the server's own check before it accepts a new model.
export default function useRunningActivities(unit) {
  const { client, subscribeToTopic, unsubscribeFromTopic } = useMQTT();
  const [activities, setActivities] = useState([]);

  const refresh = useCallback(async () => {
    try {
      const payload = await fetchTaskResult(`/api/workers/${unit}/jobs/running`);
      const jobs = getUnitTaskResult(payload, unit);
      const names = jobs.filter((job) => !job.is_long_running_job).map((job) => job.job_name);
      setActivities([...new Set(names)].sort());
    } catch (_error) {
      // The unit can't be reached. Keep the last known list; the server still has the final say.
    }
  }, [unit]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  useEffect(() => {
    if (!client) {
      return undefined;
    }
    let timer;
    const topic = `pioreactor/${unit}/+/+/$state`;
    const onStateChange = () => {
      clearTimeout(timer);
      timer = setTimeout(refresh, SETTLE_DELAY_MS);
    };
    subscribeToTopic(topic, onStateChange, "useRunningActivities");
    return () => {
      clearTimeout(timer);
      unsubscribeFromTopic(topic, "useRunningActivities");
    };
  }, [client, refresh, subscribeToTopic, unit, unsubscribeFromTopic]);

  const isRunning = activities.length > 0;
  useEffect(() => {
    if (!isRunning) {
      return undefined;
    }
    const interval = setInterval(refresh, RECHECK_WHILE_RUNNING_MS);
    return () => clearInterval(interval);
  }, [isRunning, refresh]);

  return { activities, refresh };
}
