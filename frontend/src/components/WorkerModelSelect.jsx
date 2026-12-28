import { useState } from "react";
import ModelPicker from "./ModelPicker";
import Snackbar from "./Snackbar";
export default function WorkerModelSelect({unit, model, models, onChange, inactive = false}) {
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  async function saveModel(next) {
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
      <ModelPicker inline unit={unit} models={models} value={model} onChange={saveModel} disabled={saving} inactive={inactive} />
      <Snackbar open={Boolean(message)} message={message} onClose={() => setMessage("")} />
    </>
  );
}
