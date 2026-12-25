import { useState } from "react";
import { Box, FormControl, ListSubheader, MenuItem, Select } from "@mui/material";
import ErrorOutlineOutlinedIcon from "@mui/icons-material/ErrorOutlineOutlined";
import Snackbar from "./Snackbar";
import { inactiveGrey, lostRed } from "../utils/color";

export default function WorkerModelSelect({unit, model, models, onChange, inactive = false}) {
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const selected = models.find(item =>
    item.model_name === model.model_name && String(item.model_version) === String(model.model_version)
  );
  const groups = [
    ["Latest", models.filter(item => !item.is_contrib && !item.is_legacy)],
    ["Custom", models.filter(item => item.is_contrib)],
    ["Legacy", models.filter(item => item.is_legacy)],
  ];

  async function saveModel(event) {
    const next = event.target.value;
    setSaving(true);
    try {
      const response = await fetch(`/api/workers/${encodeURIComponent(unit)}/model`, {
        method: "PUT",
        body: JSON.stringify({model_name: next.model_name, model_version: String(next.model_version)}),
        headers: {Accept: "application/json", "Content-Type": "application/json"},
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => null);
        throw new Error(payload?.error || `HTTP ${response.status}`);
      }
      onChange(next);
      setMessage(`Updated ${unit} to ${next.display_name}`);
    } catch (error) {
      setMessage(`Failed to update ${unit}: ${error.message}`);
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <FormControl variant="standard" error={!selected} sx={{maxWidth: "100%"}}>
        <Select
          inputProps={{"aria-label": "Model"}}
          value={selected ?? ""}
          onChange={saveModel}
          disabled={saving}
          displayEmpty
          disableUnderline
          sx={{"& .MuiSelect-standard": {color: inactive ? inactiveGrey : "inherit"}}}
          renderValue={() => saving ? "Saving..." : selected?.display_name || (
            <Box component="span" sx={{display: "inline-flex", alignItems: "center", gap: 0.5, color: lostRed}}>
              <ErrorOutlineOutlinedIcon fontSize="small" />
              No model selected
            </Box>
          )}
        >
          {groups.flatMap(([label, items]) => items.length ? [
            <ListSubheader key={label} disableSticky>{label}</ListSubheader>,
            ...items.map(item => (
              <MenuItem key={`${item.model_name}-${item.model_version}`} value={item}>
                {item.display_name}
              </MenuItem>
            )),
          ] : [])}
        </Select>
      </FormControl>
      <Snackbar open={Boolean(message)} message={message} onClose={() => setMessage("")} />
    </>
  );
}
