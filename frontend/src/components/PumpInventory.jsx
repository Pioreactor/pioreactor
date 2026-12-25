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
import { useConfirm } from "material-ui-confirm";
import { textIcon } from "../theme";
import Close from "./DialogCloseButton";
import UnitIcon from "./PioreactorIcon";
import EmptyState from "./EmptyState";
import LoadingState from "./LoadingState";
import CalibrationSessionDialog from "./CalibrationSessionDialog";
import usePumps from "../hooks/usePumps";

const labels = {
  media: "Media",
  alt_media: "Alternate media",
  waste: "Waste",
  inflow: "Inflow",
  outflow: "Outflow",
  untracked: "Untracked",
};
const models = [
  { name: "Peristaltic v1.0", src: "/static/svgs/peristaltic-v1.0.svg" },
  { name: "Peristaltic v1.5", src: "/static/svgs/peristaltic-v1.5.svg" },
  { name: "Peristaltic v2.0", src: "/static/svgs/peristaltic-v2.0.svg", requiresV2: true },
  { name: "Syringe", src: "/static/svgs/syringe-pump.svg", requiresV2: true },
];
const noRole = "Not assigned";
const roles = { Inflow: ["Media", "Alternate media"], Outflow: ["Waste"], Untracked: [] };
function image(model, width, height) {
  return (
    <Box
      component="img"
      src={model.src}
      alt=""
      sx={{ width, height, objectFit: "contain", maxWidth: "100%" }}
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
  const [model, setModel] = useState(current ? models[0] : null);
  const [port, setPort] = useState(current?.port ?? ports[0]);
  const [name, setName] = useState(current?.name ?? "");
  const [tracking, setTracking] = useState(current ? labels[current.tracking] : "Inflow");
  const [role, setRole] = useState(labels[current?.role] ?? noRole);
  const available = roles[tracking].filter((r) => !others.some((p) => labels[p.role] === r));
  const duplicate = others.some((p) => p.name.toLowerCase() === name.trim().toLowerCase());
  const restricted = unit.hat !== "2.0";
  const title = current ? (current.confirmed ? "Edit pump" : "Confirm pump") : "Add pump";
  const valid = name.trim() && !duplicate;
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
            m: { xs: 1, sm: 4 },
            width: { xs: "calc(100% - 16px)", sm: "100%" },
            maxHeight: "calc(100dvh - 24px)",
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
            {unit.id} · {unit.hat ? "HAT v" + unit.hat : "Unknown HAT"}
          </span>
        </Stack>
        {title}
        <Close disabled={saving} onClick={close} />
      </DialogTitle>
      {!model ? (
        <>
          <DialogContent sx={{ pt: 0 }}>
            <Typography sx={{ mb: 2 }}>Choose a pump model</Typography>
            <Box sx={{ display: "grid", gridTemplateColumns: "repeat(2,minmax(0,1fr))", gap: 1.5 }}>
              {models.map((m) => (
                <ButtonBase
                  key={m.name}
                  disabled={restricted && m.requiresV2}
                  onClick={() => setModel(m)}
                  sx={{
                    display: "flex",
                    flexDirection: "column",
                    gap: 1.5,
                    py: 2,
                    px: 1,
                    border: 1,
                    borderColor: "divider",
                    borderRadius: 1,
                    "&.Mui-disabled img": { opacity: 0.42 },
                    "&.Mui-disabled": { color: "text.secondary" },
                    "&:hover, &:focus-visible": { borderColor: "primary.main", bgcolor: "action.hover" },
                  }}
                >
                  {image(m, "90%", { xs: 86, sm: 120 })}
                  <Typography component="span" variant="subtitle2">
                    {m.name}
                  </Typography>
                  {restricted && m.requiresV2 && (
                    <Typography component="span" variant="caption">
                      Requires HAT v2.0
                    </Typography>
                  )}
                </ButtonBase>
              ))}
            </Box>
          </DialogContent>
          <DialogActions>
            <Button color="secondary" disabled={saving} onClick={close}>
              Cancel
            </Button>
          </DialogActions>
        </>
      ) : (
        <>
          <DialogContent>
            <Stack
              spacing={2.5}
              component="form"
              id="pump-form"
              onSubmit={(e) => {
                e.preventDefault();
                if (valid && !saving && model === models[0])
                  save(current ? "edit" : "add", current, {
                    port,
                    name: name.trim(),
                    tracking: tracking.toLowerCase(),
                    role: role === noRole ? null : Object.keys(labels).find((key) => labels[key] === role),
                  });
              }}
            >
              <Stack direction="row" sx={{ alignItems: "center" }} spacing={1.5}>
                {image(model, 84, 62)}
                <Typography sx={{ flex: 1, fontWeight: 500 }}>{model.name}</Typography>
                <Button disabled={saving} onClick={() => setModel(null)}>
                  Change
                </Button>
              </Stack>
              {error && <Alert severity="error">{error}</Alert>}
              {model !== models[0] ? (
                <Typography>This pump is a preview. Only Peristaltic v1.0 can be installed.</Typography>
              ) : (
                <>
                  <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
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
                    <Box sx={{ minWidth: 140 }}>
                      <Choice label="PWM port" value={port} options={ports} onChange={setPort} />
                    </Box>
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
              disabled={!valid || saving || model !== models[0]}
            >
              {saving ? "Saving..." : current?.confirmed ? "Save changes" : title}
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
        description: "The PWM port will be freed. Calibration history will remain available.",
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
      {pumps.some((p) => !p.confirmed) && (
        <Alert severity="warning">
          Review the pumps from your previous configuration. Confirm each installed pump or remove it.
        </Alert>
      )}
      {pumps.map((p, index) => (
        <Box key={p.id} sx={{ py: 1, borderTop: index ? 1 : 0, borderColor: "divider" }}>
          <Stack direction="row" spacing={1.5} sx={{ alignItems: "center" }}>
            {image(models[0], 64, 54)}
            <Box sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
              <Typography sx={{ fontWeight: 500 }}>{p.name}</Typography>
              <Typography variant="body2" color="text.secondary">
                Peristaltic v1.0 · PWM port {p.port}
              </Typography>
              <Typography variant="body2" color="text.secondary">
                {labels[p.tracking]}{p.role && ` · ${labels[p.role]} role`}
              </Typography>
            </Box>
          </Stack>
          <Stack direction="row" sx={{ justifyContent: "flex-end", flexWrap: "wrap" }}>
            {p.confirmed && (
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
              {p.confirmed ? "Edit" : "Confirm pump"}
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
