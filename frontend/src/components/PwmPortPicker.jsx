import { Box, FormControl, FormControlLabel, FormLabel, Radio, RadioGroup, Typography } from "@mui/material";

// HAT v1.0, v1.1 and v1.2 share the port layout shown in the drawings.
export const illustratedHats = ["1.0", "1.1", "1.2"];

// Outline of port 2's socket. Coordinates belong to the overlay's viewBox, which covers the whole drawing.
const socket = [[585, 452], [732, 464], [697, 560], [690, 690], [528, 670], [532, 532]];
const outlines = Object.fromEntries(
  [1, 2, 3, 4].map((port) => [
    port,
    socket.map(([x, y]) => `${x + (port - 2) * 167},${y + (port - 2) * 13.5}`).join(" "),
  ]),
);

// The sockets are dark in both colour schemes, so the highlight doesn't follow the theme.
const socketStyles = {
  "& polygon": { fill: "transparent", stroke: "transparent", strokeWidth: 7, strokeLinejoin: "round" },
  "& .free": { cursor: "pointer" },
  "& .free:hover": { fill: "#B9A5FF33", stroke: "#B9A5FF" },
  "& .taken": { fill: "#000000A0" },
  "& .selected, & .selected:hover": { fill: "#B9A5FF66", stroke: "#D3C6FF" },
};

export default function PwmPortPicker({ value, freePorts, otherPumps, onChange }) {
  const usedBy = Object.fromEntries(otherPumps.map((pump) => [pump.port, pump.name]));
  // Port 1 normally runs the stirring fan, so it's only listed when a pump could use it.
  const ports = [...new Set(["2", "3", "4", ...freePorts, ...Object.keys(usedBy)])].sort();
  const drawing = ports.includes("1") ? "hat-pwm-ports-open" : "hat-pwm-ports";

  function socketClass(port) {
    if (port === value) return "selected";
    return freePorts.includes(port) ? "free" : "taken";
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
            viewBox="0 158 1211 591"
            aria-hidden="true"
            sx={{ position: "absolute", inset: 0, width: "100%", height: "100%", ...socketStyles }}
          >
            {ports
              .filter((port) => outlines[port])
              .map((port) => (
                <polygon
                  key={port}
                  data-port={port}
                  className={socketClass(port)}
                  points={outlines[port]}
                  onClick={freePorts.includes(port) ? () => onChange(port) : undefined}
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
            const free = freePorts.includes(port);
            const status = free ? "Available" : usedBy[port] ? `Used by ${usedBy[port]}` : "Unavailable";
            return (
              <FormControlLabel
                key={port}
                value={port}
                disabled={!free}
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
                      {status}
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
