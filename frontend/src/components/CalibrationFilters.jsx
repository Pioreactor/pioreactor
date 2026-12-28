import { Box, FormControl, FormControlLabel, FormLabel, MenuItem, Select, Switch } from "@mui/material";
import PioreactorsIcon from "./PioreactorsIcon";

const fieldSx = { width: { xs: "100%", sm: 200 }, maxWidth: "100%" };

export default function CalibrationFilters({
  workers, selectedUnit, onUnitChange,
  devices, deviceLabels = {}, selectedDevice, onDeviceChange,
  onlyActive, onActiveChange, activeLabel,
}) {
  return (
    <Box sx={{ display: "flex", alignItems: "flex-end", flexWrap: "wrap", gap: 2, mb: 2 }}>
      <FormControl size="small" variant="standard" sx={fieldSx}>
        <FormLabel id="pioreactor-select-label">Pioreactor</FormLabel>
        <Select labelId="pioreactor-select-label" value={selectedUnit} onChange={onUnitChange}>
          {workers.map((worker) => (
            <MenuItem key={worker} value={worker}>{worker}</MenuItem>
          ))}
          {workers.length > 1 && (
            <MenuItem value="$broadcast">
              <PioreactorsIcon fontSize="small" sx={{ verticalAlign: "middle", mx: 0.5 }} /> All Pioreactors
            </MenuItem>
          )}
        </Select>
      </FormControl>
      <FormControl size="small" variant="standard" sx={fieldSx}>
        <FormLabel id="device-select-label">Device</FormLabel>
        <Select labelId="device-select-label" value={selectedDevice} onChange={onDeviceChange}>
          {devices.map((device) => (
            <MenuItem key={device} value={device}>{deviceLabels[device] ?? device}</MenuItem>
          ))}
        </Select>
      </FormControl>
      <FormControlLabel
        sx={{ ml: { xs: 0, sm: "auto" }, mr: 0, minHeight: 32 }}
        control={<Switch checked={onlyActive} onChange={onActiveChange} size="small" />}
        label={activeLabel}
      />
    </Box>
  );
}
