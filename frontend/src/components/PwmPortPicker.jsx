import { Box, FormControl, FormControlLabel, FormLabel, Radio, RadioGroup, Typography } from "@mui/material";

// HAT v1.0, v1.1 and v1.2 share the port layout shown in the drawings.
export const illustratedHats = ["1.0", "1.1", "1.2"];

// Port 1 in the HAT drawing's coordinates. Each socket repeats along the same incline.
const socket = "20.55,13.55 27.45,14.13 25.73,18.01 25.73,25.01 17.95,24.35 17.95,17.35";

// The sockets are dark in both colour schemes, so the highlight doesn't follow the theme.
const socketStyles = {
  "& polygon": { fill: "transparent", stroke: "transparent", strokeWidth: 0.34, strokeLinejoin: "round" },
  "& .free, & .swap": { cursor: "pointer" },
  "& .taken, & .swap": { fill: "#000000A0" },
  "& .free:hover, & .swap:hover": { fill: "#B9A5FF33", stroke: "#B9A5FF" },
  "& .selected, & .selected:hover": { fill: "#B9A5FF66", stroke: "#D3C6FF" },
};

// `currentPort` is set when editing an installed pump, which can swap ports with another pump.
export default function PwmPortPicker({ value, currentPort, freePorts, otherPumps, onChange }) {
  const usedBy = Object.fromEntries(otherPumps.map((pump) => [pump.port, pump.name]));
  // Port 1 normally runs the stirring fan, so it's only listed when a pump could use it.
  const ports = [...new Set(["2", "3", "4", ...freePorts, ...Object.keys(usedBy)])].sort();
  const drawing = ports.includes("1") ? "hat-pwm-ports-open" : "hat-pwm-ports";

  const canSwap = (port) => Boolean(currentPort && usedBy[port]);
  const canSelect = (port) => freePorts.includes(port) || canSwap(port);

  function socketClass(port) {
    if (port === value) return "selected";
    if (canSwap(port)) return "swap";
    return freePorts.includes(port) ? "free" : "taken";
  }

  function portStatus(port) {
    if (freePorts.includes(port)) return "Available";
    if (!usedBy[port]) return "Unavailable";
    return canSwap(port) ? `Swap with ${usedBy[port]}` : `Used by ${usedBy[port]}`;
  }

  return (
    <FormControl component="fieldset" fullWidth>
      <FormLabel component="legend" id="pwm-port-label" sx={{ typography: "body2", mb: 1 }}>
        PWM port
      </FormLabel>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "minmax(0, 1fr)", sm: "minmax(0, 1.25fr) minmax(0, 1fr)" },
          gap: 2,
          alignItems: "center",
        }}
      >
        <Box
          sx={{
            position: "relative",
            aspectRatio: "59 / 28.8",
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            overflow: "hidden",
          }}
        >
          <Box
            component="img"
            alt=""
            src={`/static/svgs/${drawing}.svg`}
            sx={{ position: "absolute", inset: 0, width: "100%", height: "100%" }}
          />
          <Box
            component="svg"
            viewBox="0 0 59 28.8"
            aria-hidden="true"
            sx={{ position: "absolute", inset: 0, width: "100%", height: "100%", ...socketStyles }}
          >
            {ports
              .filter((port) => ["1", "2", "3", "4"].includes(port))
              .map((port) => (
                <polygon
                  key={port}
                  data-port={port}
                  className={socketClass(port)}
                  points={socket}
                  transform={`translate(${(port - 1) * 8.075} ${(port - 1) * 0.69})`}
                  onClick={canSelect(port) ? () => onChange(port) : undefined}
                />
              ))}
          </Box>
        </Box>
        <RadioGroup
          name="pwm-port"
          aria-labelledby="pwm-port-label"
          value={value}
          onChange={(event) => onChange(event.target.value)}
        >
          {ports.map((port) => {
            return (
              <FormControlLabel
                key={port}
                value={port}
                disabled={!canSelect(port)}
                control={<Radio size="small" />}
                label={
                  <>
                    <Typography component="span" sx={{ display: "block", fontWeight: 500, lineHeight: 1.3 }}>
                      Port {port}
                    </Typography>{" "}
                    <Typography
                      component="span"
                      variant="caption"
                      sx={{ display: "block", lineHeight: 1.3, overflowWrap: "anywhere" }}
                    >
                      {portStatus(port)}
                    </Typography>
                  </>
                }
                sx={{
                  m: 0,
                  pr: 1,
                  minHeight: 44,
                  borderRadius: 1,
                  bgcolor: port === value ? "action.selected" : "transparent",
                }}
              />
            );
          })}
        </RadioGroup>
      </Box>
    </FormControl>
  );
}
