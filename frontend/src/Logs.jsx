import useDocumentTitle from "./hooks/useDocumentTitle";
import { useState, useEffect } from 'react';

import TextField from "@mui/material/TextField";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Button from "@mui/material/Button";
import Divider from "@mui/material/Divider";
import { Link, useNavigate, useParams, useLocation } from 'react-router';
import DownloadIcon from '@mui/icons-material/Download';
import PaginatedLogsTable from "./components/PaginatedLogsTable";
import PageHeader from "./components/PageHeader";
import FilterToolbar from "./components/FilterToolbar";
import ViewportPage from "./components/ViewportPage";
import useLogSearch from "./hooks/useLogSearch";
import {getRelabelMap} from "./utils/config"
import { useExperiment } from './providers/ExperimentContext';
import ManageExperimentMenu from "./components/ManageExperimentMenu";
import RecordEventLogDialog from './components/RecordEventLogDialog';
import PioreactorsIcon from './components/PioreactorsIcon';
import { experimentPathSegment } from "./utils/url";
import { byUnit, sortNatural } from "./utils/naturalSort";
import { textIcon } from "./theme";

function Logs(props) {

  const location = useLocation();
  const search = useLogSearch();
  const {pioreactorUnit} = useParams();
  const {experimentMetadata} = useExperiment()
  const [relabelMap, setRelabelMap] = useState({})
  const [logLevel, setLogLevel] = useState(() => {
    // Load logLevel from localStorage or default to "INFO"
    return localStorage.getItem("logLevel") || "INFO";
  });
  const [assignedUnits, setAssignedUnits] = useState([])
  const [includeOtherExperiments, setIncludeOtherExperiments] = useState(false)
  const navigate = useNavigate();

  useEffect(() => {
    localStorage.setItem("logLevel", logLevel);
  }, [logLevel]);


  useDocumentTitle(props.title);

  useEffect(() => {
    async function fetchWorkers(experiment) {
      try {
        const response = await fetch(`/api/experiments/${experimentPathSegment(experiment)}/historical_worker_assignments`);
        if (response.ok) {
          const units = await response.json();
          setAssignedUnits(sortNatural(units.map(byUnit)));
        } else {
          console.error('Failed to fetch workers:', response.statusText);
        }
      } catch (error) {
        console.error('Error fetching workers:', error);
      }
    };

    if (experimentMetadata.experiment){
        getRelabelMap(setRelabelMap, experimentMetadata.experiment)
        fetchWorkers(experimentMetadata.experiment)
    }
  }, [experimentMetadata, location])

  const searchSuffix = search.query ? `?q=${encodeURIComponent(search.query)}` : "";
  const onSelectionChange = (event) => {
    // go to the selected units /log/<unit> page

    if (event.target.value === "$broadcast"){
      navigate(`/logs/${searchSuffix}`);
    }
    else{
      navigate(`/logs/${event.target.value}${searchSuffix}`);
    }
  }


  const handleSubmitDialog = async (newLog) => {
    const { pioreactor_unit, experiment, ...eventLog } = newLog;
    const response = await fetch(`/api/workers/${pioreactor_unit}/experiments/${experimentPathSegment(experiment)}/logs`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(eventLog),
    });
    if (!response.ok) {
      throw new Error('Failed to submit new log entry.');
    }
  };

  const exportLogsQueryParams = new URLSearchParams();
  if (experimentMetadata.experiment) {
    exportLogsQueryParams.append("experiment", experimentMetadata.experiment);
  }
  exportLogsQueryParams.append("datasets", "logs");
  exportLogsQueryParams.set("partition_by_unit", pioreactorUnit ? "true" : "false");
  const exportLogsHref = `/export-data?${exportLogsQueryParams.toString()}`;
  const eventLogTargetKey = JSON.stringify([pioreactorUnit || "", experimentMetadata.experiment || ""]);

  return (
    <ViewportPage>
      <PageHeader
        title="Experiment logs"
        actions={(
          <>
            <RecordEventLogDialog
              key={eventLogTargetKey}
              defaultPioreactor={pioreactorUnit || ''}
              defaultExperiment={experimentMetadata.experiment}
              availableUnits={assignedUnits}
              onSubmit={handleSubmitDialog}
            />
            <Button to={exportLogsHref} component={Link} color="primary">
              <DownloadIcon fontSize="small" sx={textIcon}/> Export logs
            </Button>
            <Divider orientation="vertical" flexItem variant="middle"/>
            <ManageExperimentMenu experiment={experimentMetadata.experiment}/>
          </>
        )}
      />
      <FilterToolbar>
        <TextField
          size="small"
          label="Search logs"
          value={search.input}
          onChange={(event) => search.setInput(event.target.value)}
          sx={{ width: 320, maxWidth: "100%" }}
        />
        <TextField
          select
          size="small"
          label="Pioreactor"
          value={pioreactorUnit ? pioreactorUnit : "$broadcast"}
          onChange={onSelectionChange}
          sx={{ width: 320, maxWidth: "100%" }}
        >
          <MenuItem value="$broadcast"><PioreactorsIcon fontSize="small" sx={{verticalAlign: "middle", mr: 1}} />All assigned Pioreactors</MenuItem>
          {assignedUnits.map((unit) => (
            <MenuItem key={unit} value={unit}>{unit}</MenuItem>
          ))}
        </TextField>
        <TextField
          select
          size="small"
          label="Log level"
          value={logLevel}
          onChange={(e) => setLogLevel(e.target.value)}
          sx={{ width: 180 }}
        >
          <MenuItem value="NOTICE">− Only important</MenuItem>
          <MenuItem value="INFO">= Standard</MenuItem>
          <MenuItem value="DEBUG">≡ Detailed</MenuItem>
        </TextField>
        <FormControlLabel
          control={<Checkbox checked={includeOtherExperiments} onChange={(e) => setIncludeOtherExperiments(e.target.checked)} />}
          label="Include other experiments"
        />
      </FilterToolbar>
      <PaginatedLogsTable pioreactorUnit={pioreactorUnit} experiment={experimentMetadata.experiment} relabelMap={relabelMap} logLevel={logLevel} includeOtherExperiments={includeOtherExperiments} search={search.query} />
    </ViewportPage>
  );
}
export default Logs;
