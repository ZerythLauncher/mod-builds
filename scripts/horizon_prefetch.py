#!/usr/bin/env python3
"""Fetch the crates.io crates a Horizon mod's Cargo manifests need, before the offline sandbox.

The sandbox has no network and a Cargo home from the engine's base build. A mod may depend on
crates the engine itself does not: this trusted step reads every Cargo.toml in the mods' .hmod
archives, keeps the registry dependencies (never path/git/workspace or the SDK), and asks Cargo
to fetch them into the same Cargo home the sandbox sees. It runs no mod code.
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import tomllib
import zipfile

SKIP_PACKAGES = ("horizon-mod-api", "horizon-mod-points", "horizon-mod-vocab", "horizon-internals",
                 "mod_api", "mod_vocab", "mod_points")


def manifest_dependencies(data: bytes, label: str) -> list[dict]:
    """The registry dependencies of one Cargo.toml's [dependencies] and Android/unix target tables."""
    try:
        cargo = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        print(f"prefetch: {label}: skipped invalid Cargo.toml: {error}", file=sys.stderr)
        return []
    tables = []
    if isinstance(cargo.get("dependencies"), dict):
        tables.append(cargo["dependencies"])
    if isinstance(cargo.get("target"), dict):
        for target, value in cargo["target"].items():
            if not isinstance(value, dict) or not isinstance(value.get("dependencies"), dict):
                continue
            if not any(word in str(target) for word in ("android", "unix", "not(target_arch", "not(windows)",
                                                        "not(target_os = \"macos\")")):
                continue
            tables.append(value["dependencies"])
    out = []
    for table in tables:
        for key, value in table.items():
            if isinstance(value, str):
                spec = {"version": value}
            elif isinstance(value, dict):
                if any(k in value for k in ("path", "git", "workspace")):
                    continue
                spec = value
            else:
                continue
            package = str(spec.get("package") or key)
            if package in SKIP_PACKAGES or package.startswith("horizon-"):
                continue
            version = spec.get("version")
            if not isinstance(version, str) or not version:
                continue
            row = {"package": package, "version": version}
            if spec.get("features"):
                row["features"] = list(spec["features"])
            if spec.get("default-features") is False:
                row["default_features"] = False
            out.append(row)
    return out


def mod_dependencies(path: pathlib.Path) -> list[dict]:
    """Every registry dependency across the Cargo.toml files of one .hmod."""
    found = []
    try:
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name == "Cargo.toml" or name.endswith("/Cargo.toml"):
                    if name.startswith("/") or ".." in pathlib.PurePosixPath(name).parts:
                        continue
                    found.extend(manifest_dependencies(archive.read(name), f"{path.name}:{name}"))
    except (OSError, zipfile.BadZipFile) as error:
        print(f"prefetch: {path.name}: skipped: {error}", file=sys.stderr)
    return found


def cargo_manifest(rows: list[dict]) -> str:
    """A throwaway manifest asking Cargo to fetch exactly these registry crates."""
    def quote(value) -> str:
        import json
        return json.dumps(value)

    lines = ["[package]", 'name = "horizon-prefetch"', 'version = "0.0.0"', 'edition = "2024"',
             "", "[dependencies]"]
    for index, row in enumerate(rows):
        fields = [f"package = {quote(row['package'])}", f"version = {quote(row['version'])}"]
        if row.get("features"):
            fields.append(f"features = {quote(row['features'])}")
        if row.get("default_features") is False:
            fields.append("default-features = false")
        lines.append(f"dep{index} = {{ {', '.join(fields)} }}")
    return "\n".join(lines) + "\n"


def cargo_env(root: pathlib.Path) -> dict:
    env = dict(os.environ)
    cargo_home = root / "store" / "cargo"
    rustup_home = root / ".rustup"
    env["CARGO_HOME"] = str(cargo_home)
    env["RUSTUP_HOME"] = str(rustup_home)
    env["PATH"] = f"{cargo_home / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}"
    env.pop("CARGO_NET_OFFLINE", None)
    return env


def prefetch(mods: pathlib.Path, root: pathlib.Path, runner=subprocess.run) -> int:
    """Fetch each mod's missing registry crates; returns how many fetches succeeded."""
    fetched = 0
    for path in sorted(mods.glob("*.hmod")):
        rows = mod_dependencies(path)
        if not rows:
            continue
        # One dependency name per alias keeps Cargo from rejecting duplicate keys.
        with tempfile.TemporaryDirectory(prefix="horizon-prefetch-") as temp:
            folder = pathlib.Path(temp)
            (folder / "Cargo.toml").write_text(cargo_manifest(rows), encoding="utf-8")
            (folder / "src").mkdir()
            (folder / "src" / "lib.rs").write_text("", encoding="utf-8")
            done = runner(["cargo", "fetch", "--manifest-path", str(folder / "Cargo.toml")],
                          cwd=folder, env=cargo_env(root), text=True, capture_output=True)
            if done.returncode == 0:
                fetched += 1
                print(f"prefetch: {path.name}: {len(rows)} crate(s) fetched", flush=True)
            else:
                said = (done.stderr or done.stdout or "").strip().splitlines()
                print(f"prefetch: {path.name}: cargo fetch failed: "
                      f"{(said[-1] if said else done.returncode)}", file=sys.stderr, flush=True)
    return fetched


def main(argv) -> None:
    if len(argv) != 2:
        sys.exit(__doc__)
    mods = pathlib.Path(argv[1])
    if not mods.is_dir():
        sys.exit(f"Not a mods folder: {mods}")
    root = pathlib.Path.home()
    prefetch(mods, root)


if __name__ == "__main__":
    main(sys.argv)
