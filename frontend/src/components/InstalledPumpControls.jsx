import { Alert, Box, Divider, Typography } from "@mui/material";
import ActionDosingForm from "./ActionDosingForm";

export default function InstalledPumpControls({
  pumps,
  unit,
  experiment,
  jobs,
  currentVolumeMl,
  thresholdMl,
}) {
  return (
    <>
      {pumps.some((p) => p.tracking === "inflow") && (
        <Alert severity="warning" sx={{ my: 1 }}>
          Check the available volume before adding liquid.
        </Alert>
      )}
      {pumps.map((p) => {
        const action =
          { media: "add_media", alt_media: "add_alt_media", waste: "remove_waste" }[p.role] ?? "run_pump";
        return (
          <Box key={p.id} sx={{ my: 2 }}>
            <Typography>{p.name}</Typography>
            <Typography variant="body2" color="text.secondary">
              Port {p.port} · {p.tracking}
              {p.role ? " · " + p.role.replace("_", " ") : ""}
            </Typography>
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
