#!/usr/bin/env python3
"""Fetch the crates.io crates a Horizon mod's Cargo manifests need, before the offline sandbox.

The sandbox has no network and a Cargo home from the engine's base build. A mod may depend on
crates the engine itself does not: this trusted step reads every Cargo.toml in the mods' .hmod
archives, keeps the registry dependencies (never path/git/workspace or the SDK), and asks Cargo
to fetch them into the same Cargo home the sandbox sees. It runs no mod code.
"""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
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


CATALOG_URL = "https://horizon-rust.github.io/horizon-mods/index.json"
CATALOG_CACHE = pathlib.Path("/tmp/horizon-mods-catalog.json")


def manifest_of(path: pathlib.Path) -> dict:
    with zipfile.ZipFile(path) as archive:
        return tomllib.loads(archive.read("horizon-mod.toml").decode("utf-8"))


def required_mod_deps(manifest: dict) -> list[str]:
    deps = manifest.get("dependencies") or {}
    if not isinstance(deps, dict):
        return []
    out = []
    for dep_id, spec in deps.items():
        if isinstance(spec, dict) and spec.get("optional"):
            continue
        if isinstance(dep_id, str) and dep_id:
            out.append(dep_id)
    return out


def _default_json(url: str):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "horizon-mod-builds"}),
                                timeout=60) as response:
        return json.loads(response.read())


def _default_bytes(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "horizon-mod-builds"}),
                                timeout=120) as response:
        return response.read()


def _version_matches(version: str, requirement: str) -> bool:
    """A small semver caret/range check for catalog requirements such as '^0.14.1'."""
    req = requirement.strip()
    if not req or req == "*":
        return True
    req = req.lstrip("^=~")
    if req.startswith((">", "<")):
        return True
    want = req.split("-", 1)[0].split("+", 1)[0]
    parts = want.split(".")
    if not 1 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return False
    got = version.split("-", 1)[0].split("+", 1)[0].split(".")
    try:
        numbers = [int(part) for part in got]
    except ValueError:
        return False
    need = [int(part) for part in parts]
    if len(need) == 1:
        return len(numbers) >= 1 and numbers[0] == need[0]
    if len(numbers) < 2:
        return False
    if need[0] == 0:
        if numbers[0] != 0 or numbers[1] != need[1]:
            return False
    elif numbers[0] != need[0] or numbers[1] < need[1]:
        return False
    return len(need) < 3 or (len(numbers) >= 3 and numbers[2] >= need[2])


def resolve_mod_dependencies(mods: pathlib.Path, json_fetch=_default_json,
                             bytes_fetch=_default_bytes) -> int:
    """Fetch non-optional manifest `[dependencies]` packages from Horizon's catalog into mods/deps/."""
    needed = []
    seen_roots = set()
    def scan(path: pathlib.Path):
        try:
            manifest = manifest_of(path)
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            return
        game = (manifest.get("native") or {}).get("game") if isinstance(manifest.get("native"), dict) else None
        for dep_id, spec in (manifest.get("dependencies") or {}).items():
            if isinstance(spec, dict) and spec.get("optional"):
                continue
            needed.append((dep_id, spec, game, path))
    for path in sorted(mods.glob("*.hmod")):
        scan(path)
    if not needed:
        return 0
    try:
        catalog = json_fetch(CATALOG_URL)
    except Exception as error:
        raise RuntimeError(f"Horizon catalog unavailable: {error}") from error
    projects = {p.get("id"): p for p in (catalog.get("projects") or []) if isinstance(p, dict)}
    deps_dir = mods / "deps"
    deps_dir.mkdir(exist_ok=True)
    fetched = 0
    processed = set()
    while needed:
        dep_id, spec, game, origin = needed.pop(0)
        if dep_id in processed:
            continue
        processed.add(dep_id)
        target = deps_dir / f"{dep_id}.hmod"
        if target.is_file():
            # Validate existing file opens; still scan it for transitive dependencies.
            try:
                manifest = manifest_of(target)
                for nested_id, nested_spec in (manifest.get("dependencies") or {}).items():
                    if not (isinstance(nested_spec, dict) and nested_spec.get("optional")):
                        needed.append((nested_id, nested_spec, manifest.get("native", {}).get("game"), target))
            except Exception:
                pass
            continue
        project = projects.get(dep_id)
        if not project:
            print(f"prefetch: {origin.name}: dependency {dep_id} is not in the Horizon catalog",
                  file=sys.stderr)
            continue
        requirement = spec if isinstance(spec, str) else (spec or {}).get("version", "^0")
        file = None
        for version in project.get("versions") or []:
            if game and version.get("game") not in (None, game):
                continue
            if not _version_matches(str(version.get("version", "")), str(requirement)):
                continue
            candidate = version.get("file") or {}
            if str(candidate.get("url", "")).startswith("https://") and candidate.get("sha256"):
                file = candidate
                break
        if not file:
            # Fall back to the newest version for the game.
            for version in project.get("versions") or []:
                if not game or version.get("game") in (None, game):
                    file = version.get("file")
                    break
        if not file:
            raise RuntimeError(f"{origin.name}: no package for dependency {dep_id}")
        try:
            body = bytes_fetch(file["url"])
        except Exception as error:
            raise RuntimeError(f"{origin.name}: could not fetch dependency {dep_id}: {error}") from error
        got = hashlib.sha256(body).hexdigest()
        if got != str(file.get("sha256", "")).lower():
            raise RuntimeError(f"{origin.name}: dependency {dep_id} checksum mismatch")
        target.write_bytes(body)
        fetched += 1
        print(f"prefetch: {origin.name}: dependency {dep_id} fetched", flush=True)
        # Scan the fetched package for transitive dependencies.
        try:
            manifest = manifest_of(target)
            for nested_id, nested_spec in (manifest.get("dependencies") or {}).items():
                if not (isinstance(nested_spec, dict) and nested_spec.get("optional")):
                    needed.append((nested_id, nested_spec, manifest.get("native", {}).get("game"), target))
        except Exception:
            pass
    return fetched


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
    """Fetch each mod's missing registry crates (and native-mod dependencies) first."""
    resolve_mod_dependencies(mods)
    fetched = 0
    paths = sorted(mods.glob("*.hmod"))
    deps_dir = mods / "deps"
    if deps_dir.is_dir():
        paths += sorted(deps_dir.glob("*.hmod"))
    for path in paths:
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
    try:
        prefetch(mods, root)
    except RuntimeError as error:
        sys.exit(f"prefetch: {error}")


if __name__ == "__main__":
    main(sys.argv)
