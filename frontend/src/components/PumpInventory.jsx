import { useState } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Divider,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ExpandMore from "@mui/icons-material/ExpandMore";
import Add from "@mui/icons-material/Add";
import { aerationPump, generic, modelFor, peristaltic, pumpImage } from "./pumpModels";
import CheckCircle from "@mui/icons-material/CheckCircle";
import { useConfirm } from "material-ui-confirm";
import { textIcon } from "../theme";
import Close from "./DialogCloseButton";
import UnitIcon from "./PioreactorIcon";
import EmptyState from "./EmptyState";
import LoadingState from "./LoadingState";
import CalibrationSessionDialog from "./CalibrationSessionDialog";
import PwmPortPicker, { illustratedHats } from "./PwmPortPicker";
import usePumps, { AERATION_MODEL, isAerationPump, pumpHardwareLabel } from "../hooks/usePumps";

const labels = {
  media: "Media",
  alt_media: "Alternate media",
  waste: "Waste",
  inflow: "Inflow",
  outflow: "Outflow",
  untracked: "Untracked",
};
const toPumpName = (text) => text.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_/, "");
const noRole = "Not assigned";
const roles = { Inflow: ["Media", "Alternate media"], Outflow: ["Waste"], Untracked: [] };

function pumpNameError(name, others) {
  if (others.some((p) => p.name === name)) return "This name is in use on this unit.";
  if (name.length > 64) return "Use at most 64 characters.";
  if (others.some((p) => p.role === name)) {
    return "This name is reserved for a role already in use. Choose another name.";
  }
  return "";
}
function Choice({ label, value, options, optionLabel = (x) => x, onChange, helperText, disabled }) {
  return (
    <TextField
      select
      disabled={disabled}
      fullWidth
      label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      helperText={helperText}
    >
      {options.map((x) => (
        <MenuItem key={x} value={x}>
          {optionLabel(x)}
        </MenuItem>
      ))}
    </TextField>
  );
}
function Editor({ unit, pumps, current, close, save, saving, error }) {
  const others = pumps.filter((p) => p !== current);
  const ports = current ? [current.port, ...unit.ports] : unit.ports;
  const [model, setModel] = useState(current ? modelFor(current) : null);
  const [moreOpen, setMoreOpen] = useState(false);
  const [choosing, setChoosing] = useState(!current);
  const [port, setPort] = useState(current?.port ?? ports[0]);
  const [name, setName] = useState(current?.name ?? "");
  const [manualTracking, setTracking] = useState(labels[current?.tracking] ?? "Inflow");
  const [manualRole, setRole] = useState(labels[current?.role] ?? noRole);
  const nameError = pumpNameError(name, others);
  const reserved = !nameError && ["media", "alt_media", "waste"].includes(name);
  const role = reserved ? labels[name] : manualRole;
  const tracking = reserved ? (name === "waste" ? "Outflow" : "Inflow") : manualTracking;
  const available = roles[tracking].filter((r) => !others.some((p) => labels[p.role] === r));
  const illustrated = illustratedHats.includes(unit.hat);
  const title = current ? "Edit pump" : "Add pump";
  const aeration = model === aerationPump;
  const valid = aeration || (name && !nameError);
  function chooseModel(choice) {
    setModel(choice);
    setChoosing(false);
  }
  function choices(models) {
    return (
      <Box sx={{ display: "grid", gridTemplateColumns: "repeat(2, minmax(0, 1fr))", gap: 1.5 }}>
        {models.map((m) => {
          const compact = m === generic;
          const selected = m === model;
          const installed = m === aerationPump && pumps.some(isAerationPump);
          return (
            <ButtonBase
              key={m.name}
              aria-pressed={selected}
              disabled={installed}
              onClick={() => chooseModel(m)}
              sx={{
                display: "flex",
                flexDirection: compact ? "row" : { xs: "column", sm: "row" },
                justifyContent: compact ? "center" : "flex-start",
                textAlign: { xs: "center", sm: "left" },
                gap: 1.5,
                py: 1.5,
                px: compact ? 0.5 : 1.5,
                border: 1,
                borderColor: selected ? "primary.main" : "divider",
                borderRadius: 1,
                bgcolor: selected ? "action.selected" : "background.paper",
                boxShadow: selected ? (theme) => `inset 0 0 0 1px ${theme.palette.primary.main}` : "none",
                "&.Mui-disabled img": { opacity: 0.42 },
                "&.Mui-disabled": { color: "text.secondary" },
                "&:hover": { borderColor: "primary.main", bgcolor: "action.hover" },
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                  outlineOffset: 2,
                },
              }}
            >
              {selected && !compact && (
                <CheckCircle fontSize="small" color="primary" sx={{ position: "absolute", top: 8, right: 8 }} />
              )}
              {!compact && pumpImage(m, { xs: "90%", sm: 130 }, { xs: 86, sm: 130 })}
              <Box component="span" sx={{ minWidth: 0 }}>
                <Typography component="span" variant={compact ? "body2" : "body1"} sx={{ display: "block", fontWeight: 500 }}>
                  {m.name}
                </Typography>{" "}
                {installed && (
                  <Typography component="span" variant="caption" sx={{ display: "block" }}>
                    Already installed
                  </Typography>
                )}
              </Box>
            </ButtonBase>
          );
        })}
      </Box>
    );
  }
  const pumpOnPort = (x) => others.find((p) => p.port === x);
  const swapped = pumpOnPort(port);
  const swapNote = swapped && `${swapped.name} will move to port ${current.port}. Check that the wiring matches.`;
  const portPicker = illustrated ? (
    <Box>
      <PwmPortPicker value={port} currentPort={current?.port} freePorts={ports} otherPumps={others} onChange={setPort} />
      <Typography role="status" variant="body2" sx={{ mt: swapNote ? 1 : 0 }}>
        {swapNote}
      </Typography>
    </Box>
  ) : (
    <Box sx={{ minWidth: 140 }}>
      <Choice
        label="PWM port"
        value={port}
        options={current ? [...ports, ...others.map((p) => p.port)].sort() : ports}
        optionLabel={(x) => (pumpOnPort(x) ? `${x} (swap with ${pumpOnPort(x).name})` : x)}
        onChange={setPort}
        helperText={swapNote}
      />
    </Box>
  );
  return (
    <Dialog
      open
      fullWidth
      maxWidth="sm"
      onClose={saving ? undefined : close}
      aria-labelledby="pump-title"
      slotProps={{
        paper: {
          sx: {
            m: 2,
            width: "calc(100% - 32px)",
            maxHeight: "calc(100% - 32px)",
          },
        },
      }}
    >
      <DialogTitle id="pump-title">
        <Stack
          component="span"
          direction="row"
          spacing={0.5}
          sx={{ alignItems: "center", typography: "body2", color: "text.secondary", mb: 0.5 }}
        >
          <UnitIcon fontSize="small" />
          <span>
            {unit.id}
          </span>
        </Stack>
        {choosing ? "Choose a pump model" : title}
        <Close disabled={saving} onClick={close} />
      </DialogTitle>
      {choosing ? (
        <DialogContent sx={{ pt: 0, pb: 1.5, px: { xs: 2, sm: 3 } }}>
          {choices([peristaltic, aerationPump])}
          <Divider sx={{ mt: 2, mb: 1 }} />
          <Button
            aria-expanded={moreOpen}
            onClick={() => setMoreOpen(!moreOpen)}
            sx={{ width: "100%", justifyContent: "space-between", color: "text.primary", px: 0 }}
          >
            More
            <ExpandMore sx={{ transform: moreOpen ? "rotate(180deg)" : "none" }} />
          </Button>
          {moreOpen && choices([generic])}
        </DialogContent>
      ) : (
        <>
          <DialogContent>
            <Stack
              spacing={2.5}
              component="form"
              id="pump-form"
              onSubmit={(e) => {
                e.preventDefault();
                if (!valid || saving) return;
                const action = current ? "edit" : "add";
                if (aeration) {
                  save(action, current, { model: AERATION_MODEL, port });
                } else {
                  save(action, current, {
                    ...(model === generic && { model: generic.id }),
                    port,
                    name,
                    tracking: tracking.toLowerCase(),
                    role: role === noRole ? null : Object.keys(labels).find((key) => labels[key] === role),
                  });
                }
              }}
            >
              <Stack direction="row" sx={{ alignItems: "center" }} spacing={1.5}>
                {pumpImage(model, 84, 62)}
                <Typography sx={{ flex: 1, fontWeight: 500 }}>
                  {model.name}
                </Typography>
                {!current && (
                  <Button disabled={saving} onClick={() => setChoosing(true)}>
                    Change model
                  </Button>
                )}
              </Stack>
              {model === generic && (
                <Typography variant="body2" color="text.secondary">
                  Check that your pump is compatible with this HAT’s PWM output. Calibrate it before use.
                </Typography>
              )}
              {error && <Alert severity="error">{error}</Alert>}
              {aeration ? (
                <>
                  {portPicker}
                  <Typography variant="body2" color="text.secondary">
                    The Air Bubbler plugin controls this pump. You can install it from Plugins.
                  </Typography>
                </>
              ) : (
                <>
                  <Stack
                    direction={{ xs: "column", sm: illustrated ? "column" : "row" }}
                    spacing={illustrated ? 2.5 : 2}
                  >
                    <TextField
                      fullWidth
                      required
                      label="Pump name"
                      placeholder="e.g. media"
                      value={name}
                      onChange={(e) => setName(toPumpName(e.target.value))}
                      error={Boolean(nameError)}
                      helperText={nameError || (reserved
                        ? "This name sets the automation role and volume tracking."
                        : "Use this name in commands and profiles.")}
                    />
                    {portPicker}
                  </Stack>
                  <Choice
                    label="Volume tracking"
                    disabled={reserved}
                    value={tracking}
                    options={Object.keys(roles)}
                    onChange={(t) => {
                      setTracking(t);
                      setRole(noRole);
                    }}
                    helperText={
                      {
                        Inflow: "Adds to the culture volume.",
                        Outflow: "Subtracts from the culture volume.",
                        Untracked: "Leaves the culture volume unchanged.",
                      }[tracking]
                    }
                  />
                  <Choice
                    label="Role in built-in automations"
                    disabled={reserved}
                    value={role}
                    options={[noRole, ...available]}
                    onChange={setRole}
                    helperText={
                      tracking === "Untracked"
                        ? "Untracked pumps have no automation role."
                        : !available.length
                          ? "All compatible roles are in use."
                          : role === noRole
                            ? "You can still run this pump manually or by name in profiles."
                            : `Built-in automations will use this pump for ${role.toLowerCase()}.`
                    }
                  />
                </>
              )}
            </Stack>
          </DialogContent>
          <DialogActions sx={{ flexWrap: "wrap" }}>
            <Button color="secondary" disabled={saving} onClick={close}>
              Cancel
            </Button>
            <Button
              form="pump-form"
              type="submit"
              variant="contained"
              disabled={!valid || saving}
            >
              {saving ? "Saving..." : current ? "Save changes" : title}
            </Button>
          </DialogActions>
        </>
      )}
    </Dialog>
  );
}
export default function PumpInventory({ unit, inDialog = false, onPumpsChanged }) {
  const { data, error, changePump, refresh } = usePumps(unit);
  const [editing, setEditing] = useState(null);
  const [protocol, setProtocol] = useState(null);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const confirm = useConfirm();
  if (error) return <Alert severity="error">{error}</Alert>;
  if (!data) return <LoadingState label="Loading pumps" />;
  const { pumps, ports } = data;
  function edit(pump) {
    setMessage("");
    setEditing(pump);
  }
  async function save(action, pump, values) {
    if (action === "remove" && pump.has_active_calibration) {
      const { confirmed } = await confirm({
        title: `Remove ${pump.name}?`,
        description: `This will free PWM port ${pump.port} and deactivate the pump's calibration. Reinstalling the pump will require recalibration.`,
        confirmationText: "Remove pump",
        confirmationButtonProps: { color: "primary", variant: "contained" },
        cancellationButtonProps: { color: "secondary" },
      });
      if (!confirmed) return;
    }
    setMessage("");
    setSaving(true);
    try {
      await changePump({ action, pump_id: pump?.id ?? "", values: values ?? {} });
      onPumpsChanged?.(action);
      setEditing(null);
    } catch (e) {
      setMessage(e.message);
    } finally {
      setSaving(false);
    }
  }
  const addPump = (
    <Button disabled={saving || !ports.length} onClick={() => edit({})}>
      <Add fontSize="small" sx={textIcon} />
      Add pump
    </Button>
  );
  return (
    <>
      {!inDialog && (
        <Stack direction="row" sx={{ alignItems: "center", justifyContent: "space-between", py: 1 }}>
          <Typography component="h3" variant="subtitle1" sx={{ fontWeight: 500 }}>
            Pumps
          </Typography>
          {addPump}
        </Stack>
      )}
      {message && !editing && <Alert severity="error">{message}</Alert>}
      {!pumps.length && <EmptyState>No pumps installed.</EmptyState>}
      {pumps.map((p, index) => (
        <Box key={p.id} sx={{ containerType: "inline-size", py: 1, borderTop: index ? 1 : 0, borderColor: "divider" }}>
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: "auto minmax(0, 1fr)",
              columnGap: 1.5,
              alignItems: "center",
              "@container (min-width: 500px)": {
                gridTemplateColumns: "auto minmax(0, 1fr) auto",
              },
            }}
          >
            {pumpImage(modelFor(p), 64, 54)}
            <Box sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
              <Typography sx={{ fontWeight: 500 }}>{p.name}</Typography>
              <Typography variant="body2" color="text.secondary">
                {pumpHardwareLabel(p)}
              </Typography>
            </Box>
            <Stack direction="row" sx={{ gridColumn: "-2 / -1", flexWrap: "wrap", ml: -1, "& button": { minWidth: 0, px: 1 } }}>
              {!isAerationPump(p) && (
                <Button
                  disabled={saving}
                  onClick={() =>
                    setProtocol({
                      target_device: p.id,
                      protocol_name: "duration_based",
                      title: `Calibrate ${p.name} (pump)`,
                    })
                  }
                >
                  {p.has_active_calibration ? "Recalibrate" : "Calibrate"}
                </Button>
              )}
              <Button disabled={saving} onClick={() => edit(p)}>
                Edit
              </Button>
              <Button disabled={saving} color="secondary" onClick={() => save("remove", p)}>
                Remove
              </Button>
            </Stack>
          </Box>
        </Box>
      ))}
      <Divider />
      {inDialog && <Box sx={{ textAlign: "right", pt: 1 }}>{addPump}</Box>}
      {editing && (
        <Editor
          unit={{ id: unit, ...data }}
          pumps={pumps}
          current={editing.id ? editing : null}
          close={() => edit(null)}
          save={save}
          saving={saving}
          error={message}
        />
      )}
      {protocol && (
        <CalibrationSessionDialog open unit={unit} protocol={protocol} onComplete={refresh} onClose={() => setProtocol(null)} />
      )}
    </>
  );
}
