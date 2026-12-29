#!/usr/bin/env python3
"""Horizon compile's build of one mod at a time: each .hmod's library beside a Horizon engine build's own Cargo
build (the base, scripts/horizon_store_base.sh), as the game's loader reads it from its native-libs folder:
`lib<id>.so`, whose `horizon_native_build` says its identity, "<build> <id> <version> <rustc release>", and a
loader refuses a library of another build.

    python3 scripts/horizon_mod_lib.py build JOBS MODS RESULT   # BUILD, ABI, PROFILE, MOD_LIB_SOURCE
    python3 scripts/horizon_mod_lib.py check JOBS MODS RESULT   # the same, cargo check (no library)

JOBS is a JSON list of {job, abi, sha256} (a set job adds `set`: the mods with mixins built together); each job's
.hmod is MODS/<sha256>.hmod. Its answer is RESULT/<job>.status.json and, when it built, RESULT/<job>.so;
scripts/horizon_store.py publishes them from a job that runs nothing of the mods. This runs in the sandbox
(scripts/horizon_sandbox.sh): no network, no token, nothing kept.

The build is Zeryth-Launcher's own (horizon_android_sdk.py `mods`), from the base's checkout (MOD_LIB_SOURCE):
`horizon_android_sdk.py mods OUT X.hmod --profile PROFILE --abi ABI`, so the engine's crates are the ones the
APK ships and only the mod compiles.
"""
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tomllib
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import horizon_store as store  # noqa: E402

# A mod's build, at most (large multi-mixin modules can take longer than half an hour).
SECONDS = int(os.environ.get("MOD_LIB_SECONDS", "3600"))
CHECK_SECONDS = int(os.environ.get("MOD_LIB_CHECK_SECONDS", "7200"))
# What an unpacked .hmod may be at most, and how many files (a zip bomb stops here).
# Content-heavy native mods (assets + data packs) can hold several thousand files.
UNPACKED = 256 << 20
FILES = 20000
LARGEST = 16 << 20
# The library of the mods with mixins built together: what its record names in `mod`, beside the mods it holds.
MIXINS = "mixins"
# What in a build's output says the mod's own code doesn't compile (for good), not the service.
MOD_ERROR = re.compile(r"error\[E\d{4}\]|could not compile `(?:smod|hzpatch)-")
# What in a build's output says the game refused a package (for good): `<sha>.hmod: this mod <reason>.`
REFUSAL = re.compile(r"^[0-9a-f]{64}\.hmod: this mod ", re.M)


class Refused(Exception):
    """A mod this route can't build, for good."""


def unpack(hmod, into):
    """The .hmod's files into `into`: plain files and folders inside it, within UNPACKED bytes."""
    with zipfile.ZipFile(hmod) as archive:
        entries = archive.infolist()
        if len(entries) > FILES:
            raise Refused(f"has more than {FILES} files")
        total = 0
        for entry in entries:
            name = entry.filename
            parts = pathlib.PurePosixPath(name).parts
            if not parts or name.startswith("/") or "\\" in name or any(p in ("..", "") for p in parts):
                raise Refused(f"has a file outside itself: {name!r}")
            if stat.S_ISLNK(entry.external_attr >> 16):
                raise Refused(f"has a link: {name}")
            if entry.is_dir():
                (into / name).mkdir(parents=True, exist_ok=True)
                continue
            if entry.file_size > LARGEST:
                raise Refused(f"{name}: is more than {LARGEST >> 20} MB")
            total += entry.file_size
            if total > UNPACKED:
                raise Refused(f"is more than {UNPACKED >> 20} MB unpacked")
            (into / name).parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, open(into / name, "wb") as target:
                shutil.copyfileobj(source, target, 1 << 20)
            if (into / name).stat().st_size != entry.file_size:
                raise Refused(f"{name}: not the size it says")


def manifest_of(folder):
    """The mod's horizon-mod.toml: a native mod with a plain id and version."""
    try:
        manifest = tomllib.loads((folder / "horizon-mod.toml").read_text())
    except (OSError, ValueError) as e:
        raise Refused(f"is not a mod: {e}")
    if not isinstance(manifest, dict):
        raise Refused("is not a mod")
    mod, version = manifest.get("id"), manifest.get("version")
    if not (isinstance(mod, str) and store.ID.fullmatch(mod)) or not (
        isinstance(version, str) and store.VERSION.fullmatch(version)
    ):
        raise Refused("has no plain id and version")
    if not isinstance(manifest.get("native"), dict):
        raise Refused("is not a native mod")
    return manifest


def mod_of(folder):
    """The mod's id and version, from its manifest."""
    manifest = manifest_of(folder)
    return manifest["id"], manifest["version"]


def dependency_packages(packages: list[pathlib.Path], mods: pathlib.Path) -> list[pathlib.Path]:
    """Native-mod dependencies of `packages`, recursively, from mods/deps/<id>.hmod."""
    result, seen = [], set()

    def visit(path: pathlib.Path):
        try:
            with zipfile.ZipFile(path) as archive:
                manifest = tomllib.loads(archive.read("horizon-mod.toml").decode("utf-8"))
        except (OSError, KeyError, ValueError, zipfile.BadZipFile):
            return
        deps = manifest.get("dependencies") or {}
        if not isinstance(deps, dict):
            return
        for dep_id, spec in deps.items():
            if isinstance(spec, dict) and spec.get("optional"):
                continue
            if dep_id in seen:
                continue
            seen.add(dep_id)
            dep = mods / "deps" / f"{dep_id}.hmod"
            if not dep.is_file():
                raise Refused(f"depends on native mod {dep_id}, whose package is unavailable")
            result.append(dep)
            visit(dep)

    for package in packages:
        visit(package)
    return result


def set_source(digests):
    """A set job's source: the SHA-256 of its packages' SHA-256s, sorted and joined by newlines. Its job is
    `store.job_of` it, as a package's is."""
    return hashlib.sha256("\n".join(sorted(digests)).encode("ascii")).hexdigest()


def build_one(row, mods, source, result, build, profile):
    """One job's answer into `result`, built with the base's checkout `source`: one package, or (`set`) the
    packages of the mods with mixins a game has on, built together into one library."""
    job, abi, digest = row["job"], row["abi"], row["sha256"]
    digests = row.get("set") or [digest]
    together = "set" in row
    # The catalog's id and version until the package's manifest says them.
    status = {"build": build, "source": digest, "abi": abi, "id": MIXINS if together else row.get("id"),
              "version": row.get("version")}
    work = result / "work" / job
    shutil.rmtree(work, ignore_errors=True)
    out = work / "out"
    work.mkdir(parents=True)
    try:
        if together and (len(digests) < 2 or len(set(digests)) != len(digests)
                         or not all(store.SHA256.fullmatch(str(d)) for d in digests)
                         or set_source(digests) != digest):
            raise Refused("set is not the one that was asked for")
        if store.job_of(digest, abi) != job:
            raise Refused("is not the file that was asked for")
        packages, members, versions = [], [], {}
        for index, one in enumerate(digests):
            hmod = mods / f"{one}.hmod"
            if store.sha256_of(hmod) != one:
                raise Refused("is not the file that was asked for")
            folder = work / f"mod-{index}"
            folder.mkdir()
            try:
                unpack(hmod, folder)
            except zipfile.BadZipFile:
                raise Refused("is not a .hmod")
            mod, version = mod_of(folder)
            if mod in versions:
                raise Refused(f"set holds {mod} twice")
            members.append(mod)
            versions[mod] = version
            if not together:
                status.update(id=mod, version=version)
            packages.append(hmod)
        if together:
            status["mods"] = members
            status["versions"] = versions
        mod = MIXINS if together else members[0]
        build_packages = list(packages)
        for dep in dependency_packages(packages, mods):
            if dep not in build_packages:
                build_packages.append(dep)
        command = [sys.executable, str(source / "tools" / "horizon_android_sdk.py"), "mods",
                   str(out), *(str(package) for package in build_packages), "--profile", profile, "--abi", abi]
        env = {**os.environ, "HORIZON_GAME_BUILD_ID": build}
        try:
            done = subprocess.run(command, cwd=source, env=env, capture_output=True, text=True, timeout=SECONDS)
        except subprocess.TimeoutExpired:
            return said(result, job, {**status, "state": "failed", "error": "The build took too long.", "settled": False})
        if done.returncode != 0:
            said_by = done.stdout + "\n" + done.stderr
            print(said_by[-4000:], flush=True)
            errors = [line for line in said_by.splitlines() if line.startswith("error")]
            if errors:
                error = "\n".join(errors[:6])[:600]
            else:
                refusals = [line for line in said_by.splitlines()
                            if line.strip().endswith(".") and ".hmod: this mod " in line]
                error = "\n".join(refusals)[:600] if refusals else \
                    (done.stderr or done.stdout or "The build failed.").strip()[-600:]
            return said(result, job, {**status, "state": "failed", "error": error,
                                      "settled": bool(REFUSAL.search(said_by) or MOD_ERROR.search(said_by))})
        record = json.loads((out / "native-mods.json").read_text())
        made = next((r for r in record.get("libraries", []) if isinstance(r, dict) and r.get("mod") == mod), None)
        if made is None:
            raise ValueError(f"the build made no library of {mod}")
        name, identity = made.get("file"), made.get("identity")
        if not (isinstance(name, str) and store.LIBRARY.fullmatch(name) and (out / name).is_file()):
            raise ValueError(f"the build named no plain library: {name!r}")
        words = str(identity).split(" ")
        if together and len(words) > 2:
            # The set's version is what the build made of its members.
            status["version"] = words[2]
        version = status.get("version")
        if len(words) != 4 or not words[3] or words[:3] != [build, mod, version]:
            raise ValueError(f"the library's identity {identity!r} is not {build[:12]} {mod} {version}")
        library = result / f"{job}.so"
        shutil.copyfile(out / name, library)
        if store.sha256_of(library) != made.get("sha256"):
            raise ValueError("the library is not the one its record says")
        done = {**status, "state": "done", "library": name, "identity": identity,
                "sha256": store.sha256_of(library), "size": library.stat().st_size}
        if isinstance(made.get("mods"), list):
            done["mods"] = sorted(str(m) for m in made["mods"])
        return said(result, job, done)
    except Refused as e:
        return said(result, job, {**status, "state": "failed", "error": f"This mod {e}.", "settled": True})
    except (OSError, ValueError, KeyError) as e:
        return said(result, job, {**status, "state": "failed", "error": f"The build went wrong: {e}", "settled": False})
    finally:
        shutil.rmtree(work, ignore_errors=True)


def said(result, job, status):
    (result / f"{job}.status.json").write_text(json.dumps(status))
    print(f"{job}: {status.get('id', '?')} {status['state']}"
          + (f": {status['error']}" if status["state"] == "failed" else ""), flush=True)
    return status


def check(jobs, mods, source, result, build, profile, abi):
    """`check`: each job in one `horizon_android_sdk.py mods --check` beside the base. RESULT/<job>.status.json:
    done if the check passed, failed (not settled) otherwise."""
    work = result / "work"
    shutil.rmtree(work, ignore_errors=True)
    for row in jobs:
        job, digest, row_abi = row["job"], row["sha256"], row.get("abi", abi)
        status = {"build": build, "source": digest, "abi": row_abi, "id": row.get("id"),
                  "version": row.get("version")}
        work_one = work / job
        out = work_one / "out"
        hmod = mods / f"{digest}.hmod"
        try:
            if store.job_of(digest, row_abi) != job:
                raise Refused("is not the file that was asked for")
            if store.sha256_of(hmod) != digest:
                raise Refused("is not the file that was asked for")
            folder = work_one / "mod"
            folder.mkdir(parents=True)
            try:
                unpack(hmod, folder)
            except zipfile.BadZipFile:
                raise Refused("is not a .hmod")
            mod, version = mod_of(folder)
            status.update(id=mod, version=version)
            command = [sys.executable, str(source / "tools" / "horizon_android_sdk.py"), "mods",
                       str(out), str(hmod), "--profile", profile, "--abi", row_abi, "--check"]
            env = {**os.environ, "HORIZON_GAME_BUILD_ID": build}
            try:
                done = subprocess.run(command, cwd=source, env=env, capture_output=True, text=True,
                                      timeout=CHECK_SECONDS)
            except subprocess.TimeoutExpired:
                said(result, job, {**status, "state": "failed", "error": "The check took too long.",
                                   "settled": False})
                continue
            if done.returncode == 0:
                said(result, job, {**status, "state": "done"})
            else:
                said_by = done.stdout + "\n" + done.stderr
                print(said_by[-4000:], flush=True)
                error = (done.stderr or done.stdout or "The check failed.").strip()[-600:]
                said(result, job, {**status, "state": "failed", "error": error, "settled": False})
        except Refused as e:
            said(result, job, {**status, "state": "failed", "error": f"This mod {e}.", "settled": True})
        except (OSError, ValueError, KeyError) as e:
            said(result, job, {**status, "state": "failed", "error": f"The check went wrong: {e}",
                               "settled": False})
        finally:
            shutil.rmtree(work_one, ignore_errors=True)
    shutil.rmtree(work, ignore_errors=True)


def main(argv):
    if len(argv) != 5 or argv[1] not in ("build", "check"):
        sys.exit(__doc__)
    build = os.environ.get("BUILD", "")
    if not store.BUILD.fullmatch(build):
        sys.exit(f"Not a build: {build!r}")
    source = pathlib.Path(os.environ["MOD_LIB_SOURCE"])
    profile = os.environ.get("PROFILE", "fast")
    jobs = json.loads(pathlib.Path(argv[2]).read_text())
    mods, result = pathlib.Path(argv[3]), pathlib.Path(argv[4])
    result.mkdir(parents=True, exist_ok=True)
    jobs = [row for row in jobs
            if store.JOB.fullmatch(str(row.get("job"))) and store.SHA256.fullmatch(str(row.get("sha256")))]
    if argv[1] == "check":
        return check(jobs, mods, source, result, build, profile, os.environ.get("ABI", "arm64-v8a"))
    answers = []
    for row in jobs:
        try:
            answers.append(build_one(row, mods, source, result, build, profile))
        except Exception as e:
            status = {"build": build, "source": row.get("sha256"), "abi": row.get("abi"), "id": row.get("id"),
                      "version": row.get("version")}
            answers.append(said(result, row.get("job"), {**status, "state": "failed",
                                                         "error": f"The build went wrong: {e}", "settled": False}))
    shutil.rmtree(result / "work", ignore_errors=True)
    print(f"build: {sum(1 for a in answers if a.get('state') == 'done')} done, "
          f"{sum(1 for a in answers if a.get('state') != 'done')} failed", flush=True)


if __name__ == "__main__":
    main(sys.argv)
