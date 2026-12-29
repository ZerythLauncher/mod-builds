"""horizon_prefetch.py: python -m unittest discover -s scripts -p 'test_horizon_prefetch.py'"""
import io
import pathlib
import tempfile
import unittest
import zipfile

import horizon_prefetch


def hmod(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buffer.getvalue()


class Prefetch(unittest.TestCase):
    def test_reads_registry_dependencies_across_manifests_and_skips_sdk_and_paths(self):
        data = hmod({
            "Cargo.toml": """\
[package]
name = "mod-x"
version = "0.1.0"
edition = "2024"
[dependencies]
horizon-mod-api = { path = ".horizon/sdk/api/crates/horizon-mod-api" }
clock = { path = "src/clock" }
fancy-regex = "0.14"
wat = { version = "=1.261.0", default-features = false, features = ["std"] }
gitdep = { git = "https://example.test/x" }
[target.'cfg(target_os = "windows")'.dependencies]
windows-only = "1"
[target.'cfg(not(target_arch = "wasm32"))'.dependencies]
wgpu = { version = "31.0.1", default-features = false, features = ["std"] }
""",
            "src/clock/Cargo.toml": """\
[package]
name = "mod-x-clock"
version = "0.1.0"
edition = "2024"
[dependencies]
horizon-mod-api = { path = "../../../.horizon/sdk/api/crates/horizon-mod-api" }
clock-helper = { package = "real-clock-helper", version = "1.2" }
""",
        })
        with tempfile.TemporaryDirectory() as temp:
            mods = pathlib.Path(temp)
            (mods / "x.hmod").write_bytes(data)
            rows = horizon_prefetch.mod_dependencies(mods / "x.hmod")
        names = [row["package"] for row in rows]
        self.assertEqual(sorted(names), ["fancy-regex", "real-clock-helper", "wat", "wgpu"])
        wat = next(row for row in rows if row["package"] == "wat")
        self.assertEqual((wat["version"], wat["default_features"], wat["features"]),
                         ("=1.261.0", False, ["std"]))
        manifest = horizon_prefetch.cargo_manifest(rows)
        import tomllib
        parsed = tomllib.loads(manifest)
        deps = parsed["dependencies"]
        self.assertEqual(len(deps), 4)
        self.assertTrue(all(key.startswith("dep") for key in deps))
        self.assertEqual(sorted(dep["package"] for dep in deps.values()),
                         ["fancy-regex", "real-clock-helper", "wat", "wgpu"])

    def test_semver_requirement_matching(self):
        matches = horizon_prefetch._version_matches
        self.assertTrue(matches("0.14.7", "^0.14.1"))
        self.assertTrue(matches("0.29.2-h4", "^0.29.2-h1"))
        self.assertTrue(matches("0.2.0", "^0.2"))
        self.assertTrue(matches("1.4.2", "^1"))
        self.assertFalse(matches("1.4.2", "^0.14.1"))
        self.assertFalse(matches("0.13.9", "^0.14.1"))
        self.assertFalse(matches("2.0.0", "^1.4"))
        self.assertFalse(matches("1.3.9", "^1.4"))
        self.assertTrue(matches("1.5.0", "^1.4"))
        self.assertFalse(matches("0.14.0", "^0.14.1"))

    def test_native_manifest_dependencies_are_fetched_and_verified(self):
        def dep_hmod(mod_id, version, deps=""):
            return hmod({
                "horizon-mod.toml": f"id = '{mod_id}'\nversion = '{version}'\napi = '0.2'\n"
                                    "[native]\ngame = '26.4.1'\n" + deps,
            })

        serverkeys = dep_hmod("serverkeys", "0.14.7")
        litematica = dep_hmod("litematica", "0.29.2-h4",
                              "[dependencies]\nchesttracker = { version = '^2.8', optional = true }\n")
        import hashlib
        catalog = {"projects": [
            {"id": "serverkeys", "versions": [
                {"version": "0.14.0", "game": "26.4.1", "file": {
                    "url": "https://example.test/serverkeys-old.hmod",
                    "sha256": "0" * 64, "size": len(serverkeys)}},
                {"version": "0.14.7", "game": "26.4.1", "file": {
                    "url": "https://example.test/serverkeys.hmod",
                    "sha256": hashlib.sha256(serverkeys).hexdigest(), "size": len(serverkeys)}}]},
            {"id": "litematica", "versions": [
                {"version": "0.29.2-h4", "game": "26.4.1", "file": {
                    "url": "https://example.test/litematica.hmod",
                    "sha256": hashlib.sha256(litematica).hexdigest(), "size": len(litematica)}}]},
        ]}
        bodies = {
            "https://example.test/serverkeys.hmod": serverkeys,
            "https://example.test/litematica.hmod": litematica,
        }

        with tempfile.TemporaryDirectory() as temp:
            mods = pathlib.Path(temp)
            (mods / "hub_atlas.hmod").write_bytes(hmod({
                "horizon-mod.toml": "id = 'hub_atlas'\nversion = '0.4.1'\napi = '0.2'\n"
                                    "[native]\ngame = '26.4.1'\n"
                                    "[dependencies]\nserverkeys = { version = '^0.14.1' }\n",
            }))
            (mods / "litematica_printer.hmod").write_bytes(hmod({
                "horizon-mod.toml": "id = 'litematica_printer'\nversion = '7.2.3-h2'\napi = '0.2'\n"
                                    "[native]\ngame = '26.4.1'\n"
                                    "[dependencies]\nlitematica = '^0.29.2-h1'\n",
            }))
            fetched = horizon_prefetch.resolve_mod_dependencies(
                mods, json_fetch=lambda url: catalog, bytes_fetch=lambda url: bodies[url])
            self.assertEqual(fetched, 2)
            deps = mods / "deps"
            self.assertEqual((deps / "serverkeys.hmod").read_bytes(), serverkeys)
            self.assertEqual((deps / "litematica.hmod").read_bytes(), litematica)
            self.assertFalse((deps / "chesttracker.hmod").exists())

        # Optional-only dependencies never need the catalog; a bad checksum is not written.
        def wrong_bytes(url):
            return b"wrong"
        with tempfile.TemporaryDirectory() as temp:
            mods = pathlib.Path(temp)
            (mods / "bad.hmod").write_bytes(hmod({
                "horizon-mod.toml": "id = 'bad'\nversion = '1.0.0'\napi = '0.2'\n"
                                    "[native]\ngame = '26.4.1'\n"
                                    "[dependencies]\nserverkeys = '^0.14.1'\n",
            }))
            with self.assertRaises(RuntimeError) as caught:
                horizon_prefetch.resolve_mod_dependencies(
                    mods, json_fetch=lambda url: catalog, bytes_fetch=wrong_bytes)
            self.assertIn("checksum mismatch", str(caught.exception))
            self.assertFalse((mods / "deps" / "serverkeys.hmod").exists())

    def test_prefetch_runs_cargo_fetch_with_the_store_cargo_home(self):
        calls = []

        class Done:
            returncode = 0
            stdout = ""
            stderr = ""

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return Done()

        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            mods = root / "mods"
            mods.mkdir()
            (mods / "x.hmod").write_bytes(hmod({
                "Cargo.toml": '[package]\nname="x"\nversion="0.1.0"\nedition="2024"\n'
                              '[dependencies]\nfancy-regex = "0.14"\n'}))
            (mods / "none.hmod").write_bytes(hmod({
                "Cargo.toml": '[package]\nname="y"\nversion="0.1.0"\nedition="2024"\n'
                              '[dependencies]\nhorizon-mod-api = { path = ".horizon/sdk/api/crates/horizon-mod-api" }\n'}))
            fetched = horizon_prefetch.prefetch(mods, root, runner)
        self.assertEqual(fetched, 1)
        self.assertEqual(len(calls), 1)
        command, kwargs = calls[0]
        self.assertEqual(command[:2], ["cargo", "fetch"])
        self.assertEqual(kwargs["env"]["CARGO_HOME"], str(root / "store" / "cargo"))
        self.assertEqual(kwargs["env"]["RUSTUP_HOME"], str(root / ".rustup"))
        self.assertTrue(kwargs["env"]["PATH"].startswith(str(root / "store" / "cargo" / "bin") + ":"))
        self.assertNotIn("CARGO_NET_OFFLINE", kwargs["env"])


if __name__ == "__main__":
    unittest.main()
