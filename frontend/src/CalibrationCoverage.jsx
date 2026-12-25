import useDocumentTitle from "./hooks/useDocumentTitle";
import PageHeader from "./components/PageHeader";
import React from "react";
import { Link, useNavigate } from "react-router";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  Paper,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import CalibrationIcon from "./components/CalibrationIcon";
import { fetchTaskResult, getSuccessfulUnitTaskResults } from "./utils/tasks";
import PioreactorIcon from "./components/PioreactorIcon";
import {
  COVERAGE_STATUS,
  deriveCalibrationCoverageMatrix,
} from "./utils/calibration_coverage_matrix";
import { copySelectedTableRowsAsTsv } from "./utils/tableCopy";
import { textIcon } from "./theme";

function coverageCellCopyValue(cell) {
  if (cell?.status === COVERAGE_STATUS.ACTIVE) {
    return cell.calibrationName || "Active";
  }
  if (cell?.status === COVERAGE_STATUS.AVAILABLE_NOT_ACTIVE) {
    return "Active calibration not set";
  }
  if (cell?.status === COVERAGE_STATUS.MISSING) {
    return "Not calibrated";
  }
  return "";
}

const HIGHLIGHTABLE_CHIP_SX = {
  userSelect: "text",
  WebkitUserSelect: "text",
  "& .MuiChip-icon": {
    userSelect: "none",
    WebkitUserSelect: "none",
  },
  "& .MuiChip-label": {
    fontWeight: 600,
    userSelect: "text",
    WebkitUserSelect: "text",
  },
};

function CoverageCell({ cell, onNavigate }) {
  const hasLink = Boolean(cell?.detailPath);
  const hasCalibrationLink = Boolean(cell?.detailPath && cell?.calibrationName);
  const status = cell?.status;

  return (
    <TableCell align="left" data-copy-value={coverageCellCopyValue(cell)} sx={{ minWidth: 140 }}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap", minHeight: 32 }}>
        {status === COVERAGE_STATUS.ACTIVE && hasCalibrationLink && (
          <Chip
            size="small"
            icon={<CalibrationIcon />}
            label={cell.calibrationName}
            data-calibration-name={cell.calibrationName}
            clickable
            onClick={() => onNavigate(cell.detailPath)}
          />
        )}

        {status === COVERAGE_STATUS.AVAILABLE_NOT_ACTIVE && hasLink && (
          <Box sx={{ display: "flex", alignItems: "center", justifyContent: "flex-start", width: "100%" }}>
            <Typography component="span" variant="body2" color="text.secondary">
              Active calibration not set
            </Typography>
          </Box>
        )}

        {status === COVERAGE_STATUS.MISSING && (
          <Box sx={{ display: "flex", alignItems: "center", justifyContent: "flex-start", width: "100%" }}>
            <Typography component="span" variant="body2" color="text.secondary">
              Not calibrated
            </Typography>
          </Box>
        )}

        {status === COVERAGE_STATUS.UNKNOWN && (
          <Typography component="span" variant="caption" color="text.secondary">

          </Typography>
        )}
      </Box>
    </TableCell>
  );
}

function CalibrationCoverage(props) {
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState(null);
  const [matrix, setMatrix] = React.useState({ units: [], devices: [], cells: {} });
  const navigate = useNavigate();

  useDocumentTitle(props.title);

  React.useEffect(() => {
    const load = async () => {
      setLoading(true);
      setError(null);

      try {
        const [activeResult, availableResult] = await Promise.all([
          fetchTaskResult("/api/workers/$broadcast/active_calibrations"),
          fetchTaskResult("/api/workers/$broadcast/calibrations"),
        ]);

        const activeByUnit = getSuccessfulUnitTaskResults(activeResult);
        const availableByUnit = getSuccessfulUnitTaskResults(availableResult);
        const matrix = deriveCalibrationCoverageMatrix(availableByUnit, activeByUnit);
        const labels = {};
        for (const unit of matrix.units) {
          for (const device of matrix.devices) {
            const label = activeByUnit[unit]?.[device]?.device_label ?? availableByUnit[unit]?.[device]?.[0]?.device_label;
            if (label) labels[device] = label;
          }
        }
        setMatrix({ ...matrix, labels });
      } catch (err) {
        setError(err.message || "Failed to load calibration coverage matrix.");
      } finally {
        setLoading(false);
      }
    };

    load();
  }, []);

  return (
    <React.Fragment>
      <PageHeader
        title="Calibration status"
        actions={(
          <Button
            color="primary"
            onClick={() => navigate("/calibrations")}
          >
            <ArrowBackIcon fontSize="small" sx={textIcon} /> Back to calibrations
          </Button>
        )}
      />

      {loading && (
        <Box sx={{ textAlign: "center", mt: "2rem" }}>
          <CircularProgress />
        </Box>
      )}

      {!loading && error && (
        <Typography color="error" sx={{ mb: 2 }}>
          {error}
        </Typography>
      )}

      {!loading && !error && matrix.units.length === 0 && (
        <Typography color="text.secondary">
          No units were returned by the calibration APIs.
        </Typography>
      )}

      {!loading && !error && matrix.units.length > 0 && (
        <Paper sx={{ width: { xs: "100%", md: "100%" }, mx: "auto" }}>
          <TableContainer onCopy={copySelectedTableRowsAsTsv} sx={{ maxHeight: "68vh" }}>
            <Table size="small" stickyHeader>
              <TableHead>
                <TableRow>
                  <TableCell
                    sx={{
                      minWidth: 120,
                      backgroundColor: (theme) => theme.palette.action.hover,
                    }}
                  >
                    Pioreactor
                  </TableCell>
                  {matrix.devices.map((device) => (
                    <TableCell key={device} align="left" sx={{ minWidth: 140 }}>
                      {matrix.labels[device] ?? device}
                    </TableCell>
                  ))}
                </TableRow>
              </TableHead>
              <TableBody>
                {matrix.units.map((unit) => (
                  <TableRow key={unit} hover>
                    <TableCell
                      component="th"
                      scope="row"
                      data-copy-value={unit}
                      sx={{
                        backgroundColor: (theme) => theme.palette.action.hover,
                      }}
                    >
                      <Chip
                        size="small"
                        icon={<PioreactorIcon />}
                        label={unit}
                        data-pioreactor-unit={unit}
                        clickable
                        component={Link}
                        to={`/calibrations/${encodeURIComponent(unit)}`}
                        sx={HIGHLIGHTABLE_CHIP_SX}
                      />
                    </TableCell>
                    {matrix.devices.map((device) => (
                      <CoverageCell
                        key={`${unit}-${device}`}
                        cell={matrix.cells?.[unit]?.[device]}
                        onNavigate={(path) => navigate(path)}
                      />
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </Paper>
      )}
    </React.Fragment>
  );
}

export default CalibrationCoverage;
