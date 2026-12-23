import { uiColors } from "../theme/colors";
import { disconnectedGrey, lostRed } from "./color";

export function getIndicatorDotColor(state) {
  if (state === "disconnected") return disconnectedGrey;
  if (state === "lost") return lostRed;
  if (state === null) return uiColors.noData;
  return uiColors.online;
}

export function getIndicatorLabel(state, isActive) {
  if (state === "disconnected") {
    return isActive ? "Offline" : "Inactive, change status in Inventory";
  }
  if (state === "lost") return "Lost, something went wrong. Try manually power-cycling the unit.";
  if (state === null) return "Waiting for information...";
  return "Online";
}
