import { experimentPathSegment } from "./url";

export async function submitEventLog(newLog) {
  const { pioreactor_unit, experiment, ...eventLog } = newLog;
  const response = await fetch(`/api/workers/${pioreactor_unit}/experiments/${experimentPathSegment(experiment)}/logs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(eventLog),
  });
  if (!response.ok) {
    throw new Error('Failed to submit new log entry.');
  }
}
