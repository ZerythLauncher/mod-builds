"""horizon_store.py with a fake GitHub CLI: python -m unittest discover -s scripts -p 'test_horizon_store.py'"""
import hashlib
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import horizon_store

BUILD = "5e1f0c2d3a4b5c6d7e8f90a1b2c3d4e5f6a7b8c9"
REPO = "zerythlauncher/mod-builds"
RUST = "1.92.0"
TAG = f"horizon-mods-{BUILD}"


class Store(unittest.TestCase):
    def test_the_horizon_store_names_and_abis(self):
        self.assertEqual((horizon_store.SCHEMA, horizon_store.STORE, horizon_store.BUILDS, horizon_store.INDEX),
                         (1, "horizon-store", "builds.json", "index.json"))
        self.assertEqual(horizon_store.mods_tag(BUILD), TAG)
        self.assertEqual(horizon_store.TARGETS, {"arm64-v8a": "aarch64-linux-android"})
        self.assertEqual(horizon_store.PROFILES, ("fast",))
        self.assertTrue(horizon_store.JOB.fullmatch("0" * 32 + ".arm64-v8a"))
        self.assertFalse(horizon_store.JOB.fullmatch("0" * 32 + ".x86_64"))
        for gone in ("SHARDS", "LIB_TAG", "lib_tag", "lib_tags", "shard_assets", "port_digest"):
            self.assertFalse(hasattr(horizon_store, gone), gone)


class Register(unittest.TestCase):
    apk = "https://github.com/zerythlauncher/horizon/releases/download/nightly-1/horizon-preview-arm64-v8a.apk"

    def test_a_build_comes_first_with_its_profile_game_and_abi(self):
        older = {"schema": 1, "builds": [{"build": "1" * 40, "date": "2026-11-19", "abis": {}}]}
        made = horizon_store.register(older, BUILD, "nightly-1", "fast", "arm64-v8a", self.apk, "2026-11-20", game="26.3")
        self.assertEqual([b["build"] for b in made["builds"]], [BUILD, "1" * 40])
        row = made["builds"][0]
        self.assertEqual((row["nightly"], row["profile"], row["game"]), ("nightly-1", "fast", "26.3"))
        self.assertEqual(row["abis"], {"arm64-v8a": {"target": "aarch64-linux-android", "apk": self.apk}})
        self.assertNotIn("shards", row)

    def test_re_registering_keeps_the_abi_fields_and_other_fields_it_omits(self):
        made = horizon_store.register(None, BUILD, "nightly-1", "fast", "arm64-v8a", self.apk, "2026-11-20", game="26.3")
        again = horizon_store.register(made, BUILD, None, "fast", "arm64-v8a", None, "2026-11-20")
        self.assertEqual(len(again["builds"]), 1)
        row = again["builds"][0]
        self.assertEqual((row["nightly"], row["game"], row["profile"]), ("nightly-1", "26.3", "fast"))
        self.assertEqual(row["abis"]["arm64-v8a"], {"target": "aarch64-linux-android", "apk": self.apk})
        other = self.apk.replace("arm64-v8a", "other")
        again = horizon_store.register(again, BUILD, None, "fast", "arm64-v8a", other, "2026-11-20")
        self.assertEqual(again["builds"][0]["abis"]["arm64-v8a"], {"target": "aarch64-linux-android", "apk": other})

    def test_what_is_not_a_horizon_build_or_an_apk_off_github_is_refused(self):
        for args in ((None, "main", None, "fast", "arm64-v8a"), (None, BUILD, None, "fast", "x86_64"),
                     (None, BUILD, None, "quick", "arm64-v8a"),
                     (None, BUILD, None, "fast", "arm64-v8a", "https://example.com/x.apk")):
            with self.assertRaises(ValueError, msg=str(args)):
                horizon_store.register(*args)


class Publish(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.result = self.dir / "result"
        self.result.mkdir()
        self.out = self.dir / "answer"
        self.calls = []

    def gh(self, *args, check=True, quiet=False):
        uploaded = pathlib.Path(args[3]).read_bytes() if args[:2] == ("release", "upload") else None
        self.calls.append((args, uploaded))
        return 1 if args[:2] == ("release", "view") else 0

    def built(self, mod="veinminer", version="0.3.0", abi="arm64-v8a"):
        source = hashlib.sha256(f"{mod} {version}".encode()).hexdigest()
        job = horizon_store.job_of(source, abi)
        library = b"ELF arm64-v8a " + mod.encode()
        (self.result / f"{job}.so").write_bytes(library)
        status = {"state": "done", "id": mod, "version": version, "source": source, "abi": abi, "build": BUILD,
                  "library": f"lib{mod}.so", "sha256": hashlib.sha256(library).hexdigest(), "size": len(library),
                  "identity": f"{BUILD} {mod} {version} {RUST}"}
        (self.result / f"{job}.status.json").write_text(json.dumps(status))
        return job, status

    def asked(self, job):
        with mock.patch.dict(os.environ, {"JOB": job, "GH_REPO": REPO}):
            horizon_store.publish(self.result, BUILD, self.gh, self.out, "0" * 32)

    def uploads(self):
        return [(a[2], pathlib.Path(a[3]).name) for a, _ in self.calls if a[:2] == ("release", "upload")]

    def uploaded_json(self, suffix):
        return json.loads(next(data for args, data in self.calls
                               if args[:2] == ("release", "upload") and args[3].endswith(suffix)))

    def test_a_built_mod_goes_up_library_first_and_its_request_goes(self):
        job, _ = self.built()
        room = []
        with mock.patch.dict(os.environ, {"JOB": job, "GH_REPO": REPO}):
            horizon_store.publish(self.result, BUILD, self.gh, self.out, "0" * 32,
                                  room=lambda tag, n: room.append((tag, n)))
        names = [c[0] for c in self.calls]
        self.assertIn(("release", "create", TAG, "--prerelease", "--title", f"Mods for {BUILD[:12]}", "--notes", ""),
                      names)
        self.assertEqual(self.uploads(), [(TAG, f"{job}.so"), (TAG, f"{job}.json")])
        self.assertEqual(room, [(TAG, 2)])
        self.assertEqual(names[-1], ("release", "delete-asset", "requests", f"{'0' * 32}.bin", "-y"))
        status = self.uploaded_json(".json")
        self.assertEqual(set(status), {"state", "id", "version", "source", "abi", "build", "library", "sha256",
                                       "size", "identity"})
        self.assertNotIn("release", status)

    def test_a_forged_identity_or_a_missing_or_changed_library_is_refused(self):
        wrong = ("failed", "The build came out different from what it said.", False)
        # Identity's first word is another build.
        job, status = self.built()
        (self.result / f"{job}.status.json").write_text(
            json.dumps({**status, "identity": f"{'f' * 40} veinminer 0.3.0 {RUST}"}))
        self.asked(job)
        self.assertEqual(self.uploads(), [(TAG, f"{job}.failed.json")])
        failed = self.uploaded_json(".failed.json")
        self.assertEqual((failed["state"], failed["error"], failed["settled"]), wrong)
        self.assertEqual((failed["id"], failed["version"]), ("veinminer", "0.3.0"))
        self.assertNotIn("identity", failed)
        self.assertNotIn("library", failed)
        # Library missing.
        self.setUp()
        job, status = self.built()
        (self.result / f"{job}.so").unlink()
        self.asked(job)
        self.assertEqual(self.uploads(), [(TAG, f"{job}.failed.json")])
        failed = self.uploaded_json(".failed.json")
        self.assertEqual((failed["state"], failed["error"], failed["settled"]), wrong)
        # Library changed after its status was written.
        self.setUp()
        job, status = self.built()
        (self.result / f"{job}.so").write_bytes(b"ELF something else")
        self.asked(job)
        self.assertEqual(self.uploads(), [(TAG, f"{job}.failed.json")])
        failed = self.uploaded_json(".failed.json")
        self.assertEqual((failed["state"], failed["error"], failed["settled"]), wrong)

    def test_a_failed_status_publishes_its_failed_answer_with_settled(self):
        source = hashlib.sha256(b"broken mod").hexdigest()
        job = horizon_store.job_of(source, "arm64-v8a")
        status = {"state": "failed", "id": "veinminer", "version": "0.3.0", "source": source, "abi": "arm64-v8a",
                  "build": BUILD, "error": "error[E0425]: cannot find value `x`", "settled": True, "at": 1}
        (self.result / f"{job}.status.json").write_text(json.dumps(status))
        self.asked(job)
        self.assertEqual(self.uploads(), [(TAG, f"{job}.failed.json")])
        failed = self.uploaded_json(".failed.json")
        self.assertEqual((failed["state"], failed["id"], failed["version"], failed["settled"], failed["error"]),
                         ("failed", "veinminer", "0.3.0", True, "error[E0425]: cannot find value `x`"))
        self.assertEqual(set(failed), {"state", "id", "version", "source", "abi", "build", "error", "settled", "at"})

    def test_a_catalogs_answers_go_into_the_index_not_up_as_files(self):
        job, _ = self.built()
        put, room = [], []
        with mock.patch.dict(os.environ, {"GH_REPO": REPO}):
            os.environ.pop("JOB", None)
            os.environ.pop("ASK", None)
            horizon_store.publish(self.result, BUILD, self.gh, self.out, room=lambda tag, n: room.append((tag, n)),
                                  into_index=put.extend)
        self.assertEqual(self.uploads(), [(TAG, f"{job}.so")])
        self.assertEqual(room, [(TAG, 1)])
        self.assertEqual([(r["job"], r["state"]) for r in put], [(job, "done")])
        # A stale answer file from an earlier on-demand build is removed, not left to shadow it.
        self.assertIn(("release", "delete-asset", TAG, f"{job}.json", "-y"), [c[0] for c in self.calls])
        row = put[0]
        self.assertEqual(set(row), {"state", "job", "id", "version", "source", "abi", "build", "file", "library",
                                    "sha256", "size", "identity", "asset"})
        self.assertEqual((row["file"], row["asset"]), (f"{job}.so", 0))
        # A settled failure goes straight in too, with no file up.
        self.setUp()
        source = hashlib.sha256(b"broken").hexdigest()
        job = horizon_store.job_of(source, "arm64-v8a")
        status = {"state": "failed", "id": "wrench", "version": "1.0.0", "source": source, "abi": "arm64-v8a",
                  "build": BUILD, "error": "error[E0425]", "settled": True, "at": 1}
        (self.result / f"{job}.status.json").write_text(json.dumps(status))
        put = []
        with mock.patch.dict(os.environ, {"GH_REPO": REPO}):
            os.environ.pop("JOB", None)
            os.environ.pop("ASK", None)
            horizon_store.publish(self.result, BUILD, self.gh, self.out, into_index=put.extend)
        self.assertEqual(self.uploads(), [])
        self.assertEqual([(r["job"], r["state"], r["settled"]) for r in put], [(job, "failed", True)])
        # A stale failed answer asset must not shadow the fresh row in the index job.
        self.assertIn(("release", "delete-asset", TAG, f"{job}.failed.json", "-y"), [c[0] for c in self.calls])

    def test_a_build_that_never_ended_may_be_asked_again(self):
        job = horizon_store.job_of("a" * 64, "arm64-v8a")
        with mock.patch.dict(os.environ, {"JOB": job, "GH_REPO": REPO}):
            horizon_store.publish(self.result, BUILD, self.gh, self.out, "1" * 32, built=False)
        failure = self.uploaded_json(".failed.json")
        self.assertEqual((failure["error"], failure["settled"]), (horizon_store.DID_NOT_FINISH, False))

    def test_names_that_are_not_a_request_stop_it(self):
        with self.assertRaises(SystemExit):
            horizon_store.publish(self.result, "../etc", self.gh, self.out, "0" * 32)
        with self.assertRaises(SystemExit):
            horizon_store.publish(self.result, BUILD, self.gh, self.out, "not-an-ask")
        self.assertEqual(self.calls, [])


class Index(unittest.TestCase):
    def status(self, mod, version, abi="arm64-v8a", state="done"):
        source = hashlib.sha256(f"{mod} {version}".encode()).hexdigest()
        job = horizon_store.job_of(source, abi)
        about = {"id": mod, "version": version, "source": source, "abi": abi, "build": BUILD}
        if state == "done":
            return job, {"state": "done", **about, "library": f"lib{mod}.so", "sha256": "e" * 64, "size": 10,
                         "identity": f"{BUILD} {mod} {version} {RUST}"}
        return job, {"state": "failed", **about, "error": "error[E0425]", "settled": True, "at": 1}

    def test_the_index_lists_each_mod_with_its_exact_row_fields_and_the_failures(self):
        a, done = self.status("veinminer", "0.3.0")
        b, failed = self.status("wrench", "1.0.0", state="failed")
        answers = {f"{a}.json": done, f"{b}.failed.json": failed}
        listed = [{"name": n, "id": i}
                  for i, n in enumerate([f"{a}.so", f"{a}.json", f"{b}.failed.json", "index.json"])]
        made = horizon_store.index(BUILD, listed, answers.get)
        self.assertEqual((made["schema"], made["build"]), (1, BUILD))
        self.assertEqual([m["id"] for m in made["mods"]], ["veinminer"])
        row = made["mods"][0]
        self.assertEqual(set(row), {"state", "job", "id", "version", "source", "abi", "build", "file", "library",
                                    "sha256", "size", "identity", "asset"})
        self.assertEqual((row["state"], row["job"], row["file"], row["library"], row["source"], row["asset"],
                          row["identity"]),
                         ("done", a, f"{a}.so", "libveinminer.so", done["source"], 1,
                          f"{BUILD} veinminer 0.3.0 {RUST}"))
        failed_rows = [m for m in made["failed"] if not m["job"].startswith("unplayable-")]
        self.assertEqual(len(failed_rows), 1)
        frow = failed_rows[0]
        self.assertEqual(set(frow), {"state", "job", "id", "version", "source", "abi", "build", "error", "settled",
                                     "asset"})
        self.assertEqual((frow["state"], frow["job"], frow["settled"], frow["error"], frow["asset"]),
                         ("failed", b, True, "error[E0425]", 2))

    def test_a_stale_answer_or_kept_row_does_not_shadow_a_rebuilt_library(self):
        job, old = self.status("building_wand", "0.1.1")
        listed = [
            {"name": f"{job}.so", "id": 1, "size": 5},
            {"name": f"{job}.json", "id": 2, "size": 100},
        ]
        made = horizon_store.index(BUILD, listed, {f"{job}.json": old}.get)
        self.assertEqual(made["mods"], [])
        previous = {"schema": 1, "build": BUILD, "mods": [
            {"state": "done", "job": job, **{k: old[k] for k in ("id", "version", "source", "abi", "build")},
             "file": f"{job}.so", "library": "libbuilding_wand.so", "sha256": old["sha256"], "size": 10,
             "identity": old["identity"], "asset": 3}]}
        made = horizon_store.index(BUILD, [{"name": f"{job}.so", "id": 1, "size": 5}], lambda _: None, previous)
        self.assertEqual(made["mods"], [])

    def test_a_set_row_says_the_mods_its_library_holds(self):
        source = hashlib.sha256(b"set veinminer wrench").hexdigest()
        job = horizon_store.job_of(source, "arm64-v8a")
        status = {"state": "done", "id": "mixins", "version": "1", "source": source, "abi": "arm64-v8a",
                  "build": BUILD, "mods": ["veinminer", "wrench"], "library": "libmixins.so", "sha256": "e" * 64,
                  "size": 10, "identity": f"{BUILD} mixins 1 {RUST}"}
        listed = [{"name": f"{job}.so", "id": 1}, {"name": f"{job}.json", "id": 2}]
        made = horizon_store.index(BUILD, listed, {f"{job}.json": status}.get)
        row = made["mods"][0]
        self.assertEqual((row["id"], row["mods"], row["job"]), ("mixins", ["veinminer", "wrench"], job))

    def test_the_index_is_sorted_by_job_and_leaves_out_an_answer_that_lies_about_its_job(self):
        a, done = self.status("appleskin", "1.0.0")
        b, other = self.status("veinminer", "0.3.0")
        answers = {f"{a}.json": done, f"{b}.json": other}
        listed = [{"name": n, "id": i}
                  for i, n in enumerate([f"{a}.so", f"{a}.json", f"{b}.so", f"{b}.json"])]
        made = horizon_store.index(BUILD, listed, answers.get)
        self.assertEqual([m["job"] for m in made["mods"]], sorted([a, b]))
        self.assertEqual(sorted(m["id"] for m in made["mods"]), ["appleskin", "veinminer"])
        lying = {f"{a}.json": {**done, "source": "f" * 64}}
        made = horizon_store.index(BUILD, [{"name": f"{a}.so", "id": 1}, {"name": f"{a}.json", "id": 2}],
                                   lying.get)
        self.assertEqual(made["mods"], [])

    def test_the_index_lists_the_unplayable_mods_as_failed_for_good(self):
        # Horizon's own list is empty unless scripts/horizon_unplayable.json names mods; the index carries
        # whatever unplayable() returns as failed rows for good.
        import unittest.mock
        self.assertEqual(horizon_store.unplayable(), {})
        with unittest.mock.patch.object(horizon_store, "unplayable", return_value={"zoom": "a mod no build plays"}):
            made = horizon_store.index(BUILD, [], {}.get)
        zoom = [row for row in made["failed"] if row["job"] == "unplayable-zoom"]
        self.assertEqual(zoom, [{"state": "failed", "job": "unplayable-zoom", "id": "zoom",
                                 "error": "a mod no build plays", "settled": True}])


class Plan(unittest.TestCase):
    catalog = {
        "projects": [
            {"id": "veinminer", "kind": "native-mod", "versions": [
                {"version": "0.4.0", "game": "26.4", "file": {"url": "https://x/v4.hmod", "size": 9, "sha256": "d" * 64}},
                {"version": "0.3.0", "game": "26.3", "file": {"url": "https://x/v.hmod", "size": 9, "sha256": "a" * 64}},
                {"version": "0.2.0", "file": {"url": "https://x/v2.hmod", "size": 9, "sha256": "b" * 64}},
            ]},
            {"id": "content", "kind": "mod", "versions": [
                {"version": "1.0.0", "game": "26.3", "file": {"url": "https://x/c.hmod", "size": 9, "sha256": "c" * 64}}]},
            {"id": "pack", "kind": "resourcepack", "versions": [
                {"version": "1.0.0", "file": {"url": "https://x/p.hmod", "size": 9, "sha256": "9" * 64}}]},
            {"id": "gone", "kind": "native-mod", "versions": [
                {"version": "1.0.0", "game": "26.3", "file": {"url": "https://x/g.hmod", "size": 9, "sha256": "f" * 64}}]},
            {"id": "badfile", "kind": "native-mod", "versions": [
                {"version": "1.0.0", "game": "26.3", "file": {"url": "https://x/b.hmod", "size": 9, "sha256": "0" * 64}}]},
        ],
        "revoked": [{"id": "gone", "reason": "taken down"}, {"id": "badfile", "sha256": "0" * 64}],
    }

    def job(self, digit):
        return horizon_store.job_of(digit * 64, "arm64-v8a")

    def test_only_native_mods_for_this_game_not_revoked_are_planned_with_their_exact_fields(self):
        planned = horizon_store.plan(self.catalog, BUILD, ["arm64-v8a"], None, "26.3")
        self.assertEqual(planned, [{"id": "veinminer", "version": "0.3.0", "url": "https://x/v.hmod",
                                    "sha256": "a" * 64, "size": 9, "abi": "arm64-v8a", "job": self.job("a")}])
        for row in planned:
            self.assertEqual(set(row), {"id", "version", "url", "sha256", "size", "abi", "job"})
        # Content mods and packs are never compiled for Horizon.
        self.assertFalse(any(p["id"] in ("content", "pack") for p in planned))
        self.assertEqual(horizon_store.plan(self.catalog, BUILD, ["arm64-v8a"], None, "26.4")[0]["version"], "0.4.0")
        self.assertEqual(horizon_store.plan({"projects": [self.catalog["projects"][1]]}, BUILD,
                                            ["arm64-v8a"], None, "26.3"), [])

    def test_only_the_newest_buildable_version_is_planned_and_a_settled_failure_moves_to_the_one_before(self):
        versions = lambda have: [p["version"] for p in horizon_store.plan(self.catalog, BUILD, ["arm64-v8a"], have,
                                                                          "26.3")]
        self.assertEqual(versions(None), ["0.3.0"])
        self.assertEqual(versions({"mods": [{"id": "veinminer", "job": self.job("a")}], "failed": []}), [])
        failed = {"job": self.job("a"), "settled": True, "error": "error[E0034]"}
        self.assertEqual(versions({"mods": [], "failed": [failed]}), ["0.2.0"])
        self.assertEqual(versions({"mods": [{"id": "veinminer", "job": self.job("b")}], "failed": [failed]}), [])

    def test_failures_are_retried_only_for_the_transient_crate_message(self):
        planned = lambda error, settled=True: horizon_store.plan(
            self.catalog, BUILD, ["arm64-v8a"], {"mods": [], "failed": [{"job": self.job("a"), "settled": settled,
                                                                          "error": error}]}, "26.3")
        self.assertEqual([p["version"] for p in planned("The game's crates built again")], ["0.3.0"])
        self.assertEqual([p["version"] for p in planned("The game's crates built again", settled=False)], ["0.3.0"])
        self.assertEqual([p["version"] for p in planned("This mod has [native.mixin]: it needs the whole-game Compile.")],
                         ["0.2.0"])
        self.assertEqual([p["version"] for p in planned("This mod uses the crate serde_json: it needs the whole-game Compile.")],
                         ["0.2.0"])
        self.assertEqual([p["version"] for p in planned("error[E0425]: cannot find value `x`")], ["0.2.0"])

    def test_only_limits_the_plan_to_the_named_mods(self):
        self.assertEqual(horizon_store.plan(self.catalog, BUILD, ["arm64-v8a"], None, "26.3", only={"veinminer"}),
                         [{"id": "veinminer", "version": "0.3.0", "url": "https://x/v.hmod",
                           "sha256": "a" * 64, "size": 9, "abi": "arm64-v8a", "job": self.job("a")}])
        self.assertEqual(horizon_store.plan(self.catalog, BUILD, ["arm64-v8a"], None, "26.3", only={"wrench"}), [])

    def test_rebuild_plans_a_mod_the_index_holds_done_or_failed_again(self):
        have = {"mods": [{"id": "veinminer", "job": self.job("a")}], "failed": []}
        self.assertEqual(horizon_store.plan(self.catalog, BUILD, ["arm64-v8a"], have, "26.3"), [])
        again = horizon_store.plan(self.catalog, BUILD, ["arm64-v8a"], have, "26.3", rebuild={"veinminer"})
        self.assertEqual([(p["id"], p["version"]) for p in again], [("veinminer", "0.3.0")])
        failed = {"id": "veinminer", "job": self.job("a"), "settled": True, "error": "error[E0425]"}
        have = {"mods": [], "failed": [failed]}
        self.assertEqual([(p["id"], p["version"]) for p in horizon_store.plan(
            self.catalog, BUILD, ["arm64-v8a"], have, "26.3")], [("veinminer", "0.2.0")])
        self.assertEqual([(p["id"], p["version"]) for p in horizon_store.plan(
            self.catalog, BUILD, ["arm64-v8a"], have, "26.3", rebuild={"veinminer"})], [("veinminer", "0.3.0")])

    def test_main_plan_reads_the_horizon_catalog_and_passes_rebuild_through(self):
        catalog = {"projects": [{"id": "veinminer", "kind": "native-mod", "versions": [
            {"version": "0.3.0", "game": "26.3", "file": {"url": "https://x/v.hmod", "size": 9, "sha256": "a" * 64}}]}]}
        have = {"mods": [{"id": "veinminer", "job": self.job("a")}], "failed": []}
        row = {"build": BUILD, "abis": {"arm64-v8a": {"target": "aarch64-linux-android"}}, "profile": "fast",
               "game": "26.3"}
        out = pathlib.Path(tempfile.mkdtemp()) / "plan.json"
        base = {"BUILD": BUILD, "GH_REPO": REPO, "ABIS": "arm64-v8a", "GITHUB_OUTPUT": ""}
        with mock.patch.object(horizon_store, "fetch_json", return_value=catalog) as fetched, \
                mock.patch.object(horizon_store, "build_row", return_value=row), \
                mock.patch.object(horizon_store, "index_now", return_value=have):
            with mock.patch.dict(os.environ, {**base, "REBUILD": ""}):
                horizon_store.main(["horizon_store.py", "plan", str(out)])
            self.assertEqual(json.loads(out.read_text()), [])
            with mock.patch.dict(os.environ, {**base, "REBUILD": "veinminer"}):
                horizon_store.main(["horizon_store.py", "plan", str(out)])
        planned = json.loads(out.read_text())
        self.assertEqual([(p["id"], p["version"], p["job"]) for p in planned],
                         [("veinminer", "0.3.0", self.job("a"))])
        with mock.patch.object(horizon_store, "fetch_json", return_value=catalog), \
                mock.patch.object(horizon_store, "build_row", return_value=row), \
                mock.patch.object(horizon_store, "index_now", return_value=have):
            with mock.patch.dict(os.environ, {**base, "REBUILD": "veinminer", "ONLY": "other"}):
                horizon_store.main(["horizon_store.py", "plan", str(out)])
        self.assertEqual(json.loads(out.read_text()), [])
        self.assertEqual(fetched.call_args, mock.call(horizon_store.CATALOG))


class Fetch(unittest.TestCase):
    def test_a_file_that_is_not_the_catalogs_sha256_is_left_out(self):
        good = b"the hmod the catalog lists"
        good_sha = hashlib.sha256(good).hexdigest()
        planned = [
            {"id": "veinminer", "version": "0.3.0", "url": "https://x/v.hmod", "sha256": good_sha, "size": len(good),
             "abi": "arm64-v8a", "job": horizon_store.job_of(good_sha, "arm64-v8a")},
            {"id": "wrench", "version": "1.0.0", "url": "https://x/w.hmod", "sha256": "f" * 64, "size": 9,
             "abi": "arm64-v8a", "job": horizon_store.job_of("f" * 64, "arm64-v8a")},
        ]
        bodies = {"https://x/v.hmod": good, "https://x/w.hmod": b"something else"}
        into = pathlib.Path(tempfile.mkdtemp()) / "mods"
        with mock.patch.object(horizon_store, "fetch", side_effect=lambda url, limit=horizon_store.LARGEST_MOD:
                               bodies[url]):
            kept = horizon_store.fetch_planned(planned, into)
        self.assertEqual(kept, [planned[0]])
        self.assertEqual((into / f"{good_sha}.hmod").read_bytes(), good)
        self.assertFalse((into / f"{'f' * 64}.hmod").exists())


class Clean(unittest.TestCase):
    def test_distinct_mixin_sets_are_not_older_versions_of_each_other(self):
        import clean
        listed = [
            {"name": "a.arm64-v8a.so", "created_at": "2026-12-29T00:00:00Z"},
            {"name": "b.arm64-v8a.so", "created_at": "2026-12-29T01:00:00Z"},
        ]
        index = {"mods": [
            {"id": "mixins", "job": "a.arm64-v8a", "mods": ["mod_a", "mod_b"]},
            {"id": "mixins", "job": "b.arm64-v8a", "mods": ["mod_a", "mod_c"]},
        ]}
        self.assertEqual(clean.mods_prunable(listed, index), [])
        # The same set's older build still goes.
        index["mods"].append({"id": "mixins", "job": "c.arm64-v8a", "mods": ["mod_a", "mod_b"]})
        listed.append({"name": "c.arm64-v8a.so", "created_at": "2026-12-29T02:00:00Z"})
        self.assertEqual([a["name"] for a in clean.mods_prunable(listed, index)], ["a.arm64-v8a.so"])


if __name__ == "__main__":
    unittest.main()
