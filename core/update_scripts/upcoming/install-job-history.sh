#!/bin/bash

set -xeu

export LC_ALL=C

root=$1
script_dir=$(cd "$(dirname "$0")" && pwd)
for directory in "$root/exportable_datasets" "$root/ui" "$root/ui/charts"; do
    if [ ! -d "$directory" ]; then
        install -o pioreactor -g www-data -d -m 2775 "$directory"
    fi
done

for asset in exportable_datasets/{31_job_runs,32_job_setting_changes}.yaml ui/charts/11_stirring_rates.yaml; do
    if [ ! -e "$root/$asset" ]; then
        src="$script_dir/${asset##*/}"
        test -f "$src" && test -s "$src" || exit 1
        tmp=$(mktemp "$root/$asset.XXXXXX")
        install -o pioreactor -g www-data -m 0664 "$src" "$tmp"
        mv "$tmp" "$root/$asset"
    fi
done

# Retire the built-in snapshot exports. Keep custom queries and historical data intact.
for dataset in 10_dosing_automation_settings 11_led_automation_settings 12_temperature_automation_settings; do
    file="$root/exportable_datasets/$dataset.yaml"
    if [ -f "$file" ] && grep -Fxq "query: SELECT *, BASE64(settings) as json_settings FROM ${dataset#*_}" "$file"; then
        mv -n "$file" "$file.disabled"
    fi
done

chart="$root/ui/charts/06_temperature.yaml"
if [ -f "$chart" ] && ! grep -q '^overlays:' "$chart" && grep -qx 'chart_key: temperature' "$chart"; then
    printf '\noverlays:\n  - setting: temperature_automation/target_temperature\n    label: Target\n' >> "$chart"
fi

chart="$root/ui/charts/04_normalized_od.yaml"
if [ -f "$chart" ] && ! grep -q '^overlays:' "$chart" && grep -qx 'chart_key: normalized_optical_density' "$chart"; then
    printf '\noverlays:\n  - value: 1.0\n    label: Initial OD\n    stroke: dotted\n' >> "$chart"
fi
