import Box from "@mui/material/Box";
import { uiColors } from "../theme/colors";

// Page-level filters and selectors that sit on the page canvas, directly below the PageHeader.
export default function FilterToolbar({ children }) {
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        flexWrap: "wrap",
        gap: 2,
        mb: 2,
        "& .MuiOutlinedInput-root, & .MuiToggleButtonGroup-root": { backgroundColor: uiColors.surface },
      }}
    >
      {children}
    </Box>
  );
}
