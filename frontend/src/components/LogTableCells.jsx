import Chip from "@mui/material/Chip";
import { Link } from "react-router";
import PioreactorIcon from "./PioreactorIcon";
import { logUnitPath } from "../utils/url";
import TableCell from "@mui/material/TableCell";
import { styled } from "@mui/material/styles";
import { ERROR_COLOR, WARNING_COLOR, NOTICE_COLOR } from "../utils/color";
import { uiColors } from "../theme/colors";

export const LogTableCell = styled(TableCell, {
  shouldForwardProp: (prop) => prop !== "level",
})(({ level }) => ({
  padding: "6px 6px 6px 10px",
  fontSize: 13,
  backgroundColor:
    level === "ERROR" ? ERROR_COLOR :
    level === "WARNING" ? WARNING_COLOR :
    level === "NOTICE" ? NOTICE_COLOR : "inherit",
  whiteSpace: "normal",
  overflowWrap: "anywhere",
  "&.MuiTableCell-head": { backgroundColor: uiColors.surface },
}));

export const LogTimeTableCell = styled(LogTableCell)({ whiteSpace: "pre" });

// Sources are short job names; keep them on one line instead of letting long messages squeeze them.
export const LogSourceTableCell = styled(LogTableCell)({ whiteSpace: "nowrap" });

const HIGHLIGHTABLE_CHIP_SX = {
  maxWidth: "none",
  userSelect: "text",
  WebkitUserSelect: "text",
  "& .MuiChip-icon": {
    userSelect: "none",
    WebkitUserSelect: "none",
  },
  "& .MuiChip-label": {
    userSelect: "text",
    WebkitUserSelect: "text",
  },
};

export function LogUnitChip({ unit, unitLabel, experiment }) {
  return (
    <Chip
      size="small"
      icon={<PioreactorIcon />}
      label={unitLabel ? `${unitLabel} / ${unit}` : unit}
      clickable
      component={Link}
      to={logUnitPath(unit, experiment)}
      data-pioreactor-unit={unit}
      sx={HIGHLIGHTABLE_CHIP_SX}
    />
  );
}
