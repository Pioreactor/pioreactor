import useDocumentTitle from "./hooks/useDocumentTitle";
import PageHeader from "./components/PageHeader";
import { uiColors } from "./theme/colors";
import { textIcon } from "./theme";
import React from "react";
import TextField from '@mui/material/TextField';
import Grid from '@mui/material/Grid';
import FormControlLabel from '@mui/material/FormControlLabel';
import Checkbox from '@mui/material/Checkbox';
import Alert from '@mui/material/Alert';
import Card from '@mui/material/Card';
import MenuItem from '@mui/material/MenuItem';
import Typography from '@mui/material/Typography';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import ButtonBase from '@mui/material/ButtonBase';
import InputAdornment from '@mui/material/InputAdornment';
import Table from '@mui/material/Table';
import TableBody from '@mui/material/TableBody';
import TableCell from '@mui/material/TableCell';
import TableContainer from '@mui/material/TableContainer';
import TableHead from '@mui/material/TableHead';
import TableRow from '@mui/material/TableRow';
import DownloadIcon from '@mui/icons-material/Download';
import SearchIcon from '@mui/icons-material/Search';
import TableChartOutlinedIcon from '@mui/icons-material/TableChartOutlined';
import { useLocation } from "react-router";
import { fetchTaskResult } from "./utils/tasks";
import Snackbar from './components/Snackbar';
import SelectButton from "./components/SelectButton";
import PluginChip from "./components/PluginChip";
import { useExperiment } from './providers/ExperimentContext';
import EmptyState from "./components/EmptyState";


const SYSTEM_EXPERIMENT_LABEL = "<System>";

const DEFAULT_EXPORT_STATE = {
  experimentSelection: "",
  partitionByUnitSelection: true,
  selectedDatasets: [],
  // Values from datetime-local inputs, interpreted in the browser's time zone on submission.
  startTime: null,
  endTime: null,
  // enable time filter inputs
  useTimeFilter: false,
};

function getQueryList(searchParams, key) {
  return searchParams
    .getAll(key)
    .flatMap((value) => value.split(","))
    .map((value) => value.trim())
    .filter(Boolean);
}

function parseExportStateFromSearch(search) {
  const searchParams = new URLSearchParams(search);

  const experimentFromQuery = searchParams.get("experiment")?.trim();
  const experimentSelection = experimentFromQuery === "$experiment"
    ? SYSTEM_EXPERIMENT_LABEL
    : experimentFromQuery || "";

  const selectedDatasets = getQueryList(searchParams, "datasets");

  const startTime = searchParams.get("start_time");
  const endTime = searchParams.get("end_time");
  const useTimeFilter = searchParams.has("use_time_filter")
    ? searchParams.get("use_time_filter") === "true"
    : Boolean(startTime || endTime);

  return {
    ...DEFAULT_EXPORT_STATE,
    experimentSelection,
    partitionByUnitSelection: searchParams.has("partition_by_unit")
      ? searchParams.get("partition_by_unit") === "true"
      : DEFAULT_EXPORT_STATE.partitionByUnitSelection,
    selectedDatasets,
    startTime,
    endTime,
    useTimeFilter,
  };
}

function getErrorMessageFromPayload(payload, fallback) {
  if (payload && typeof payload.error === "string" && payload.error.trim()) {
    return payload.error;
  }

  return fallback;
}


function ExperimentSelect({ value, onChange }) {
  const { allExperiments } = useExperiment();
  const experimentNames = allExperiments
    .map((experimentMetadata) => experimentMetadata.experiment)
    .filter((name) => name !== "$experiment");
  const experiments = [...experimentNames, SYSTEM_EXPERIMENT_LABEL];
  const selectableValues = value && !experiments.includes(value)
    ? [value, ...experiments]
    : experiments;

  return (
    <TextField
      select
      size="small"
      label="Experiment"
      value={value || ""}
      onChange={(event) => onChange(event.target.value)}
      sx={{ width: 320, maxWidth: "100%", backgroundColor: uiColors.surface }}
      slotProps={{ select: { MenuProps: { slotProps: { paper: { style: { maxHeight: 250 } } } } } }}
    >
      {selectableValues.map((name) => (
        <MenuItem key={name} value={name}>{name}</MenuItem>
      ))}
    </TextField>
  );
}


function DatasetList({ datasets, selectedDatasets, focusedName, onFocus, onToggle }) {
  const [query, setQuery] = React.useState("");
  const normalizedQuery = query.trim().toLowerCase();
  const matches = (dataset) => !normalizedQuery
    || dataset.display_name.toLowerCase().includes(normalizedQuery)
    || (dataset.description || "").toLowerCase().includes(normalizedQuery);
  const visibleDatasets = datasets.filter(matches);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: 0, maxHeight: { xs: 360, lg: "max(560px, calc(100vh - 240px))" } }}>
      <Box sx={{ p: 2, pb: 1 }}>
        <TextField
          size="small"
          fullWidth
          placeholder="Filter datasets"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          slotProps={{
            htmlInput: { "aria-label": "Filter datasets" },
            input: { startAdornment: <InputAdornment position="start"><SearchIcon fontSize="small" /></InputAdornment> },
          }}
        />
      </Box>
      <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", pb: 1.5 }}>
        {visibleDatasets.length === 0 && (
          <Typography variant="body2" color="text.secondary" sx={{ px: 2, py: 1 }}>
            No datasets match.
          </Typography>
        )}
        {visibleDatasets.map((dataset) => {
          const isSelected = selectedDatasets.includes(dataset.dataset_name);
          const isFocused = dataset.dataset_name === focusedName;
          return (
            <Box
              key={dataset.dataset_name}
              onClick={() => onFocus(dataset.dataset_name)}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                pl: 1,
                pr: 2,
                cursor: "pointer",
                backgroundColor: isFocused ? uiColors.selection : "transparent",
                "&:hover": { backgroundColor: isFocused ? uiColors.selection : uiColors.stripe },
              }}
            >
              <Checkbox
                size="small"
                checked={isSelected}
                name={dataset.dataset_name}
                onClick={(event) => event.stopPropagation()}
                onChange={onToggle}
                slotProps={{ input: { "aria-label": dataset.display_name } }}
              />
              <ButtonBase
                aria-current={isFocused ? "true" : undefined}
                onClick={(event) => {
                  event.stopPropagation();
                  onFocus(dataset.dataset_name);
                }}
                sx={{
                  flex: 1,
                  minWidth: 0,
                  justifyContent: "flex-start",
                  textAlign: "left",
                  py: 1,
                  borderRadius: 1,
                  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "primary.main" },
                }}
              >
                <Typography
                  variant="body2"
                  component="span"
                  sx={{
                    color: isFocused ? "primary.main" : "text.primary",
                    fontWeight: isFocused ? 500 : 400,
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {dataset.display_name}
                </Typography>
              </ButtonBase>
            </Box>
          );
        })}
      </Box>
    </Box>
  );
}


function ColumnList({ dataset }) {
  const descriptions = dataset.column_descriptions || {};
  const units = dataset.column_units || {};
  const columns = Object.keys(descriptions);

  if (columns.length === 0) {
    return (
      <Typography variant="body2" color="text.secondary">
        This dataset doesn't describe its columns.
      </Typography>
    );
  }

  return (
    <Box
      component="dl"
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "1fr", sm: "minmax(0, max-content) 1fr" },
        columnGap: 4,
        rowGap: 1.25,
        m: 0,
        maxWidth: 960,
      }}
    >
      {columns.map((column) => (
        <React.Fragment key={column}>
          <Box component="dt" sx={{ fontFamily: "monospace", fontSize: 13, pt: "2px", overflowWrap: "anywhere" }}>
            {column}
          </Box>
          <Box component="dd" sx={{ m: 0, typography: "body2", color: "text.secondary" }}>
            {descriptions[column]}
            {units[column] ? ` (${units[column]})` : ""}
          </Box>
        </React.Fragment>
      ))}
    </Box>
  );
}


function SampleRows({ datasetName }) {
  const [rows, setRows] = React.useState(null);
  const [isLoading, setIsLoading] = React.useState(false);
  const [error, setError] = React.useState("");

  const loadPreview = async () => {
    setIsLoading(true);
    setError("");
    try {
      const response = await fetch(`/api/datasets/exportable/${encodeURIComponent(datasetName)}/preview`);
      const data = await response.json();
      if (!response.ok) {
        throw new Error(getErrorMessageFromPayload(data, "Failed to load sample rows."));
      }
      setRows(Array.isArray(data) ? data : []);
    } catch (e) {
      console.error("Failed to fetch preview data:", e);
      setError(e.message || "Failed to load sample rows.");
    } finally {
      setIsLoading(false);
    }
  };

  if (rows === null) {
    return (
      <>
        <Button onClick={loadPreview} disabled={isLoading} sx={{ ml: -1 }}>
          <TableChartOutlinedIcon fontSize="small" sx={textIcon} /> {isLoading ? "Loading..." : "Show sample rows"}
        </Button>
        {error && <Alert severity="error" sx={{ mt: 1 }}>{error}</Alert>}
      </>
    );
  }

  if (rows.length === 0) {
    return <EmptyState>No sample rows available.</EmptyState>;
  }

  const cellSx = { maxWidth: 200, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis", py: "6px" };
  return (
    <>
      <TableContainer sx={{ overflowX: "auto" }}>
        <Table size="small">
          <TableHead>
            <TableRow>
              {Object.keys(rows[0]).map((key) => (
                <TableCell key={key} sx={{ ...cellSx, fontWeight: 500, backgroundColor: uiColors.surface }}>{key}</TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row, index) => (
              <TableRow key={index} sx={{ backgroundColor: index % 2 === 0 ? uiColors.stripe : uiColors.surface }}>
                {Object.values(row).map((value, idx) => (
                  <TableCell key={idx} sx={cellSx}>{value}</TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
      <Typography variant="caption" color="text.secondary" component="p" sx={{ mt: 1 }}>
        Random sample from all experiments and Pioreactors.
      </Typography>
    </>
  );
}


function DatasetDetail({ dataset }) {
  if (!dataset) {
    return <EmptyState>Pick a dataset to see its columns.</EmptyState>;
  }

  return (
    <Box sx={{ p: { xs: 2, md: 4 }, maxWidth: 1040 }}>
      <Typography variant="h6" component="h2">{dataset.display_name}</Typography>
      {dataset.source !== "app" && (
        <Typography variant="body2" color="text.secondary" component="div" sx={{ mt: 0.5 }}>
          Provided by <PluginChip name={dataset.source} />
        </Typography>
      )}
      {dataset.description && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5, maxWidth: 760 }}>
          {dataset.description}
        </Typography>
      )}

      <Typography variant="subtitle2" component="h3" sx={{ mt: 4, mb: 1.5 }}>Columns</Typography>
      <ColumnList dataset={dataset} />

      <Typography variant="subtitle2" component="h3" sx={{ mt: 4, mb: 1 }}>Sample rows</Typography>
      <SampleRows key={dataset.dataset_name} datasetName={dataset.dataset_name} />
    </Box>
  );
}


function ExportDataContainer() {
  const location = useLocation();
  const [isRunning, setIsRunning] = React.useState(false)
  const [errorMsg, setErrorMsg] = React.useState("")
  const [successMsg, setSuccessMsg] = React.useState("")
  const [snackbarOpen, setSnackbarOpen] = React.useState(false)
  const [snackbarMsg, setSnackbarMsg] = React.useState("")
  const [datasets, setDatasets] = React.useState([])
  const [focusedName, setFocusedName] = React.useState(null)
  const [usbStatus, setUsbStatus] = React.useState(null)
  const [exportDestination, setExportDestination] = React.useState("download")

  const [state, setState] = React.useState(() => parseExportStateFromSearch(location.search));

  React.useEffect(() => {
    setState(parseExportStateFromSearch(location.search));
  }, [location.search]);


  React.useEffect(() => {

    async function getDatasets() {
      try {
        const response = await fetch("/api/datasets/exportable");
        const data = await response.json();

        if (!response.ok) {
          throw new Error(
            getErrorMessageFromPayload(data, "Failed to fetch exportable datasets."),
          );
        }

        if (!Array.isArray(data)) {
          throw new Error("Exportable datasets response was not a list.");
        }

        setDatasets(data);
      } catch (error) {
        console.error("Failed to fetch datasets:", error);
        setDatasets([]);
        setErrorMsg(error.message || "Failed to fetch exportable datasets.");
      }
    }
    getDatasets()
  }, [])

  React.useEffect(() => {
    let isActive = true;

    async function getUsbStatus() {
      try {
        const response = await fetch("/unit_api/usb");
        if (!response.ok) {
          return;
        }

        const data = await response.json();
        if (isActive) {
          setUsbStatus(data);
        }
      } catch (error) {
        console.error("Failed to fetch USB status:", error);
      }
    }

    getUsbStatus();

    return () => {
      isActive = false;
    };
  }, []);

  const hasWritableUsb = Boolean(usbStatus?.active_mount?.writable);

  React.useEffect(() => {
    if (!hasWritableUsb && exportDestination === "usb") {
      setExportDestination("download");
    }
  }, [hasWritableUsb, exportDestination]);

  const onSubmit =  async (event) => {
    event.preventDefault();

    if (isRunning) {
      return;
    }

    if (state.selectedDatasets.length === 0) {
      setErrorMsg("At least one dataset must be selected.");
      return;
    }

    const experimentForExport = state.experimentSelection === SYSTEM_EXPERIMENT_LABEL
      ? "$experiment"
      : state.experimentSelection;

    setIsRunning(true);
    setSnackbarOpen(true);
    setSnackbarMsg(
      exportDestination === "usb"
        ? "Export started. Keep this page open; data will be saved to the mounted USB drive."
        : "Export started. Keep this page open; your download will begin automatically when it's ready."
    );
    setErrorMsg("");
    setSuccessMsg("");
    try {
      const exportEndpoint = exportDestination === "usb"
        ? "/api/datasets/exportable/export-to-usb"
        : "/api/datasets/exportable/export";

      const finalPayload = await fetchTaskResult(exportEndpoint, {
        maxRetries: 500,
        delayMs: 1000,
        fetchOptions: {
          method: "POST",
          body: JSON.stringify({
            experiment: experimentForExport,
            partition_by_unit: state.partitionByUnitSelection,
            datasets: state.selectedDatasets,
            start_time: state.useTimeFilter && state.startTime
              ? new Date(state.startTime).toISOString()
              : null,
            end_time: state.useTimeFilter && state.endTime
              ? new Date(state.endTime).toISOString()
              : null,
          }),
          headers: {
            'Accept': 'application/json',
            'Content-Type': 'application/json'
          },
        },
      });
      const filename = finalPayload?.result?.filename;
      if (!filename) {
        throw new Error("Export failed. Check system logs.");
      }

      if (exportDestination === "usb") {
        setSuccessMsg(`Export saved to USB as ${filename}.`);
        return;
      } else {
        setSnackbarOpen(false);
        var link = document.createElement("a");
        const encodedFilename = encodeURIComponent(filename)
        link.setAttribute('download', filename);
        link.href = "/exports/" + encodedFilename;
        document.body.appendChild(link);
        link.click();
        link.remove();
      }
    } catch(e) {
      setSuccessMsg("");
      setErrorMsg(e.message || "Server error occurred. Check system logs.")
      console.log(e)
    } finally {
      setIsRunning(false);
      setSnackbarOpen(false);
    }
  }

  const handleCheckboxChange = (event) => {
    const { name, checked } = event.target;

    setState((prevState) => ({
      ...prevState,
      selectedDatasets: checked
        ? [...new Set([...prevState.selectedDatasets, name])]
        : prevState.selectedDatasets.filter((item) => item !== name),
    }));
  };

  function handleExperimentSelectionChange(experiment) {
    setState(prevState => ({
      ...prevState,
      experimentSelection: experiment
    }));
  };

  function handleTimeRangeChange(event) {
    const useTimeFilter = event.target.value === "custom";
    setState((prev) => ({ ...prev, useTimeFilter }));
  }

  function handlePartitionByChange(event) {
    setState(prevState => ({
      ...prevState,
      partitionByUnitSelection: event.target.checked
    }));
  };

  function handleSnackbarClose() {
    setSnackbarOpen(false);
  }

  function handleExportDestinationChange(event) {
    setExportDestination(event.target.value);
  }

  const feedback = errorMsg
    ? <Alert severity="error" sx={{ mb: 2 }}>{errorMsg}</Alert>
    : successMsg
      ? <Alert onClose={() => setSuccessMsg("")} severity="success" sx={{ mb: 2 }}>{successMsg}</Alert>
      : null;
  const selectedDatasetsCount = state.selectedDatasets.length;
  const hasExperimentSelection = Boolean(state.experimentSelection);
  const focusedDataset = datasets.find((dataset) => dataset.dataset_name === focusedName)
    || datasets.find((dataset) => state.selectedDatasets.includes(dataset.dataset_name))
    || datasets[0];

  return (
    <React.Fragment>
      <PageHeader
        title="Export data"
        actions={(
          <>
            {hasWritableUsb ? (
              <SelectButton
                value={exportDestination}
                onChange={handleExportDestinationChange}
                onClick={onSubmit}
                endIcon={<DownloadIcon />}
                loading={isRunning}
                loadingPosition="end"
                disabled={isRunning || (selectedDatasetsCount === 0) || !hasExperimentSelection}
              >
                <MenuItem value="download">
                  Export
                </MenuItem>
                <MenuItem value="usb">
                  Export to USB
                </MenuItem>
              </SelectButton>
            ) : (
              <Button
                  type="submit"
                  variant="contained"
                  color="primary"
                  loading={isRunning}
                  loadingPosition="end"
                  onClick={onSubmit}
                  endIcon={<DownloadIcon />}
                  disabled={isRunning || (selectedDatasetsCount === 0) || !hasExperimentSelection}
                >
                  Export { selectedDatasetsCount > 0 ?  selectedDatasetsCount : ""}
              </Button>
            )}
          </>
        )}
      />
      {feedback}

      <Box sx={{ display: "flex", gap: 2, alignItems: "center", flexWrap: "wrap", mb: 2 }}>
        <ExperimentSelect value={state.experimentSelection} onChange={handleExperimentSelectionChange} />
        <TextField
          select
          size="small"
          label="Time range"
          value={state.useTimeFilter ? "custom" : "all"}
          onChange={handleTimeRangeChange}
          sx={{ width: 180, backgroundColor: uiColors.surface }}
        >
          <MenuItem value="all">All time</MenuItem>
          <MenuItem value="custom">Custom range</MenuItem>
        </TextField>
        {state.useTimeFilter && (
          <>
            <TextField
              label="Start time"
              type="datetime-local"
              size="small"
              sx={{ backgroundColor: uiColors.surface }}
              slotProps={{ inputLabel: { shrink: true } }}
              value={state.startTime || ''}
              onChange={(e) =>
                setState((prev) => ({ ...prev, startTime: e.target.value }))
              }
            />
            <TextField
              label="End time"
              type="datetime-local"
              size="small"
              sx={{ backgroundColor: uiColors.surface }}
              slotProps={{ inputLabel: { shrink: true } }}
              value={state.endTime || ''}
              onChange={(e) =>
                setState((prev) => ({ ...prev, endTime: e.target.value }))
              }
            />
          </>
        )}
        <FormControlLabel
          control={<Checkbox checked={state.partitionByUnitSelection} onChange={handlePartitionByChange} name="partition_by_unit" />}
          label="One CSV per Pioreactor"
        />
      </Box>

      <Card sx={{ display: "flex", flexDirection: { xs: "column", lg: "row" }, alignItems: "stretch" }}>
        <Box
          sx={{
            width: { xs: "100%", lg: 320 },
            flexShrink: 0,
            borderRight: { lg: "1px solid var(--mui-palette-divider)" },
            borderBottom: { xs: "1px solid var(--mui-palette-divider)", lg: "none" },
            display: "flex",
            flexDirection: "column",
          }}
        >
          <DatasetList
            datasets={datasets}
            selectedDatasets={state.selectedDatasets}
            focusedName={focusedDataset?.dataset_name}
            onFocus={setFocusedName}
            onToggle={handleCheckboxChange}
          />
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <DatasetDetail dataset={focusedDataset} />
        </Box>
      </Card>

      <Typography variant="body2" sx={{ textAlign: "center", mt: 4 }}>
        Learn more about <a href="https://docs.pioreactor.com/user-guide/export-data" target="_blank" rel="noopener noreferrer">data exporting</a>.
      </Typography>
      <Snackbar
        open={snackbarOpen}
        onClose={handleSnackbarClose}
        message={snackbarMsg}
        persist={isRunning}
        key="export-data-running-snackbar"
      />
    </React.Fragment>
  );
}


function ExportData(props) {
    useDocumentTitle(props.title);
    return (
      <Grid container spacing={2} >
        <Grid
          size={{
            md: 12,
            xs: 12
          }}>
          <ExportDataContainer/>
        </Grid>
      </Grid>
    );
}

export default ExportData;
