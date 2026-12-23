import CircularProgress from "@mui/material/CircularProgress";
import CheckIcon from "@mui/icons-material/Check";
import ErrorOutlineOutlinedIcon from "@mui/icons-material/ErrorOutlineOutlined";
import IndeterminateCheckBoxIcon from "@mui/icons-material/IndeterminateCheckBoxOutlined";
import { disabledColor, lostRed, readyGreen } from "../utils/color";

export function isSelfTestRunningState(state) {
  return ["init", "ready", "sleeping"].includes(state);
}

export function SelfTestResultIcon({ result, settingKey }) {
  const value = result?.publishedSettings?.[settingKey]?.value;
  if (value === true) return <CheckIcon sx={{ color: readyGreen }} />;
  if (value === false) return <ErrorOutlineOutlinedIcon sx={{ color: lostRed }} />;
  if (isSelfTestRunningState(result?.state)) return <CircularProgress size={18} />;
  return <IndeterminateCheckBoxIcon sx={{ color: disabledColor }} />;
}

export function selfTestSecondary(selfTestResult, test) {
  if (test.secondaryKey !== "correlations_between_pds_and_leds") {
    return test.description || null;
  }
  const rawValue = selfTestResult?.publishedSettings?.correlations_between_pds_and_leds?.value;
  if (!rawValue) {
    return null;
  }
  try {
    const parsed = typeof rawValue === "string" ? JSON.parse(rawValue) : rawValue;
    if (Array.isArray(parsed)) {
      return parsed.map((ledPd) => `${ledPd[0]} ⇝ ${ledPd[1]}`).join(",  ");
    }
  } catch (error) {
    return null;
  }
  return null;
}
