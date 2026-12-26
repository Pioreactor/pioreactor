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
import Add from "@mui/icons-material/Add";
import CheckCircle from "@mui/icons-material/CheckCircle";
import { useConfirm } from "material-ui-confirm";
import { textIcon } from "../theme";
import Close from "./DialogCloseButton";
import UnitIcon from "./PioreactorIcon";
import EmptyState from "./EmptyState";
import LoadingState from "./LoadingState";
import CalibrationSessionDialog from "./CalibrationSessionDialog";
import PwmPortPicker, { illustratedHats } from "./PwmPortPicker";
import usePumps, { AERATION_MODEL, isAerationKit } from "../hooks/usePumps";

const labels = {
  media: "Media",
  alt_media: "Alternate media",
  waste: "Waste",
  inflow: "Inflow",
  outflow: "Outflow",
  untracked: "Untracked",
};
const aerationKit = { name: "Aeration kit", src: "/static/svgs/aeration-kit.svg" };
const models = [
  { name: "Peristaltic", version: "v1.0", src: "/static/svgs/peristaltic-v1.0.svg" },
  aerationKit,
  { name: "Peristaltic", version: "v1.5", src: "/static/svgs/peristaltic-v1.5.svg" },
  { name: "Peristaltic", version: "v2.0", src: "/static/svgs/peristaltic-v2.0.svg", requiresV2: true },
  { name: "Syringe", src: "/static/svgs/syringe-pump.svg", requiresV2: true },
];
const modelFor = (pump) => isAerationKit(pump) ? aerationKit : models[0];
const noRole = "Not assigned";
const roles = { Inflow: ["Media", "Alternate media"], Outflow: ["Waste"], Untracked: [] };
function image(model, width, height) {
  return (
    <Box
      component="img"
      src={model.src}
      alt=""
      sx={{ width, height, objectFit: "contain", maxWidth: "100%", flexShrink: 0 }}
    />
  );
}
function Choice({ label, value, options, onChange, helperText }) {
  return (
    <TextField
      select
      fullWidth
      label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      helperText={helperText}
    >
      {options.map((x) => (
        <MenuItem key={x} value={x}>
          {x}
        </MenuItem>
      ))}
    </TextField>
  );
}
function Editor({ unit, pumps, current, close, save, saving, error }) {
  const others = pumps.filter((p) => p !== current);
  const ports = current ? [current.port, ...unit.ports] : unit.ports;
  const [model, setModel] = useState(current ? modelFor(current) : null);
  const [choosing, setChoosing] = useState(!current);
  const [port, setPort] = useState(current?.port ?? ports[0]);
  const [name, setName] = useState(current?.name ?? "");
  const [tracking, setTracking] = useState(labels[current?.tracking] ?? "Inflow");
  const [role, setRole] = useState(labels[current?.role] ?? noRole);
  const available = roles[tracking].filter((r) => !others.some((p) => labels[p.role] === r));
  const duplicate = others.some((p) => p.name.toLowerCase() === name.trim().toLowerCase());
  const restricted = unit.hat !== "2.0";
  const illustrated = illustratedHats.includes(unit.hat);
  const title = current ? "Edit pump" : "Add pump";
  const aeration = model === aerationKit;
  const valid = aeration || (model === models[0] && name.trim() && !duplicate);
  const portPicker = illustrated ? (
    <PwmPortPicker value={port} freePorts={ports} otherPumps={others} onChange={setPort} />
  ) : (
    <Box sx={{ minWidth: 140 }}>
      <Choice label="PWM port" value={port} options={ports} onChange={setPort} />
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
        <DialogContent sx={{ pt: 0, px: { xs: 2, sm: 3 } }}>
          <Box sx={{ display: "grid", gridTemplateColumns: "repeat(2, minmax(0, 1fr))", gap: 1.5 }}>
            {models.map((m) => {
              const selected = m === model;
              const installed = m === aerationKit && pumps.some(isAerationKit);
              const unavailable = installed || (restricted && m.requiresV2);
              return (
                <ButtonBase
                  key={m.src}
                  aria-pressed={selected}
                  disabled={unavailable}
                  onClick={() => {
                    setModel(m);
                    setChoosing(false);
                  }}
                  sx={{
                    display: "flex",
                    flexDirection: { xs: "column", sm: "row" },
                    justifyContent: "flex-start",
                    textAlign: { xs: "center", sm: "left" },
                    gap: 1.5,
                    p: 1.5,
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
                  {selected && (
                    <CheckCircle fontSize="small" color="primary" sx={{ position: "absolute", top: 8, right: 8 }} />
                  )}
                  {image(m, { xs: "90%", sm: 130 }, { xs: 86, sm: 130 })}
                  <Box component="span" sx={{ minWidth: 0 }}>
                    <Typography component="span" sx={{ display: "block", fontWeight: 500 }}>
                      {m.name}
                    </Typography>{" "}
                    {m.version && (
                      <Typography component="span" variant="body2" color="text.secondary" sx={{ display: "block" }}>
                        {m.version}
                      </Typography>
                    )}
                    {unavailable && (
                      <Typography component="span" variant="caption" sx={{ display: "block" }}>
                        {installed ? "Already installed" : "Requires HAT\u00a0v2.0"}
                      </Typography>
                    )}
                  </Box>
                </ButtonBase>
              );
            })}
          </Box>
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
                    port,
                    name: name.trim(),
                    tracking: tracking.toLowerCase(),
                    role: role === noRole ? null : Object.keys(labels).find((key) => labels[key] === role),
                  });
                }
              }}
            >
              <Stack direction="row" sx={{ alignItems: "center" }} spacing={1.5}>
                {image(model, 84, 62)}
                <Typography sx={{ flex: 1, fontWeight: 500 }}>
                  {model.name} {model.version}
                </Typography>
                {!current && (
                  <Button disabled={saving} onClick={() => setChoosing(true)}>
                    Change model
                  </Button>
                )}
              </Stack>
              {error && <Alert severity="error">{error}</Alert>}
              {aeration ? (
                <>
                  {portPicker}
                  <Typography variant="body2" color="text.secondary">
                    The Air Bubbler plugin controls this pump. You can install it from Plugins.
                  </Typography>
                </>
              ) : model !== models[0] ? (
                <Typography>This pump is a preview. Only Peristaltic v1.0 and the Aeration kit can be installed.</Typography>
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
                      placeholder="e.g. glucose"
                      value={name}
                      onChange={(e) => setName(e.target.value)}
                      error={duplicate}
                      helperText={
                        duplicate
                          ? "This name is in use on this unit."
                          : "Use this name in commands and profiles."
                      }
                    />
                    {portPicker}
                  </Stack>
                  <Choice
                    label="Volume tracking"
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
export default function PumpInventory({ unit }) {
  const { data, error, changePump } = usePumps(unit);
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
    if (action === "remove") {
      const { confirmed } = await confirm({
        title: `Remove ${pump.name}?`,
        description: isAerationKit(pump) ? "The PWM port will be freed." : "The PWM port will be freed. Calibration history will remain available.",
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
      setEditing(null);
    } catch (e) {
      setMessage(e.message);
    } finally {
      setSaving(false);
    }
  }
  return (
    <>
      <Stack direction="row" sx={{ alignItems: "center", justifyContent: "space-between", py: 1 }}>
        <Typography component="h3" variant="subtitle1" sx={{ fontWeight: 500 }}>
          Pumps
        </Typography>
        <Button disabled={saving || !ports.length} onClick={() => edit({})}>
          <Add fontSize="small" sx={textIcon} />
          Add pump
        </Button>
      </Stack>
      {!ports.length && (
        <Typography variant="body2" color="text.secondary">
          No free PWM ports.
        </Typography>
      )}
      {message && !editing && <Alert severity="error">{message}</Alert>}
      {!pumps.length && <EmptyState>No pumps installed.</EmptyState>}
      {pumps.map((p, index) => (
        <Box key={p.id} sx={{ py: 1, borderTop: index ? 1 : 0, borderColor: "divider" }}>
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "center" }}>
            {image(modelFor(p), 64, 54)}
            <Box sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
              <Typography sx={{ fontWeight: 500 }}>{p.name}</Typography>
              <Typography variant="body2" color="text.secondary">
                {!isAerationKit(p) && "Peristaltic v1.0 · "}PWM port {p.port}
              </Typography>
              {!isAerationKit(p) && (
                <Typography variant="body2" color="text.secondary">
                  {labels[p.tracking]}{p.role && ` · ${labels[p.role]} role`}
                </Typography>
              )}
            </Box>
          </Stack>
          <Stack direction="row" sx={{ justifyContent: "flex-end", flexWrap: "wrap" }}>
            {!isAerationKit(p) && (
              <Button
                disabled={saving}
                onClick={() =>
                  setProtocol({
                    target_device: p.id,
                    protocol_name: "duration_based",
                    title: "Calibrate " + p.name,
                  })
                }
              >
                Calibrate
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
      ))}
      <Divider />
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
        <CalibrationSessionDialog open unit={unit} protocol={protocol} onClose={() => setProtocol(null)} />
      )}
    </>
  );
}
