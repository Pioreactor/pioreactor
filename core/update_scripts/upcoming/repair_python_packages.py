# -*- coding: utf-8 -*-
"""
Make installed Python packages match the release's bundled wheels before the offline `pip install --no-index`.

Two kinds of damage break that install:

1. Duplicate installs. Plugin installs used `pip install --ignore-installed`, which writes a dependency's newer
   files over the installed copy without uninstalling it. That leaves two dist-info folders for one package:
   pip reports the old version while the files on disk are the new one (for example Adafruit-Blinka 10 code
   under 9.1.0 metadata, which breaks ADC reads).

2. Board-specific metadata. A package built from source on a Raspberry Pi (piwheels builds every wheel on a
   Pi) can record requirements the bundled wheel doesn't have. Adafruit-Blinka's setup.py adds rpi_ws281x,
   RPi.GPIO and Adafruit-Blinka-Raspberry-Pi5-Neopixel when built on a Pi. pip trusts the installed copy's
   metadata when its version already matches the pin, then can't find those requirements offline.

Invariant after this script: every installed package that the release bundles at the same version has a
single copy, and its requirements are the bundled wheel's.

Packages the release doesn't bundle keep their newest copy, the one whose files are on disk, and lose the
stale metadata. Safe to re-run: a package that already matches is left alone.

usage: python repair_python_packages.py <dir of bundled wheels>
"""
import re
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from collections import defaultdict
from pathlib import Path


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def requirements(metadata: str) -> list[str]:
    # compare without whitespace or quote style: setuptools versions format markers differently
    return sorted(
        re.sub(r"\s+", "", line.removeprefix("Requires-Dist:")).replace("'", '"')
        for line in metadata.splitlines()
        if line.startswith("Requires-Dist:")
    )


def wheel_requirements(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as zf:
        metadata_path = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        return requirements(zf.read(metadata_path).decode())


def main(wheels_dir: Path) -> None:
    site_packages = Path(sysconfig.get_paths()["purelib"])
    copies: dict[str, list[Path]] = defaultdict(list)
    for dist_info in site_packages.glob("*.dist-info"):
        name = dist_info.name.removesuffix(".dist-info").rsplit("-", 1)[0]
        copies[canonical(name)].append(dist_info)

    # name -> version -> wheel. Several wheels per version differ only by platform; any one has the requirements.
    bundled: dict[str, dict[str, Path]] = defaultdict(dict)
    for wheel in wheels_dir.glob("*.whl"):
        name, version = wheel.name.split("-")[:2]
        bundled[canonical(name)][version] = wheel

    pip = [sys.executable, "-m", "pip"]

    def reinstall_bundled(name: str, requirement: str, uninstalls: int) -> None:
        for _ in range(uninstalls):
            subprocess.run([*pip, "uninstall", "-y", name], check=True)
        subprocess.run(
            [*pip, "install", "--no-index", "--find-links", str(wheels_dir), "--no-deps", requirement],
            check=True,
        )

    for name, dist_infos in sorted(copies.items()):
        if len(dist_infos) >= 2:
            print(f"Repairing duplicate {name}: {', '.join(sorted(d.name for d in dist_infos))}")
            if name in bundled:
                reinstall_bundled(name, name, uninstalls=len(dist_infos))
            else:
                newest = max(dist_infos, key=lambda dist_info: dist_info.stat().st_mtime)
                for stale in dist_infos:
                    if stale != newest:
                        shutil.rmtree(stale)
            continue

        (dist_info,) = dist_infos
        installed_version = dist_info.name.removesuffix(".dist-info").rsplit("-", 1)[1]
        wheel = bundled.get(name, {}).get(installed_version)
        if wheel is None:
            continue
        installed = requirements((dist_info / "METADATA").read_text())
        if installed != wheel_requirements(wheel):
            print(f"Repairing {name} {installed_version}: installed requirements differ from {wheel.name}")
            reinstall_bundled(name, f"{name}=={installed_version}", uninstalls=1)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
