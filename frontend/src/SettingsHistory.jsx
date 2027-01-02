import { useEffect, useState } from "react";
import { Link } from "react-router";
import dayjs from "dayjs";
import DownloadIcon from "@mui/icons-material/Download";
import { useMQTT } from "./providers/MQTTContext";
import {
  Alert, Box, Button, Card, CardContent, Divider, MenuItem, Table, TableBody, TableCell,
  TableContainer, TableHead, TableRow, TextField,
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
import useJobHistoryRefresh from "./hooks/useJobHistoryRefresh";
import { useExperiment } from "./providers/ExperimentContext";
import { getRelabelMap } from "./utils/config";
import { getJobDescriptors } from "./utils/jobs";
import { sortNatural } from "./utils/naturalSort";
import { experimentPathSegment } from "./utils/url";

const PAGE_SIZE = 50;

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

function ExperimentHistory({ experiment }) {
  const [jobs, setJobs] = useState(() => new Map());
  const [labels, setLabels] = useState({});
  const [selected, setSelected] = useState({});
  const [limit, setLimit] = useState(PAGE_SIZE);
  const [retries, setRetries] = useState(0);
  const [result, setResult] = useState(null);
  const { client, subscribeToTopic, unsubscribeFromTopic } = useMQTT();
  const refresh = useJobHistoryRefresh({ client, subscribeToTopic, unsubscribeFromTopic, experiment });
  const filterQuery = new URLSearchParams(selected).toString();
  const loading = result?.filterQuery !== filterQuery;
  const loadingOlder = !loading && result.limit !== limit;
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

  // Always fetch from the newest change, so live updates can't shift or duplicate rows.
  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams(filterQuery);
    params.set("limit", limit);
    const url = `/api/experiments/${experimentPathSegment(experiment)}/job_setting_changes?${params}`;
    async function load() {
      try {
        const response = await fetch(url, { signal: controller.signal });
        if (!response.ok) throw new Error("Failed to load settings history");
        const data = await response.json();
        if (!controller.signal.aborted) setResult({ filterQuery, limit, ...data });
      } catch {
        if (!controller.signal.aborted) {
          setResult((prev) => ({
            ...(prev?.filterQuery === filterQuery ? prev : { filterQuery, changes: [], options: prev?.options }),
            limit, error: true,
          }));
        }
      }
    }
    load();
    return () => controller.abort();
  }, [experiment, filterQuery, limit, refresh, retries]);

  function selectFilters(next) {
    setSelected(next);
    setLimit(PAGE_SIZE);
  }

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
                selectFilters(next);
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
          <Button onClick={() => selectFilters({})}>Clear filters</Button>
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
                    <ZebraTableRow key={`${change.job_id}-${change.sequence}`}>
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
                        {change.automation_name && <div>{displayName(change.automation_name)}</div>}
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
              <Button color="inherit" size="small" onClick={() => setRetries((count) => count + 1)}>Retry</Button>
            }>
              Couldn’t load settings history.
            </Alert>
          )}
          <Box sx={{ display: "flex", justifyContent: "center", mt: 2 }}>
            <Button
              onClick={() => setLimit(limit + PAGE_SIZE)}
              disabled={loading || result.error || loadingOlder || result.changes.length >= result.total}
            >
              {loadingOlder ? "Loading..." : "Load older changes"}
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
