import { Alert, Box, Divider, Typography } from "@mui/material";
import PumpHardwareDialog from "./PumpHardwareDialog";
import LoadingState from "./LoadingState";
import ActionDosingForm from "./ActionDosingForm";

export default function InstalledPumpControls({
  pumps,
  refreshPumps,
  onPumpsChanged,
  error,
  unit,
  label,
  experiment,
  jobs,
  currentVolumeMl,
  thresholdMl,
}) {
  if (error) return <Alert severity="error">{error}</Alert>;
  if (!pumps) return <LoadingState label="Loading pumps" />;
  if (!pumps.length) {
    return (
      <Alert severity="info">
        No dosing pumps installed.{" "}
        <PumpHardwareDialog inline unit={unit} label={label} onPumpsChanged={onPumpsChanged} onClose={refreshPumps} />
      </Alert>
    );
  }

  return (
    <>
      {pumps.some((p) => p.tracking === "inflow") && (
        <Alert severity="warning" sx={{ my: 1 }}>
          Check the available volume before adding liquid.
        </Alert>
      )}
      {pumps.map((p) => {
        const action =
          { media: "add_media", alt_media: "add_alt_media", waste: "remove_waste" }[p.role] ?? `pump:${p.name}`;
        return (
          <Box key={p.id} sx={{ my: 2 }}>
            <Typography>{p.name}</Typography>
            <ActionDosingForm
              action={action}
              pump={p}
              unit={unit}
              experiment={experiment}
              job={jobs[action]}
              currentVolumeMl={currentVolumeMl}
              thresholdMl={thresholdMl}
            />
            <Divider sx={{ mt: 2 }} />
          </Box>
        );
      })}
    </>
  );
}
