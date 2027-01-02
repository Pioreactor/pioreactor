import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import dayjs from "dayjs";
import DownloadIcon from "@mui/icons-material/Download";
import { useMQTT } from "./providers/MQTTContext";
import {
  Alert, Box, Button, Card, CardContent, Divider, MenuItem, Table, TableBody, TableCell,
  TableContainer, TableHead, TableRow, TextField, Typography,
} from "@mui/material";
import EmptyState from "./components/EmptyState";
import FilterToolbar from "./components/FilterToolbar";
import ManageExperimentMenu from "./components/ManageExperimentMenu";
import PageHeader from "./components/PageHeader";
import LoadingState from "./components/LoadingState";
import { LogSourceTableCell, LogTableCell, LogTimeTableCell, LogUnitChip } from "./components/LogTableCells";
import { uiColors } from "./theme/colors";
import { ZebraTableRow } from "./components/TableRows";
import ViewportPage from "./components/ViewportPage";
import useDocumentTitle from "./hooks/useDocumentTitle";
import { useExperiment } from "./providers/ExperimentContext";
import { getRelabelMap } from "./utils/config";
import { getJobDescriptors } from "./utils/jobs";
import { sortNatural } from "./utils/naturalSort";
import { experimentPathSegment } from "./utils/url";

const filters = [
  ["pioreactor_unit", "Pioreactor"],
  ["job_name", "Activity"],
  ["setting", "Setting"],
];

function displayName(name) {
  return name.replaceAll("_", " ").replace(/\b(rpm|od|led|ir|pwm)\b/gi, (word) => word.toUpperCase())
    .replace(/^./, (letter) => letter.toUpperCase());
}

function displayValue(value, unit) {
  const text = typeof value === "string" && value ? value : JSON.stringify(value);
  return typeof value === "number" && unit ? `${text} ${unit}` : text;
}

function Change({ change }) {
  const { change_type: type, has_previous: hasPrevious, previous_value: previous, value, unit } = change;
  return (
    <Box sx={{ overflowWrap: "anywhere", fontVariantNumeric: "tabular-nums" }}>
      {type === "initial" ? (
        <Box component="span" color="text.secondary" sx={{ mr: 0.5 }}>Initial </Box>
      ) : (
        <Box component="span" color="text.secondary">
          {hasPrevious ? displayValue(previous, unit) : "Unknown"} →{" "}
        </Box>
      )}
      <Box component="span" sx={{ fontWeight: 500 }}>
        {type === "removed" ? "Removed" : displayValue(value, unit)}
      </Box>
    </Box>
  );
}

function changeKey(change) {
  return `${change.job_run_id}-${change.sequence}`;
}

function ExperimentHistory({ experiment }) {
  const [jobs, setJobs] = useState(() => new Map());
  const [labels, setLabels] = useState({});
  const [selected, setSelected] = useState({});
  const { client, subscribeToTopic, unsubscribeFromTopic } = useMQTT();
  const [result, setResult] = useState(null);
  const request = useRef(null);
  const params = new URLSearchParams({ ...selected, limit: 50 });
  const url = `/api/experiments/${experimentPathSegment(experiment)}/job_setting_changes?${params}`;
  const loading = result?.url !== url;
  const exportParams = new URLSearchParams({ experiment, datasets: "job_setting_changes,job_runs" });

  useEffect(() => {
    getJobDescriptors()
      .then((descriptors) => setJobs(new Map(descriptors.map((job) => [job.job_name, job]))))
      .catch(() => {
        // History remains readable without installed job descriptors.
      });
  }, []);

  useEffect(() => {
    getRelabelMap(setLabels, experiment);
  }, [experiment]);

  useEffect(() => {
    const controller = new AbortController();
    let changes = [];
    let timer;
    let lastChange = 0;
    let pending = Promise.resolve();

    // The API resolves previous values across page boundaries. Allow the leader's
    // 100 ms SQLite batch to commit and combine bursts of initial settings.
    function scheduleLoad() {
      lastChange = Date.now();
      if (timer) return;
      timer = setTimeout(async () => {
        const cutoff = Date.now() - 250;
        await load();
        timer = undefined;
        if (lastChange > cutoff && !controller.signal.aborted) scheduleLoad();
      }, 500);
    }

    // Serialize live and older requests so offsets always use the latest rows.
    function load(older = false) {
      if (older) setResult((prev) => ({ ...prev, loadingOlder: true, error: false }));
      pending = pending.then(() => fetchChanges(older));
      return pending;
    }

    async function fetchChanges(older) {
      if (controller.signal.aborted) return;
      try {
        let offset = older ? changes.length : 0;
        const incoming = [];
        let data;
        // A burst can push every visible change past the first batch. Fetch
        // through the previous first row so the displayed history stays contiguous.
        const first = changes.length && changeKey(changes[0]);
        do {
          const response = await fetch(`${url}&skip=${offset}`, { signal: controller.signal });
          if (!response.ok) throw new Error("Failed to load settings history");
          data = await response.json();
          if (controller.signal.aborted) return;
          incoming.push(...data.changes);
          offset += data.changes.length;
        } while (!older && first && data.changes.length && offset < data.total &&
          !data.changes.some((change) => changeKey(change) === first));

        // Offset pages can overlap when new changes arrive during a request.
        const rows = older ? [...changes, ...incoming] : [...incoming, ...changes];
        const unique = new Map();
        for (const row of rows) {
          if (!unique.has(changeKey(row))) unique.set(changeKey(row), row);
        }
        changes = Array.from(unique.values());
        setResult({ url, ...data, changes });
      } catch {
        if (!controller.signal.aborted) {
          setResult((prev) => ({
            ...(prev?.url === url ? prev : { url, changes: [], options: prev?.options }),
            loadingOlder: false, error: true, retryOlder: older,
          }));
        }
      }
    }

    request.current = { load, scheduleLoad };
    load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [url]);

  useEffect(() => {
    const topic = `pioreactor/+/${experiment}/events/job_setting_changed`;
    const scheduleLoad = () => request.current.scheduleLoad();
    subscribeToTopic(topic, scheduleLoad, "SettingsHistory");
    client?.on("connect", scheduleLoad);
    return () => {
      client?.off("connect", scheduleLoad);
      unsubscribeFromTopic(topic, "SettingsHistory");
    };
  }, [experiment, client, subscribeToTopic, unsubscribeFromTopic]);

  const activityLabel = (name) => jobs.get(name)?.display_name || displayName(name);
  const settingLabel = ({ job_name, setting }) =>
    jobs.get(job_name)?.published_settings?.find((field) => field.key === setting)?.label || displayName(setting);

  // The setting filter uses raw keys shared by multiple activities (e.g. duration).
  const settingLabels = new Map();
  for (const option of result?.options ?? []) {
    if (selected.job_name && option.job_name !== selected.job_name) continue;
    if (!settingLabels.has(option.setting)) settingLabels.set(option.setting, new Set());
    settingLabels.get(option.setting).add(settingLabel(option));
  }
  const formatters = {
    pioreactor_unit: (name) => labels[name] ? `${labels[name]} (${name})` : name,
    job_name: activityLabel,
    setting: (name) => settingLabels.has(name) ? sortNatural(settingLabels.get(name)).join(" / ") : displayName(name),
  };
  return (
    <ViewportPage>
      <PageHeader
        title="Settings history"
        actions={(
          <>
            <Button component={Link} to={`/export-data?${exportParams}`} startIcon={<DownloadIcon />}>
              Export history
            </Button>
            <Divider orientation="vertical" flexItem variant="middle" />
            <ManageExperimentMenu experiment={experiment} />
          </>
        )}
      />
      <FilterToolbar>
        {filters.map(([key, label]) => {
          const format = formatters[key];
          const options = key === "setting"
            ? new Set(settingLabels.keys())
            : new Set((result?.options ?? []).map((row) => row[key]));
          if (selected[key]) options.add(selected[key]);
          return (
            <TextField
              key={key}
              select
              size="small"
              label={label}
              value={selected[key] ?? "$all"}
              onChange={({ target }) => {
                const next = { ...selected };
                if (target.value === "$all") delete next[key];
                else next[key] = target.value;
                setSelected(next);
              }}
              sx={{ minWidth: 180, maxWidth: "100%" }}
            >
              <MenuItem value="$all">All</MenuItem>
              {sortNatural(options, format).map((name) => (
                <MenuItem key={name} value={name}>{format(name)}</MenuItem>
              ))}
            </TextField>
          );
        })}
        {Object.keys(selected).length > 0 && (
          <Button onClick={() => setSelected({})}>Clear filters</Button>
        )}
      </FilterToolbar>
      <Card sx={{ width: "100%", flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
        <CardContent sx={{ width: "100%", flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
          {loading || (!result.changes.length && !result.error) ? (
            <Box sx={{ flex: 1, minHeight: 200, display: "grid", placeItems: "center" }}>
              {loading ? <LoadingState label="Loading settings history" /> : (
                <EmptyState>
                  {result.options.length ? "No changes match these filters." : "No settings recorded for this experiment yet."}
                </EmptyState>
              )}
            </Box>
          ) : result.changes.length > 0 && (
            <TableContainer sx={{ flex: 1, minHeight: 200, width: "100%", overflow: "auto" }}>
              <Table sx={{ minWidth: 600 }} stickyHeader size="small" aria-label="Settings history">
                <colgroup>
                  <Box component="col" sx={{ width: "15%" }} />
                  <Box component="col" sx={{ width: "10%" }} />
                  <Box component="col" sx={{ width: "15%" }} />
                  <Box component="col" sx={{ width: "20%" }} />
                  <Box component="col" sx={{ width: "40%" }} />
                </colgroup>
                <TableHead>
                  <TableRow>
                    {["Time", "Pioreactor", "Activity", "Setting", "Change"].map((name) => (
                      <TableCell key={name} sx={{ backgroundColor: uiColors.surface }}>{name}</TableCell>
                    ))}
                  </TableRow>
                </TableHead>
                <TableBody>
                  {result.changes.map((change) => (
                    <ZebraTableRow key={changeKey(change)}>
                      <LogTimeTableCell title={change.timestamp}>
                        {dayjs(change.timestamp).format("YYYY-MM-DD HH:mm:ss")}
                      </LogTimeTableCell>
                      <LogTableCell>
                        <LogUnitChip
                          unit={change.pioreactor_unit}
                          unitLabel={labels[change.pioreactor_unit]}
                          experiment={experiment}
                        />
                      </LogTableCell>
                      <LogSourceTableCell title={change.job_name}>
                        {activityLabel(change.job_name)}
                        {change.automation_name && (
                          <Typography fontSize="inherit" color="text.secondary">{displayName(change.automation_name)}</Typography>
                        )}
                      </LogSourceTableCell>
                      <LogTableCell title={change.setting}>{settingLabel(change)}</LogTableCell>
                      <LogTableCell sx={{ minWidth: 170 }}><Change change={change} /></LogTableCell>
                    </ZebraTableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}
          {!loading && result.error && (
            <Alert severity="error" action={
              <Button color="inherit" size="small" onClick={() => request.current.load(result.retryOlder)}>Retry</Button>
            }>
              Couldn’t load settings history.
            </Alert>
          )}
          <Box sx={{ display: "flex", justifyContent: "center", mt: 2 }}>
            <Button
              onClick={() => request.current.load(true)}
              disabled={loading || result.error || result.loadingOlder || result.changes.length >= result.total}
            >
              {!loading && result.loadingOlder ? "Loading..." : "Load older changes"}
            </Button>
          </Box>
        </CardContent>
      </Card>
    </ViewportPage>
  );
}

export default function SettingsHistory({ title }) {
  useDocumentTitle(title);
  const { experimentMetadata: { experiment } } = useExperiment();
  return experiment
    ? <ExperimentHistory key={experiment} experiment={experiment} />
    : <EmptyState>Select an experiment to view settings history.</EmptyState>;
}
