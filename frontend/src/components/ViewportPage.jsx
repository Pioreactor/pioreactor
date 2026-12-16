import Box from "@mui/material/Box";

// Fills the window below the app bar, so a child with `flex: 1` scrolls inside itself instead of the page.
// The heights match the main element's top padding (App.jsx) plus a 16px gap at the bottom.
export default function ViewportPage({ children }) {
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: { xs: "calc(100dvh - 128px)", sm: "calc(100dvh - 88px)" },
        minHeight: 480,
      }}
    >
      {children}
    </Box>
  );
}
