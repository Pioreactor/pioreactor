import { ZebraTableRow } from "./TableRows";
import { LogTableCell as StyledTableCell, LogTimeTableCell as StyledTimeTableCell, LogSourceTableCell as StyledSourceTableCell } from "./LogTableCells";
import { uiColors } from "../theme/colors";
import { memo, useRef, useCallback, useState, useEffect, useMemo, useEffectEvent } from 'react';
import { useMQTT } from '../providers/MQTTContext'; // Import the useMQTT hook
import dayjs from 'dayjs';
import utc from 'dayjs/plugin/utc';
import Button from "@mui/material/Button";
import Alert from "@mui/material/Alert";
import EmptyState from "./EmptyState";
import LoadingState from "./LoadingState";
import Card from '@mui/material/Card';
import CardContent from '@mui/material/CardContent';
import Box from '@mui/material/Box';
import Typography from '@mui/material/Typography';
import Table from '@mui/material/Table';
import TableBody from '@mui/material/TableBody';
import TableCell from '@mui/material/TableCell';
import TableContainer from '@mui/material/TableContainer';
import TableHead from '@mui/material/TableHead';
import TableRow from '@mui/material/TableRow';
import Chip from '@mui/material/Chip';
import PioreactorIcon from "./PioreactorIcon"
import { Link } from 'react-router';
import { experimentPathSegment, logUnitPath } from "../utils/url";
import LogMessage, { useClusterUnits } from "./LogMessage";

// Activate the UTC plugin
dayjs.extend(utc);




const LEVELS = [
  "DEBUG",
  "INFO",
  "NOTICE",
  "WARNING",
  "ERROR",
  "CRITICAL"
]
// Live logs are prepended as they arrive; older rows remain reachable through "Load older logs".
const PAGE_SIZE = 100;
const MAX_LIVE_LOG_ROWS = 500;

const getLiveLogTopics = (pioreactorUnit, experiment, logLevel) => {
  const minLevelIndex = Math.max(0, LEVELS.indexOf(logLevel));
  return LEVELS.slice(minLevelIndex).map(
    (level) => `pioreactor/${pioreactorUnit || '+'}/${experiment}/logs/+/${level.toLowerCase()}`
  );
};
const HIGHLIGHTABLE_CHIP_SX = {
  maxWidth: "none",
  userSelect: "text",
  WebkitUserSelect: "text",
  "& .MuiChip-icon": {
    userSelect: "none",
    WebkitUserSelect: "none",
  },
  "& .MuiChip-label": {
    userSelect: "text",
    WebkitUserSelect: "text",
  },
};

const EMPTY_STATE_ILLUSTRATIONS = [
  "/static/svgs/yeast-cells.svg",
  "/static/svgs/bacteria-cells.svg",
  "/static/svgs/coccus-cells.svg",
  "/static/svgs/bacteria-two-bacillus-touching.svg",
  "/static/svgs/bacteria-three-bacillus-touching.svg",
];

const LogRow = memo(function LogRow({ log, unitLabel, experiment, clusterUnits }) {
  const unit = log.pioreactor_unit;
  // An explicit input format rejects timestamps without milliseconds when customParseFormat is loaded.
  const localTime = dayjs.utc(log.timestamp).local().format('YYYY-MM-DD HH:mm:ss');

  return (
    <ZebraTableRow>
      <StyledTimeTableCell level={log.level}>{localTime}</StyledTimeTableCell>
      <StyledTableCell level={log.level}>
        <Chip
          size="small"
          icon={<PioreactorIcon/>}
          label={unitLabel ? `${unitLabel} / ${unit}` : unit}
          clickable
          component={Link}
          to={logUnitPath(unit, experiment)}
          data-pioreactor-unit={unit}
          sx={HIGHLIGHTABLE_CHIP_SX}
        />
      </StyledTableCell>
      <StyledSourceTableCell level={log.level}>{log.task.replace(/_/g, ' ')}</StyledSourceTableCell>
      <StyledTableCell level={log.level}>
        <LogMessage message={log.message} units={clusterUnits} experiment={experiment} unit={unit} />
      </StyledTableCell>
    </ZebraTableRow>
  );
});

// Mirrors the server's `q` filter so live rows that don't match stay out of a search.
function matchesSearch(log, search) {
  if (!search) return true;
  const needle = search.toLowerCase();
  return log.message.toLowerCase().includes(needle)
    || (log.task || "").replace(/_/g, " ").toLowerCase().includes(needle.replace(/_/g, " "));
}

function PaginatedLogTable({pioreactorUnit, experiment, relabelMap, logLevel, includeOtherExperiments = false, search = "" }) {
  const [listOfLogs, setListOfLogs] = useState([]);
  const [skip, setSkip] = useState(0); // Tracks the number of logs already loaded
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const request = useRef(null);
  const onlyAssignedLogs = !includeOtherExperiments;
  const emptyStateIllustration = useMemo(() => {
    const randomIndex = Math.floor(Math.random() * EMPTY_STATE_ILLUSTRATIONS.length);
    return EMPTY_STATE_ILLUSTRATIONS[randomIndex];
  }, []);
  const { client, subscribeToTopic, unsubscribeFromTopic } = useMQTT();
  const clusterUnits = useClusterUnits();

  const getAPIURL = (unit, onlyAssignedLogs, experiment) => {
    if (unit && experiment === "$experiment"){
      return `/api/units/${unit}/system_logs`;
    } else if (unit && onlyAssignedLogs){
      return `/api/workers/${unit}/experiments/${experimentPathSegment(experiment)}/logs`;
    } else if (!unit && onlyAssignedLogs) {
      return `/api/experiments/${experimentPathSegment(experiment)}/logs`
    } else if (unit && !onlyAssignedLogs) {
      return `/api/units/${unit}/logs`;
    } else {
      return `/api/logs`
    }
  }

  const endpoint = experiment ? getAPIURL(pioreactorUnit, onlyAssignedLogs, experiment) : null;

  const loadLogs = useCallback(async (offset) => {
    if (!endpoint) return;
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setError("");
    try {
      const pagination = offset ? `skip=${offset}&` : "";
      const searchParam = search ? `&q=${encodeURIComponent(search)}` : "";
      const response = await fetch(`${endpoint}?${pagination}min_level=${logLevel}${searchParam}`, { signal: controller.signal });
      if (!response.ok) throw new Error(response.statusText);
      const logs = await response.json();
      if (controller.signal.aborted) return;
      const rows = logs.map((log, index) => ({
        ...log,
        key: `${log.timestamp}-${log.pioreactor_unit}-${log.level}-${log.message}-${offset + index}`,
      }));
      setListOfLogs(current => offset ? [...current, ...rows] : rows);
      setSkip(offset + rows.length);
      setHasMore(rows.length === PAGE_SIZE);
    } catch {
      if (!controller.signal.aborted) {
        setError(offset ? "Could not load older logs." : "Could not load logs.");
      }
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, [endpoint, logLevel, search]);

  useEffect(() => {
    setListOfLogs([]);
    setSkip(0);
    setHasMore(false);
    loadLogs(0);
    return () => request.current?.abort();
  }, [loadLogs]);

  const onLiveLogMessage = useEffectEvent((topic, message, _packet) => {
    if (!message || !topic) return;

    const unit = topic.toString().split('/')[1];
    const payload = JSON.parse(message.toString());
    const log = {
      timestamp: dayjs.utc(payload.timestamp),
      pioreactor_unit: unit,
      experiment: topic.toString().split('/')[2],
      message: String(payload.message),
      task: payload.task,
      level: payload.level.toUpperCase(),
      key: `${payload.timestamp}-${unit}-${payload.level.toUpperCase()}-${String(payload.message)}-00`,
    };
    if (!matchesSearch(log, search)) return;

    setListOfLogs((currentLogs) =>
      [
        log,
        // Never drop rows the user explicitly paged in with "Load older logs".
        ...currentLogs.slice(0, Math.max(MAX_LIVE_LOG_ROWS, skip) - 1),
      ]);
  });

  useEffect(() => {
    if (!experiment || !client) {
      return undefined;
    }
    // Subscribe only to the selected level and above, so the broker doesn't forward logs we'd discard.
    const topics = getLiveLogTopics(pioreactorUnit, experiment, logLevel);
    subscribeToTopic(topics, onLiveLogMessage, 'PagLogTable');
    return () => {
      unsubscribeFromTopic(topics, 'PagLogTable');
    };
  }, [client, experiment, logLevel, pioreactorUnit, subscribeToTopic, unsubscribeFromTopic]);


  const hasLogs = listOfLogs.length > 0;
  if (!experiment) {
    return <EmptyState><Link to="/experiments">Select an experiment</Link> to view its logs.</EmptyState>;
  }
  const showEmptyState = !hasLogs && !loading && !error;

  return (
    <>
      <Card sx={{ width: "100%", flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
        <CardContent sx={{ width: "100%", flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
          {hasLogs ? (
            <TableContainer sx={{ flex: 1, minHeight: 200, width: "100%", overflowY: "auto", overflowX: 'auto', }}>
              <Table sx={{ minWidth: 600 }} stickyHeader size="small" aria-label="log table">
                <colgroup>
                  <Box component="col" sx={{width:'15%'}}/>
                  <Box component="col" sx={{width:'10%'}}/>
                  <Box component="col" sx={{width:'10%'}}/>
                  <Box component="col" sx={{width:'55%'}}/>
                </colgroup>
                <TableHead>
                  <TableRow >
                    <TableCell sx={{"backgroundColor": uiColors.surface}}>Time</TableCell>
                    <TableCell sx={{"backgroundColor": uiColors.surface}}>Pioreactor</TableCell>
                    <TableCell sx={{"backgroundColor": uiColors.surface}}>Source</TableCell>
                    <TableCell sx={{"backgroundColor": uiColors.surface}}>Message</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {listOfLogs.map((log) => (
                    <LogRow
                      key={log.key}
                      log={log}
                      unitLabel={relabelMap?.[log.pioreactor_unit]}
                      experiment={log.experiment ?? experiment}
                      clusterUnits={clusterUnits}
                    />
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          ) : showEmptyState && search ? (
            <Box sx={{ flex: 1, minHeight: 200, display: "grid", placeItems: "center" }}>
              <EmptyState>No logs match "{search}".</EmptyState>
            </Box>
          ) : showEmptyState ? (
            <Box sx={{ display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", flex: 1, minHeight: 200, gap: 2, textAlign: "center" }}>
              <Box component="img" src={emptyStateIllustration} alt="No logs illustration" sx={{ maxWidth: "350px", width: "100%", opacity: 0.8 }} />
              <Typography variant="body2" component="p" color="text.secondary">
                No logs yet. They will appear here once your Pioreactor starts reporting activity.
              </Typography>
            </Box>
          ) : loading ? (
            <Box sx={{ flex: 1, minHeight: 200, display: "grid", placeItems: "center" }}>
              <LoadingState label="Loading logs" />
            </Box>
          ) : null}
          {error && (
            <Alert
              severity="error"
              action={<Button color="inherit" size="small" onClick={() => loadLogs(skip)}>Retry</Button>}
            >
              {error}
            </Alert>
          )}
          <Box sx={{ display: "flex", justifyContent: "center", mt: 2 }}>
            <Button onClick={() => loadLogs(skip)} disabled={!!error || loading || !hasMore }>
              {loading && skip > 0 ? "Loading..." : "Load older logs"}
            </Button>
          </Box>
        </CardContent>
      </Card>
    </>
  );
}


export default PaginatedLogTable;
