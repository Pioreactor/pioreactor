import { uiColors } from "../theme/colors";
import { Badge } from "@mui/material";
import PioreactorIcon from "./PioreactorIcon"; // Adjust the import path as needed

export function modelBadgeContent(model, models) {
  if (!model) return null;
  if (model.model_name?.endsWith("XR")) return "XR";
  return models?.find(item =>
    item.model_name === model.model_name && String(item.model_version) === String(model.model_version)
  )?.reactor_capacity_ml ?? null;
}

const PioreactorIconWithModel = ({ badgeContent, color }) => {

  return (
    <Badge
      anchorOrigin={{
        vertical: "top",
        horizontal: "right",
      }}
      sx={{
        display: { xs: "none", sm: "none", md: "inline" },
        mr: "8px",
        "& .MuiBadge-badge": {
          backgroundColor: uiColors.subtleBackground,
          color: uiColors.text,
          padding: "0px",
          fontSize: "10px",
          fontWeight: "900",
          height: "16px",
          minWidth: "16px",
          top: "10%",
          right: "20%",
        },
      }}
      max={9999}
      badgeContent={badgeContent}
      overlap="circular"
      color="primary"
      showZero={true}
    >
      <PioreactorIcon
        sx={{ verticalAlign: "middle", display: { xs: "none", sm: "none", md: "inline" }, color: color}}
      />
    </Badge>
  );
};

export default PioreactorIconWithModel;
