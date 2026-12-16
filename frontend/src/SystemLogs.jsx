import useDocumentTitle from "./hooks/useDocumentTitle";
import { useState, useEffect } from 'react';

import TextField from "@mui/material/TextField";
import MenuItem from "@mui/material/MenuItem";
import Button from "@mui/material/Button";
import { Link, useNavigate, useParams, useLocation } from 'react-router';
import DownloadIcon from '@mui/icons-material/Download';
import PaginatedLogsTable from "./components/PaginatedLogsTable";
import PageHeader from "./components/PageHeader";
import FilterToolbar from "./components/FilterToolbar";
import ViewportPage from "./components/ViewportPage";
import useLogSearch from "./hooks/useLogSearch";
import PioreactorsIcon from './components/PioreactorsIcon';
import { textIcon } from "./theme";
import { byUnit, sortNatural } from "./utils/naturalSort";

function SystemLogs(props) {

  const location = useLocation();
  const search = useLogSearch();
  const {pioreactorUnit} = useParams();
  const [logLevel, setLogLevel] = useState(() => {
    return localStorage.getItem("systemLogLevel") || "DEBUG";
  });
  const [units, setUnits] = useState([])
  const hasMultipleUnits = units.length > 1;
  const selectedUnitValue = hasMultipleUnits
    ? (pioreactorUnit ? pioreactorUnit : "$broadcast")
    : (units[0] || "");
  const navigate = useNavigate();

  useEffect(() => {
    localStorage.setItem("systemLogLevel", logLevel);
  }, [logLevel]);


  useDocumentTitle(props.title);

  useEffect(() => {
    async function fetchUnits() {
      try {
        const response = await fetch(`/api/units`);
        if (response.ok) {
          const units = await response.json();
          setUnits(sortNatural(units.map(byUnit)));
        } else {
          console.error('Failed to fetch units:', response.statusText);
        }
      } catch (error) {
        console.error('Error fetching units:', error);
      }
    };

      fetchUnits()
  }, [location])

  const searchSuffix = search.query ? `?q=${encodeURIComponent(search.query)}` : "";
  const onSelectionChange = (event) => {
    // go to the selected units /log/<unit> page

    if (event.target.value === "$broadcast"){
      navigate(`/system-logs/${searchSuffix}`);
    }
    else{
      navigate(`/system-logs/${event.target.value}${searchSuffix}`);
    }
  }

  const exportLogsQueryParams = new URLSearchParams();
  exportLogsQueryParams.append("experiment", "$experiment");
  exportLogsQueryParams.append("datasets", "logs");
  exportLogsQueryParams.set("partition_by_unit", pioreactorUnit ? "true" : "false");
  const exportLogsHref = `/export-data?${exportLogsQueryParams.toString()}`;


  return (
    <ViewportPage>
      <PageHeader
        title="System logs"
        actions={(
          <Button to={exportLogsHref} component={Link} color="primary">
            <DownloadIcon fontSize="small" sx={textIcon}/> Export system logs
          </Button>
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
          value={selectedUnitValue}
          onChange={onSelectionChange}
          sx={{ width: 320, maxWidth: "100%" }}
        >
          {hasMultipleUnits && (
            <MenuItem value="$broadcast"><PioreactorsIcon fontSize="small" sx={{verticalAlign: "middle", mr: 1}} />All Pioreactors</MenuItem>
          )}
          {units.map((unit) => (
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
      </FilterToolbar>
      <PaginatedLogsTable pioreactorUnit={pioreactorUnit} experiment={"$experiment"} logLevel={logLevel} search={search.query} />
    </ViewportPage>
  );
}
export default SystemLogs;
