import Box from "@mui/material/Box";
import WaterDropOutlined from "@mui/icons-material/WaterDropOutlined";
import { isAerationPump } from "../hooks/usePumps";

export const peristaltic = { name: "Peristaltic", src: "/static/svgs/peristaltic-v1.0.svg" };
export const aerationPump = { name: "Aeration", src: "/static/svgs/aeration-kit.svg" };
export const generic = { name: "Generic PWM pump", id: "generic-pwm" };
export function modelFor(pump) {
  if (isAerationPump(pump)) return aerationPump;
  return pump.model === generic.id ? generic : peristaltic;
}

export function pumpImage(model, width, height) {
  if (model === generic) {
    return (
      <Box sx={{ width, height, display: "grid", placeItems: "center" }}>
        <WaterDropOutlined color="action" fontSize="large" />
      </Box>
    );
  }
  return (
    <Box
      component="img"
      src={model.src}
      alt=""
      sx={{ width, height, objectFit: "contain", maxWidth: "100%", flexShrink: 0 }}
    />
  );
}
