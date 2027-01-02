# UI Descriptor Seed Assets

Built-in UI metadata copied to `~/.pioreactor/ui`.

Subdirectories:

- `jobs/`: built-in job/action descriptors shown in the UI.
- `settings/`: built-in passive setting collections shown in the UI.
- `automations/`: built-in automation descriptors grouped by automation family.
- `charts/`: built-in chart descriptors for overview pages.

These descriptors are seed files. Plugins and user customizations can add additional descriptors under `~/.pioreactor/plugins/ui`.

### Chart overlays

Use `overlays` to add per-unit settings or shared reference lines to a chart.
Each entry requires a `label` and exactly one of `setting` or `value`. The
optional `stroke` is `dashed` by default and also accepts `solid` or `dotted`.

The stirring chart draws each unit's target in its measurement colour.

```yaml
overlays:
  - setting: stirring/target_rpm
    label: Target
```

A `job_name/setting` uses the same raw units and `y_transformation` as the
measurement. Only recorded numeric values are drawn. A step ends at the next
change, removal or job stop. A subsequent run also ends the preceding step when
no stop was recorded. See the [MQTT conventions](../../../../core/pioreactor/MQTT_CONVENTIONS.md)
for the `record_history` option.

The normalized OD chart draws one shared reference at the initial ratio.

```yaml
overlays:
  - value: 1.0
    label: Initial OD
    stroke: dotted
```

A constant uses displayed y-axis units, so `y_transformation` does not apply.
It spans the plot independently of unit visibility and needs no MQTT messages
or database rows. Both overlay types can appear in the same list.

The grouped legend uses the optional top-level `series_label` for the primary
series (default `Measured`) and each overlay's `label` as written. Select a unit
to toggle its measurement and settings together, or a line label to toggle
that line across units.

### Bioreactor settings

`ui/settings/00_bioreactor.yaml` controls presentation of canonical bioreactor variables. It can hide, show, label, and order fields, but it does not define new bioreactor variables. New bioreactor variables must be added in core first, then exposed through the descriptor.
