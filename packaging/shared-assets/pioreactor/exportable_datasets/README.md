# Exportable Dataset Descriptors

Built-in dataset export definitions copied to `~/.pioreactor/exportable_datasets`.

`$experiment` is the intentional virtual experiment for activity such as self-tests and system logs. It need not exist in the `experiments` table. Queries joining experiment metadata should preserve these rows with a left join; `hours_since_experiment_started` is NULL (an empty CSV field) when no experiment start exists. Do not treat those rows as corrupt or invent a start time for them.

Each YAML file describes one dataset exposed by the Pioreactor export flow. These files are copied during provisioning so deployments can later add, remove, or override dataset descriptors in the Pioreactor data root without changing the Python package.

## Job and settings history

**Settings history** (`job_setting_changes`) includes run metadata alongside each change. Filtering by time selects changes, including those from runs that began earlier. A missing run record leaves its metadata blank. Use `sequence` to order changes within a `job_run_id`. A JSON `null` is a recorded value, while a removal has an empty value field.

For automation settings, filter by `job_name` and `automation_name`. Each value applies from `timestamp` up to `effective_until`, the next change to that setting in the same run or the recorded stop. This end can fall outside the selected export window. A removal or an unknown end leaves `effective_until` blank. Use `settable = 1` to select editable settings.

**Job runs** (`job_runs`) includes activities that recorded no settings. Filtering by time selects runs by their start time. An empty end time means no stop was observed.
