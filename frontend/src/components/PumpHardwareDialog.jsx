import { useRef, useState } from "react";
import { Button, Dialog, DialogContent, DialogTitle, Link, Typography } from "@mui/material";
import RouteOutlined from "@mui/icons-material/RouteOutlined";
import { textIcon } from "../theme";
import { uiColors } from "../theme/colors";
import DialogCloseButton from "./DialogCloseButton";
import PioreactorIcon from "./PioreactorIcon";
import PumpInventory from "./PumpInventory";

export default function PumpHardwareDialog({ unit, label, onPumpsChanged, inline = false, onClose }) {
  const [open, setOpen] = useState(false);
  const content = useRef(null);
  const close = () => {
    setOpen(false);
    onClose?.();
  };
  function handleChange(action) {
    // The focused Remove button disappears with its row.
    if (action === "remove") content.current?.focus();
    onPumpsChanged?.();
  }

  return (
    <>
      {inline ? (
        <Link component="button" type="button" variant="inherit" aria-haspopup="dialog"
          sx={{ verticalAlign: "baseline" }} onClick={() => setOpen(true)}>
          Add a pump
        </Link>
      ) : (
        <Button aria-haspopup="dialog" onClick={() => setOpen(true)}>
          <RouteOutlined fontSize="small" sx={textIcon} /> Pumps
        </Button>
      )}
      <Dialog open={open} onClose={close} fullWidth maxWidth="sm">
        <DialogTitle sx={{ pl: { xs: 2, sm: 3 }, pr: 6 }}>
          <Typography sx={{ fontSize: 13, color: uiColors.textSecondary }} gutterBottom>
            <PioreactorIcon sx={{ verticalAlign: "middle", fontSize: "1.2em" }} /> {label ? `${label} / ${unit}` : unit}
          </Typography>
          Pumps
          <DialogCloseButton onClick={close} />
        </DialogTitle>
        <DialogContent ref={content} tabIndex={-1} sx={{ px: { xs: 2, sm: 3 } }}>
          <PumpInventory key={unit} unit={unit} inDialog onPumpsChanged={handleChange} />
        </DialogContent>
      </Dialog>
    </>
  );
}
