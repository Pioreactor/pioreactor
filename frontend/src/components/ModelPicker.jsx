import { useState } from "react";
import { Box, Button, ButtonBase, Dialog, DialogContent, DialogTitle, Divider, Typography } from "@mui/material";
import EditOutlined from "@mui/icons-material/EditOutlined";
import CheckCircle from "@mui/icons-material/CheckCircle";
import ExpandMore from "@mui/icons-material/ExpandMore";
import PioreactorIcon from "./PioreactorIcon";
import DialogCloseButton from "./DialogCloseButton";

const drawings = {
  "pioreactor_20ml:1.5": ["20ml-v1.5", 166.3],
  "pioreactor_40ml:1.5": ["40ml-v1.5", 201.5],
  "pioreactor_20ml_XR:1.5": ["20ml-v1.5-xr", 166.3],
  "pioreactor_40ml_XR:1.5": ["40ml-v1.5-xr", 201.5],
  "pioreactor_20ml:1.0": ["20ml-v1.0", 131.9],
  "pioreactor_20ml:1.1": ["20ml-v1.1", 148.2],
  "pioreactor_40ml:1.0": ["40ml-v1.0", 193.8],
};
const key = model => model && `${model.model_name}:${model.model_version}`;
const order = Object.keys(drawings);

export default function ModelPicker({models, value, onChange, disabled, inline, inactive, unit}) {
  const [open, setOpen] = useState(false);
  const [legacyOpen, setLegacyOpen] = useState(false);
  const selected = models.find(m => key(m) === key(value));
  const latest = models.filter(m => !m.is_legacy && (!m.is_contrib || drawings[key(m)]))
    .sort((a,b) => order.indexOf(key(a)) - order.indexOf(key(b)));
  const legacy = models.filter(m => m.is_legacy && (!m.is_contrib || drawings[key(m)]));
  const custom = models.filter(m => m.is_contrib && !drawings[key(m)]);

  function choices(items) {
    return (
      <Box sx={{display: "grid", gridTemplateColumns: "repeat(2, minmax(0, 1fr))", gap: 1.5}}>
        {items.map(m => {
          const current = m === selected;
          const drawing = drawings[key(m)];
          const label = m.display_name || m.model_name;
          return (
            <ButtonBase
              key={key(m)}
              aria-pressed={current}
              onClick={() => {
                setOpen(false);
                if (!current) onChange(m);
              }}
              sx={{
                border: 1, borderColor: current ? "primary.main" : "divider", borderRadius: 1,
                bgcolor: current ? "action.selected" : "background.paper", p: 1.5,
                boxShadow: current ? theme => `inset 0 0 0 1px ${theme.palette.primary.main}` : "none",
                display: "flex", flexDirection: {xs: "column", sm: "row"}, gap: 1,
                justifyContent: "flex-start", textAlign: {xs: "center", sm: "left"},
                "&:hover": {borderColor: "primary.main", bgcolor: "action.hover"},
                "&:focus-visible": {outline: "2px solid", outlineColor: "primary.main", outlineOffset: 2},
              }}
            >
              {current && <CheckCircle fontSize="small" color="primary" sx={{position: "absolute", top: 8, right: 8}} />}
              <Box component="span" sx={{width: "100%", maxWidth: {sm: 130}, height: "clamp(144px, 24vh, 224px)", display: "flex", alignItems: "flex-end", justifyContent: "center"}}>
                {drawing ? (
                  <Box component="img" alt="" src={`/static/svgs/pioreactor-${drawing[0]}.svg`}
                    sx={{height: `${100 * drawing[1] / 201.5}%`, maxWidth: "100%", objectFit: "contain", objectPosition: "bottom"}} />
                ) : <PioreactorIcon sx={{fontSize: 72, color: "text.secondary", alignSelf: "center"}} />}
              </Box>
              <Box component="span" sx={{minWidth: 0, overflowWrap: "anywhere"}}>
                <Typography component="span" sx={{fontWeight: 500, display: "block"}}>
                  {drawing ? `${m.model_name.split("_")[1].replace("ml", "")} mL${m.model_name.endsWith("_XR") ? " XR" : ""}` : label}
                </Typography>
                <Typography component="span" variant="body2" color="text.secondary">
                  {drawing && m.is_contrib ? label.replace(/^Pioreactor (?:20|40)ml(?: XR)?,? /i, "") : `v${m.model_version}`}
                </Typography>
              </Box>
            </ButtonBase>
          );
        })}
      </Box>
    );
  }

  return (
    <>
      <Button
        aria-label="Model" aria-haspopup="dialog" disabled={disabled}
        variant={inline ? "text" : "outlined"}
        onClick={() => {setLegacyOpen(Boolean(selected?.is_legacy)); setOpen(true);}}
        sx={{maxWidth: "100%", justifyContent: "space-between", textAlign: "left",
          color: inactive ? "text.disabled" : inline && !selected ? "error.main" : "text.primary",
          fontWeight: 400, fontSize: "1rem", ...(inline ? {p: 0, minWidth: 0} : {minHeight: 40, borderColor: "divider"})}}
      >
        {disabled && inline ? "Saving..." : selected?.display_name || (inline ? "No model selected" : "Choose model")}
        <EditOutlined color="action" sx={{fontSize: 16, ml: 1}} />
      </Button>
      <Dialog open={open} onClose={() => setOpen(false)} fullWidth maxWidth="sm" sx={{"& .MuiDialog-paper": {m: 2, width: "calc(100% - 32px)", maxHeight: "calc(100% - 32px)"}}}>
        <DialogTitle sx={{pr: 6}}>
          {unit && <Typography component="span" variant="body2" sx={{display: "block"}} color="text.secondary">{unit}</Typography>}
          Choose a Pioreactor model
        </DialogTitle>
        <DialogCloseButton onClick={() => setOpen(false)} />
        <DialogContent sx={{pt: 0, pb: 1.5, px: {xs: 2, sm: 3}}}>
          {choices(latest)}
          {custom.length > 0 && <>
            <Typography variant="subtitle2" component="h3" sx={{my: 1.5}}>Custom models</Typography>
            {choices(custom)}
          </>}
          {legacy.length > 0 && <>
            <Divider sx={{mt: 2, mb: 1}} />
            <Button aria-expanded={legacyOpen} onClick={() => setLegacyOpen(!legacyOpen)}
              sx={{width: "100%", justifyContent: "space-between", color: "text.primary", px: 0}}>
              Legacy models
              <ExpandMore sx={{transform: legacyOpen ? "rotate(180deg)" : "none"}} />
            </Button>
            {legacyOpen && choices(legacy)}
          </>}
        </DialogContent>
      </Dialog>
    </>
  );
}
