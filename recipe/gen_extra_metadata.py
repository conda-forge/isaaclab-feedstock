#!/usr/bin/env python3
"""Generate the .dist-info metadata that lets ``pip check`` catch dependency drift.

The recipe installs the package staged by upstream's ``tools/wheel_builder/stage.py``.
Its metadata pins third-party requirements to upstream's exact versions, and conda-forge usually serves other builds,
so ``pip check`` would fail on pins the recipe deliberately relaxes.
This script rewrites the metadata from the dependency set that upstream's ``tools/wheel_builder/gen_pyproject.py``
writes into the staged ``pyproject.toml``.

Requirements are recorded by name and environment marker, without versions.
conda-forge usually serves builds newer than the ones upstream pins.

The ``base`` subcommand replaces the installed ``isaaclab`` requirements with the core ones, without the closed-source ones.
It also advertises the packaged extras: it writes ``Provides-Extra`` and, for each extra, its requirements with an ``extra == "<name>"`` marker.
So ``pip install isaaclab[<name>]`` resolves the real packages, as on PyPI.

The ``extras`` subcommand handles the optional-dependency metapackages.
``pip check`` ignores ``; extra == "..."`` markers, so it writes for each extra a synthetic ``isaaclab-extra-<name>`` dist-info whose ``Requires-Dist`` lists that extra's dependencies.
The prefix keeps the name distinct from a real member such as ``isaaclab_mimic``.
The command also fails if the upstream root pyproject extras differ from PACKAGED_EXTRAS plus SKIPPED_EXTRAS, or if a packaged extra is missing from gen_deps.toml.
"""

from __future__ import annotations

import glob
import os
import re
import sys

import tomllib

# Names with no conda-forge package: closed-source Omniverse wheels,
# PyPI-only binaries such as isaacteleop, and packages without a feedstock.
MISSING = {
    "isaacsim",
    "isaacsim-asset-isolated",
    "isaacteleop",
    "omniverseclient",
    "ovphysx",
    "ovrtx",
    "ovstage",
    "rl-games",
    "skrl",
    "standard-distutils",
}

# Git-only deps gen_pyproject.py drops but that have a feedstock.
# The recipe depends on them, so re-add them by name (Git URL stripped) for pip check.
KEEP_GIT = {
    "robomimic",
}

USAGE = (
    "usage:\n"
    "    gen_extra_metadata.py base <gen_deps.toml> <root_pyproject.toml> <site-packages>\n"
    "    gen_extra_metadata.py extras <gen_deps.toml> <root_pyproject.toml>"
    " <site-packages> <version>"
)

# Extras shipped as a metapackage, each one an output of the recipe.
PACKAGED_EXTRAS = (
    "all",
    "video",
    "wandb",
    "sb3",
    "viser",
    "rerun",
    "mimic",
    "tetrahedralization",
    "leapp",
    "torchrl",
)

# Upstream extras deliberately not shipped.
# A new upstream extra must be added to one of the two lists, so the build stops instead of dropping it silently.
SKIPPED_EXTRAS = {
    "dev": "development tools",
    "test": "test dependencies, the recipe tests use their own",
    "importers": "not packaged",
    "isaacsim": "closed-source Kit wheel",
    "ov": "closed-source Omniverse wheels",
    "ovphysx": "closed-source Omniverse wheel",
    "ovrtx": "closed-source Omniverse wheel",
    "rl-games": "no conda-forge feedstock",
    "rlinf": "does not co-install with isaaclab, see the rlinf note in recipe.yaml",
    "rsl-rl": "already in the base",
    "skrl": "no conda-forge feedstock",
    "skrl-jax": "no conda-forge feedstock",
    "teleop": "needs isaacteleop, which is not on conda-forge",
}


def dist_name(requirement: str) -> str:
    """Normalized distribution name of a PEP 508 requirement string."""
    name = re.split(r"[\s<>=!~;\[@]", requirement.strip(), maxsplit=1)[0]
    return name.strip().lower().replace("_", "-")


def strip_version(requirement: str) -> str:
    """The requirement reduced to its name plus its environment marker, if any."""
    _, _, marker = requirement.partition(";")
    name = dist_name(requirement)
    return f"{name} ; {marker.strip()}" if marker.strip() else name


def load_deps(path: str, group: str | None = None) -> list[str]:
    """Core dependencies, or one optional-dependencies group, from a pyproject."""
    with open(path, "rb") as handle:
        project = tomllib.load(handle)["project"]
    if group is None:
        return project.get("dependencies", [])
    return project.get("optional-dependencies", {}).get(group, [])


def extra_requirements(gen_deps_path: str, root_pyproject_path: str, extra: str) -> list[str]:
    """The unversioned requirements of one packaged extra that conda-forge can provide."""
    requirements = {strip_version(d) for d in load_deps(gen_deps_path, extra)}
    # Re-add the conda-available Git deps gen_pyproject.py stripped.
    requirements |= {strip_version(d) for d in load_deps(root_pyproject_path, extra) if dist_name(d) in KEEP_GIT}
    return sorted(r for r in requirements if dist_name(r) not in MISSING)


def with_extra(requirement: str, extra: str) -> str:
    """The requirement restricted to one extra, keeping its own marker."""
    name, _, marker = requirement.partition(" ; ")
    condition = f"({marker}) and extra == '{extra}'" if marker else f"extra == '{extra}'"
    return f"{name} ; {condition}"


def cmd_base(gen_deps_path: str, root_pyproject_path: str, site_packages: str) -> None:
    requirements = sorted({strip_version(d) for d in load_deps(gen_deps_path) if dist_name(d) not in MISSING})
    optional = [
        with_extra(requirement, extra)
        for extra in PACKAGED_EXTRAS
        for requirement in extra_requirements(gen_deps_path, root_pyproject_path, extra)
    ]

    core = glob.glob(os.path.join(site_packages, "isaaclab-*.dist-info", "METADATA"))[0]
    lines = [
        line
        for line in open(core, encoding="utf-8").read().splitlines()
        if not line.startswith(("Requires-Dist:", "Provides-Extra:"))
    ]
    i = lines.index("") if "" in lines else len(lines)
    lines[i:i] = (
        [f"Provides-Extra: {extra}" for extra in PACKAGED_EXTRAS]
        + [f"Requires-Dist: {requirement}" for requirement in requirements]
        + [f"Requires-Dist: {requirement}" for requirement in optional]
    )
    open(core, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(
        f"isaaclab: injected {len(requirements)} Requires-Dist, {len(optional)} optional Requires-Dist"
        f" and {len(PACKAGED_EXTRAS)} Provides-Extra"
    )


def check_extras(root_pyproject_path: str) -> None:
    with open(root_pyproject_path, "rb") as handle:
        upstream = set(tomllib.load(handle)["project"].get("optional-dependencies", {}))
    known = set(PACKAGED_EXTRAS) | set(SKIPPED_EXTRAS)
    if upstream != known:
        raise SystemExit(
            "Upstream extras changed.\n"
            f"  new upstream, not handled: {sorted(upstream - known) or 'none'}\n"
            f"  handled, gone upstream: {sorted(known - upstream) or 'none'}\n"
            "Update PACKAGED_EXTRAS or SKIPPED_EXTRAS here, and the matching outputs in recipe.yaml."
        )


def cmd_extras(gen_deps_path: str, root_pyproject_path: str, site_packages: str, version: str) -> None:
    check_extras(root_pyproject_path)
    with open(gen_deps_path, "rb") as handle:
        generated = set(tomllib.load(handle)["project"].get("optional-dependencies", {}))
    if missing := set(PACKAGED_EXTRAS) - generated:
        raise SystemExit(f"gen_pyproject.py dropped the packaged extras {sorted(missing)} from {gen_deps_path}.")

    for extra in PACKAGED_EXTRAS:
        requirements = extra_requirements(gen_deps_path, root_pyproject_path, extra)

        dist = f"isaaclab-extra-{extra}"
        dist_info = os.path.join(site_packages, f"{dist.replace('-', '_')}-{version}.dist-info")
        os.makedirs(dist_info, exist_ok=True)
        metadata = ["Metadata-Version: 2.1", f"Name: {dist}", f"Version: {version}"]
        metadata += [f"Requires-Dist: {requirement}" for requirement in requirements]
        open(os.path.join(dist_info, "METADATA"), "w", encoding="utf-8").write("\n".join(metadata) + "\n")
        # An empty RECORD is enough for pip to treat the directory as installed.
        open(os.path.join(dist_info, "RECORD"), "w", encoding="utf-8").write("")
        print(f"{dist}: wrote {len(requirements)} Requires-Dist ({', '.join(requirements) or 'none'})")


def main() -> int:
    args = sys.argv[1:]
    if len(args) == 4 and args[0] == "base":
        cmd_base(args[1], args[2], args[3])
    elif len(args) == 5 and args[0] == "extras":
        cmd_extras(args[1], args[2], args[3], args[4])
    else:
        print(USAGE, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
