import { settingSteps } from "../hooks/useChartOverlays";

test("joins adjacent values, leaves gaps, and clips to the visible range", () => {
  const rows = [
    { timestamp: 1, value: 0, ends_at: 3 },
    { timestamp: 4, value: 5, ends_at: 6 },
    { timestamp: 6, value: 7, ends_at: 7 },
    { timestamp: 8, value: 1, ends_at: null },
  ];
  expect(settingSteps(rows, 2, 9, Number)).toEqual([
    [{ x: 2, y: 0 }, { x: 3, y: 0 }],
    [{ x: 4, y: 5 }, { x: 6, y: 7 }, { x: 7, y: 7 }],
    [{ x: 8, y: 1 }, { x: 9, y: 1 }],
  ]);
  expect(settingSteps(rows, 7.2, 7.5, Number)).toEqual([]);
});

test("ends a value with no recorded stop at the next value", () => {
  const rows = [{ timestamp: 1, value: 120, ends_at: null }, { timestamp: 5, value: 80, ends_at: 6 }];
  expect(settingSteps(rows, 2, 8, Number)).toEqual([[{ x: 2, y: 120 }, { x: 5, y: 80 }, { x: 6, y: 80 }]]);
});

test("keeps the last of several values that share a timestamp", () => {
  const rows = [
    { timestamp: 2, value: 200, ends_at: 3 },
    { timestamp: 3, value: 300, ends_at: 3 },
    { timestamp: 3, value: 400, ends_at: null },
  ];
  expect(settingSteps(rows, 2, 5, Number)).toEqual([
    [{ x: 2, y: 200 }, { x: 3, y: 400 }, { x: 5, y: 400 }],
  ]);
});
