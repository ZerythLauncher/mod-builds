"""horizon_mod_lib.py with a compiler of its own: python -m unittest discover -s scripts -p 'test_horizon_*.py'"""
import hashlib
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import textwrap
import unittest
import zipfile
from unittest import mock

import horizon_mod_lib
import horizon_store

BUILD = "5e1f0c2d3a4b5c6d7e8f90a1b2c3d4e5f6a7b8c9"
RUST = "1.92.0"


def hmod(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buffer.getvalue()


MANIFEST = "id = 'veinminer'\nversion = '0.3.0'\napi = '0.2'\n[native]\ngame = '26.4'\nmixins = 'y'\n"
MANIFEST2 = "id = 'carpet'\nversion = '0.1.0'\napi = '0.2'\n[native]\ngame = '26.4'\n"
MOD = hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": "pub fn hooks() {}"})
MOD2 = hmod({"horizon-mod.toml": MANIFEST2, "src/lib.rs": "pub fn hooks() {}"})
# Zeryth-Launcher's tools/horizon_android_sdk.py `mods`, as the base's checkout has it.
HORIZON_SDK = textwrap.dedent(
    r"""
    import hashlib, json, os, pathlib, sys, time, tomllib, zipfile
    assert sys.argv[1] == "mods"
    out = pathlib.Path(sys.argv[2])
    rest = sys.argv[3:]
    hmods, opts = [], {}
    i = 0
    while i < len(rest):
        if rest[i].startswith("--"):
            opts[rest[i]] = rest[i + 1]
            i += 2
        else:
            hmods.append(pathlib.Path(rest[i]))
            i += 1
    assert os.path.isfile("tools/horizon_android_sdk.py")
    assert opts["--profile"] == "fast"
    build = os.environ["HORIZON_GAME_BUILD_ID"]
    mods = []
    for hmod in hmods:
        with zipfile.ZipFile(hmod) as z:
            names = z.namelist()
            manifest = tomllib.loads(z.read("horizon-mod.toml").decode())
        if "src/refuse.rs" in names:
            print(f"{hmod.name}: this mod E_MIXIN_UNSUPPORTED: mixins are not supported.", file=sys.stderr)
            sys.exit(1)
        if "src/broken.rs" in names:
            print("error[E0425]: cannot find value `x` in this scope", file=sys.stderr)
            print("error: could not compile `smod-x` (lib)", file=sys.stderr)
            sys.exit(101)
        if "src/crash.rs" in names:
            print("the build exploded", file=sys.stderr)
            sys.exit(2)
        if "src/hang.rs" in names:
            time.sleep(10)
        mods.append((manifest["id"], manifest["version"], names, manifest))
    if "--check" in opts:
        sys.exit(0)
    out.mkdir(parents=True)
    member_ids = {m[0] for m in mods}
    dep_ids = set()
    for _, _, _, manifest in mods:
        deps = manifest.get("dependencies") or {}
        if isinstance(deps, dict):
            for dep_id, spec in deps.items():
                if isinstance(spec, dict) and spec.get("optional"):
                    continue
                if dep_id in member_ids:
                    dep_ids.add(dep_id)
    if len(mods) > 1 and dep_ids:
        targets = [m for m in mods if m[0] not in dep_ids]
        assert len(targets) == 1, targets
        mod, version = targets[0][0], targets[0][1]
    elif len(mods) > 1:
        mod, version = "mixins", "set-1"
    else:
        mod, version = mods[0][0], mods[0][1]
    marks = [n for _, _, names, _ in mods for n in names]
    if "src/bad_identity.rs" in marks:
        identity = f"{'0' * 40} {mod} {version} 1.92.0"
    elif "src/bad_version.rs" in marks:
        identity = f"{build} {mod} wrong 1.92.0"
    else:
        identity = f"{build} {mod} {version} 1.92.0"
    name = f"lib{mod}.so"
    library = out / name
    library.write_bytes(b"ELF " + opts["--abi"].encode() + b" " + mod.encode())
    native = out / "horizon-native-mods" / mod
    native.mkdir(parents=True)
    (native / "horizon-mod.toml").write_text(f"id = '{mod}'\nversion = '{version}'\n[native]\n")
    record = {"file": name, "sha256": hashlib.sha256(library.read_bytes()).hexdigest(),
              "kind": "mod", "mod": mod, "identity": identity}
    if len(mods) > 1:
        record["mods"] = sorted(m[0] for m in mods)
    (out / "native-mods.json").write_text(json.dumps({"libraries": [record]}))
    """.replace("RUST_RELEASE", RUST)
)


class Builds(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.mods = self.dir / "mods"
        self.mods.mkdir()
        self.result = self.dir / "result"
        self.result.mkdir()
        self.source = self.dir / "source"
        (self.source / "tools").mkdir(parents=True)
        (self.source / "tools" / "horizon_android_sdk.py").write_text(HORIZON_SDK)

    def row(self, body, abi="arm64-v8a", **extra):
        source = hashlib.sha256(body).hexdigest()
        (self.mods / f"{source}.hmod").write_bytes(body)
        return {"job": horizon_store.job_of(source, abi), "abi": abi, "sha256": source, **extra}

    def build(self, body, **extra):
        row = self.row(body, **extra)
        return horizon_mod_lib.build_one(row, self.mods, self.source, self.result, BUILD, "fast"), row["job"]

    def test_a_mod_builds_into_its_library_and_says_who_it_is(self):
        status, job = self.build(MOD)
        self.assertEqual(status["state"], "done", status)
        self.assertEqual(status["identity"], f"{BUILD} veinminer 0.3.0 {RUST}")
        self.assertEqual(status["library"], "libveinminer.so")
        self.assertEqual((status["id"], status["version"], status["abi"], status["build"]),
                         ("veinminer", "0.3.0", "arm64-v8a", BUILD))
        library = self.result / f"{job}.so"
        self.assertEqual(library.read_bytes(), b"ELF arm64-v8a veinminer")
        self.assertEqual(status["sha256"], hashlib.sha256(library.read_bytes()).hexdigest())
        self.assertEqual(status["size"], library.stat().st_size)
        self.assertTrue((self.result / f"{job}.status.json").is_file())

    def test_native_dependencies_are_built_into_the_target_library(self):
        target_manifest = (
            "id = 'hub_atlas'\nversion = '0.4.1-hub.4'\napi = '0.2'\n[native]\ngame = '26.4'\n"
            "[dependencies]\nserverkeys = { version = '^0.14.1' }\n")
        dep_manifest = "id = 'serverkeys'\nversion = '0.14.7'\napi = '0.2'\n[native]\ngame = '26.4'\n"
        target = hmod({"horizon-mod.toml": target_manifest, "src/lib.rs": "pub fn hooks() {}"})
        dep = hmod({"horizon-mod.toml": dep_manifest, "src/lib.rs": "pub fn hooks() {}"})
        deps = self.mods / "deps"
        deps.mkdir()
        (deps / "serverkeys.hmod").write_bytes(dep)
        status, job = self.build(target)
        self.assertEqual(status["state"], "done", status)
        self.assertEqual(status["id"], "hub_atlas")
        self.assertEqual(status["mods"], ["hub_atlas", "serverkeys"])
        self.assertEqual(status["library"], "libhub_atlas.so")
        self.assertEqual((self.result / f"{job}.so").read_bytes(), b"ELF arm64-v8a hub_atlas")
        # A missing dependency package is refused for good rather than silently skipped.
        shutil.rmtree(deps)
        status, _ = self.build(target)
        self.assertEqual((status["state"], status["settled"]), ("failed", True), status)
        self.assertIn("depends on native mod serverkeys", status["error"])

    def test_a_wrong_identity_is_not_a_library(self):
        for marker in ("src/bad_identity.rs", "src/bad_version.rs"):
            body = hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": "", marker: ""})
            status, job = self.build(body)
            self.assertEqual(status["state"], "failed", marker)
            self.assertFalse(status["settled"], marker)
            self.assertIn("The build went wrong", status["error"], marker)
            self.assertIn("identity", status["error"], marker)
            self.assertFalse((self.result / f"{job}.so").exists(), marker)

    def test_a_refused_package_fails_for_good(self):
        body = hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": "", "src/refuse.rs": ""})
        status, _ = self.build(body)
        self.assertEqual(status["state"], "failed", status)
        self.assertTrue(status["settled"], status)
        self.assertIn("E_MIXIN_UNSUPPORTED", status["error"])
        self.assertIn(".hmod: this mod ", status["error"])
        self.assertEqual(status["id"], "veinminer")

    def test_a_cargo_error_fails_for_good_with_its_first_error(self):
        body = hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": "", "src/broken.rs": ""})
        status, _ = self.build(body)
        self.assertEqual(status["state"], "failed", status)
        self.assertTrue(status["settled"], status)
        self.assertTrue(status["error"].startswith("error[E0425]"), status["error"])

    def test_a_crash_or_a_timeout_is_not_settled(self):
        status, _ = self.build(hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": "", "src/crash.rs": ""}))
        self.assertEqual(status["state"], "failed", status)
        self.assertFalse(status["settled"], status)
        self.assertIn("the build exploded", status["error"])
        body = hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": "", "src/hang.rs": ""})
        row = self.row(body)
        with mock.patch.object(horizon_mod_lib, "SECONDS", 1):
            status = horizon_mod_lib.build_one(row, self.mods, self.source, self.result, BUILD, "fast")
        self.assertEqual(status["state"], "failed", status)
        self.assertFalse(status["settled"], status)
        self.assertEqual(status["error"], "The build took too long.")

    def test_a_job_or_a_file_that_is_not_the_one_asked_for_is_refused(self):
        row = self.row(MOD)
        wrong_job = {**row, "job": horizon_store.job_of("0" * 64, "arm64-v8a")}
        status = horizon_mod_lib.build_one(wrong_job, self.mods, self.source, self.result, BUILD, "fast")
        self.assertEqual((status["state"], status["settled"]), ("failed", True), status)
        self.assertIn("This mod is not the file that was asked for", status["error"])
        # The file under the name is not the one its SHA-256 says.
        (self.mods / f"{row['sha256']}.hmod").write_bytes(MOD2)
        status = horizon_mod_lib.build_one(row, self.mods, self.source, self.result, BUILD, "fast")
        self.assertEqual((status["state"], status["settled"]), ("failed", True), status)
        self.assertIn("is not the file that was asked for", status["error"])
        # Not a zip at all.
        bad = b"not a zip"
        bad_digest = hashlib.sha256(bad).hexdigest()
        (self.mods / f"{bad_digest}.hmod").write_bytes(bad)
        bad_row = {"job": horizon_store.job_of(bad_digest, "arm64-v8a"), "abi": "arm64-v8a", "sha256": bad_digest}
        status = horizon_mod_lib.build_one(bad_row, self.mods, self.source, self.result, BUILD, "fast")
        self.assertEqual((status["state"], status["settled"]), ("failed", True), status)
        self.assertIn("This mod is not a .hmod", status["error"])


class Sets(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.mods = self.dir / "mods"
        self.mods.mkdir()
        self.result = self.dir / "result"
        self.result.mkdir()
        self.source = self.dir / "source"
        (self.source / "tools").mkdir(parents=True)
        (self.source / "tools" / "horizon_android_sdk.py").write_text(HORIZON_SDK)

    def set_row(self, *bodies, abi="arm64-v8a"):
        digests = []
        for body in bodies:
            digest = hashlib.sha256(body).hexdigest()
            (self.mods / f"{digest}.hmod").write_bytes(body)
            digests.append(digest)
        source = horizon_mod_lib.set_source(digests)
        return {"job": horizon_store.job_of(source, abi), "abi": abi, "sha256": source, "set": sorted(digests)}

    def test_a_set_builds_one_library_of_its_members(self):
        row = self.set_row(MOD, MOD2)
        self.assertEqual(row["sha256"], horizon_mod_lib.set_source(row["set"]))
        status = horizon_mod_lib.build_one(row, self.mods, self.source, self.result, BUILD, "fast")
        self.assertEqual(status["state"], "done", status)
        self.assertEqual(status["id"], horizon_mod_lib.MIXINS)
        self.assertEqual(sorted(status["mods"]), ["carpet", "veinminer"])
        self.assertEqual(status["versions"], {"veinminer": "0.3.0", "carpet": "0.1.0"})
        self.assertEqual(status["version"], "set-1")
        self.assertEqual(status["library"], "libmixins.so")
        self.assertEqual(status["identity"], f"{BUILD} mixins set-1 {RUST}")
        self.assertTrue((self.result / f"{row['job']}.so").is_file())

    def test_a_set_that_is_not_the_one_asked_for_or_holds_a_mod_twice_is_refused(self):
        row = self.set_row(MOD, MOD2)
        one = {**row, "set": row["set"][:1]}
        status = horizon_mod_lib.build_one(one, self.mods, self.source, self.result, BUILD, "fast")
        self.assertEqual((status["state"], status["settled"]), ("failed", True), status)
        self.assertIn("set is not the one that was asked for", status["error"])
        wrong = {**row, "sha256": "1" * 64, "job": horizon_store.job_of("1" * 64, "arm64-v8a")}
        status = horizon_mod_lib.build_one(wrong, self.mods, self.source, self.result, BUILD, "fast")
        self.assertEqual((status["state"], status["settled"]), ("failed", True), status)
        self.assertIn("set is not the one that was asked for", status["error"])
        again = hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": "pub fn other() {}"})
        status = horizon_mod_lib.build_one(self.set_row(MOD, again), self.mods, self.source, self.result,
                                           BUILD, "fast")
        self.assertEqual((status["state"], status["settled"]), ("failed", True), status)
        self.assertIn("set holds veinminer twice", status["error"])


class Manifests(unittest.TestCase):
    def folder(self, files):
        path = pathlib.Path(tempfile.mkdtemp())
        for name, text in files.items():
            (path / name).write_text(text)
        return path

    def test_a_manifest_is_a_native_mod_with_a_plain_id_and_version(self):
        manifest = horizon_mod_lib.manifest_of(self.folder({"horizon-mod.toml": MANIFEST}))
        self.assertEqual((manifest["id"], manifest["version"]), ("veinminer", "0.3.0"))
        self.assertEqual(horizon_mod_lib.mod_of(self.folder({"horizon-mod.toml": MANIFEST})), ("veinminer", "0.3.0"))
        cases = {
            "is not a mod": {},
            "has no plain id and version": {"horizon-mod.toml": "id = 'Bad Id'\nversion = '1'\n[native]\n"},
            "is not a native mod": {"horizon-mod.toml": "id = 'veinminer'\nversion = '0.3.0'\n"},
        }
        for why, files in cases.items():
            with self.assertRaises(horizon_mod_lib.Refused, msg=why) as caught:
                horizon_mod_lib.manifest_of(self.folder(files))
            self.assertIn(why, str(caught.exception), why)

    def test_unpack_refuses_files_outside_or_links(self):
        for name in ("../evil", "a/../../b"):
            path = pathlib.Path(tempfile.mkdtemp()) / "x.hmod"
            path.write_bytes(hmod({"horizon-mod.toml": MANIFEST, name: "x"}))
            with self.assertRaises(horizon_mod_lib.Refused, msg=name):
                horizon_mod_lib.unpack(path, pathlib.Path(tempfile.mkdtemp()))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            z.writestr("/etc/x", "x")
        path = pathlib.Path(tempfile.mkdtemp()) / "x.hmod"
        path.write_bytes(buffer.getvalue())
        with self.assertRaises(horizon_mod_lib.Refused):
            horizon_mod_lib.unpack(path, pathlib.Path(tempfile.mkdtemp()))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            info = zipfile.ZipInfo("link")
            info.external_attr = (0o120777 << 16)
            z.writestr(info, "target")
        path = pathlib.Path(tempfile.mkdtemp()) / "x.hmod"
        path.write_bytes(buffer.getvalue())
        with self.assertRaises(horizon_mod_lib.Refused):
            horizon_mod_lib.unpack(path, pathlib.Path(tempfile.mkdtemp()))


class Mains(unittest.TestCase):
    def test_build_answers_every_job_even_when_one_goes_wrong(self):
        directory = pathlib.Path(tempfile.mkdtemp())
        mods, result, source = directory / "mods", directory / "result", directory / "source"
        mods.mkdir()
        (source / "tools").mkdir(parents=True)
        (source / "tools" / "horizon_android_sdk.py").write_text(HORIZON_SDK)
        good = hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": ""})
        bad = hmod({"horizon-mod.toml": MANIFEST, "src/lib.rs": "", "src/broken.rs": ""})
        rows = []
        for body in (good, bad):
            digest = hashlib.sha256(body).hexdigest()
            (mods / f"{digest}.hmod").write_bytes(body)
            rows.append({"job": horizon_store.job_of(digest, "arm64-v8a"), "abi": "arm64-v8a", "sha256": digest})
        jobs = directory / "jobs.json"
        jobs.write_text(json.dumps(rows))
        env = {"BUILD": BUILD, "PROFILE": "fast", "ABI": "arm64-v8a", "MOD_LIB_SOURCE": str(source)}
        with mock.patch.dict(os.environ, env):
            horizon_mod_lib.main(["horizon_mod_lib.py", "build", str(jobs), str(mods), str(result)])
        good_status = json.loads((result / f"{rows[0]['job']}.status.json").read_text())
        bad_status = json.loads((result / f"{rows[1]['job']}.status.json").read_text())
        self.assertEqual(good_status["state"], "done", good_status)
        self.assertEqual(bad_status["state"], "failed", bad_status)
        self.assertTrue(bad_status["settled"])

    def test_one_rows_unexpected_error_is_an_answer_said(self):
        directory = pathlib.Path(tempfile.mkdtemp())
        mods, result, source = directory / "mods", directory / "result", directory / "source"
        mods.mkdir()
        (source / "tools").mkdir(parents=True)
        (source / "tools" / "horizon_android_sdk.py").write_text(HORIZON_SDK)
        digest = hashlib.sha256(MOD).hexdigest()
        (mods / f"{digest}.hmod").write_bytes(MOD)
        row = {"job": horizon_store.job_of(digest, "arm64-v8a"), "abi": "arm64-v8a", "sha256": digest}
        jobs = directory / "jobs.json"
        jobs.write_text(json.dumps([row]))
        env = {"BUILD": BUILD, "PROFILE": "fast", "ABI": "arm64-v8a", "MOD_LIB_SOURCE": str(source)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(horizon_mod_lib, "build_one", side_effect=RuntimeError("boom")):
            horizon_mod_lib.main(["horizon_mod_lib.py", "build", str(jobs), str(mods), str(result)])
        status = json.loads((result / f"{row['job']}.status.json").read_text())
        self.assertEqual(status["state"], "failed")
        self.assertFalse(status["settled"])
        self.assertIn("boom", status["error"])

    def test_a_job_badly_named_is_no_answer(self):
        directory = pathlib.Path(tempfile.mkdtemp())
        jobs = directory / "jobs.json"
        jobs.write_text(json.dumps([{"job": "not-a-job", "abi": "arm64-v8a", "sha256": "0" * 64}]))
        env = {"BUILD": BUILD, "PROFILE": "fast", "MOD_LIB_SOURCE": str(directory)}
        with mock.patch.dict(os.environ, env):
            horizon_mod_lib.main(["horizon_mod_lib.py", "build", str(jobs), str(directory), str(directory / "r")])
        self.assertEqual(list((directory / "r").glob("*.status.json")), [])


if __name__ == "__main__":
    unittest.main()
