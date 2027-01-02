import { settingSteps } from "../hooks/useChartOverlays";

test("does not interpolate across a stopped run, a removal, or non-numeric settings", () => {
  const events = [
    { timestamp: 1, value: 0, job_run_id: "a", ended_at: 3 },
    { timestamp: 4, value: 5, job_run_id: "b" },
    { timestamp: 6, value: null, job_run_id: "b" },
    { timestamp: 7, value: true, job_run_id: "b" },
    { timestamp: 8, value: 1, job_run_id: "b" },
  ];
  expect(settingSteps(events, 2, 9, Number)).toEqual([
    [{ x: 2, y: 0 }, { x: 3, y: 0 }],
    [{ x: 4, y: 5 }, { x: 6, y: 5 }],
    [{ x: 8, y: 1 }, { x: 9, y: 1 }],
  ]);
  expect(settingSteps(events, 6.5, 7.5, Number)).toEqual([]);
});

test("bounds an unknown end at the next run, even when it has no target", () => {
  const events = [{ timestamp: 1, value: 120, job_run_id: "first", next_run_at: 5 }];
  expect(settingSteps(events, 2, 8, Number)).toEqual([[{ x: 2, y: 120 }, { x: 5, y: 120 }]]);
});

test("preserves the effective step when multiple changes share a timestamp", () => {
  const events = [
    { timestamp: 1, value: 100, job_run_id: "a" },
    { timestamp: 2, value: 200, job_run_id: "a" },
    { timestamp: 3, value: 300, job_run_id: "a" },
    { timestamp: 3, value: 400, job_run_id: "a" },
  ];
  expect(settingSteps(events, 2, 5, Number)).toEqual([
    [{ x: 2, y: 200 }, { x: 3, y: 400 }, { x: 5, y: 400 }],
  ]);
});
