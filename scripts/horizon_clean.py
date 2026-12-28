#!/usr/bin/env python3
"""Keeps Horizon compile's `horizon-mods-<build>` releases small, as clean.py does Starling's `mods-<build>`: the
answers their index holds past its wait (clean.answers_prunable), and when a release is near the asset limit more
(clean.mods_prunable). It never touches Starling's `mods-`, `results*` or `requests` releases: clean.py does those.
"""
import pathlib
import re
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import clean  # noqa: E402
import horizon_store  # noqa: E402

# A Horizon build's library releases, if there are any, are skipped here: never mistaken for a mods release.
LIB_TAG = re.compile(r"horizon-mods-.*-lib.*")


def prune_mods(tag, now=None):
    """horizon-mods-<build> release `tag`: the answers its index holds (clean.answers_prunable), and when near the
    limit more (clean.mods_prunable), its index written again; and written again too when it lists a library that
    is gone. A release with no index gets one once it has a place."""
    own = clean.assets(tag)
    names = {a["name"] for a in own}
    index = (horizon_store.fetch_json(horizon_store.download_url(tag, horizon_store.INDEX)) or {}) \
        if horizon_store.INDEX in names else {}
    missing = [row for row in index.get("mods", []) if isinstance(row, dict) and row.get("file") not in names]
    unindexed = bool(own) and horizon_store.INDEX not in names
    if unindexed:
        gone = [] if len(own) < clean.MODS_PRUNE_AT else \
            clean.unindexed_prunable(own, lambda name: horizon_store.fetch_json(horizon_store.download_url(tag, name)))
    else:
        gone = clean.answers_prunable(own, index, time.time() if now is None else now)
        if len(own) - len(gone) >= clean.MODS_PRUNE_AT:
            names_gone = {a["name"] for a in gone}
            gone += [a for a in clean.mods_prunable(own, index) if a["name"] not in names_gone]
    deleted = 0
    try:
        for asset in gone:
            clean.delete(asset)
            deleted += 1
    finally:
        if gone or missing:
            print(f"{tag}: {len(own)} assets, {deleted} deleted, {len(missing)} gone from the index", flush=True)
        # Even when a deletion failed: the index no longer lists a library that is gone.
        # A release with no index gets one once it has a place: the next run prunes it as any other.
        if deleted or missing or (unindexed and len(own) - deleted < clean.RELEASE_HOLDS):
            horizon_store.write_index(tag.removeprefix("horizon-mods-"), horizon_store.run_gh, pathlib.Path("answer"))


def main():
    clean.left = clean.DELETIONS
    now = time.time()
    broken = []

    def attempt(name, do):
        try:
            return do()
        except (subprocess.CalledProcessError, OSError, ValueError) as e:
            broken.append(name)
            said = getattr(e, "stderr", None)
            said = said.decode(errors="replace") if isinstance(said, bytes) else (said or "")
            print(f"{name}: {e} {said.strip()}", flush=True)

    try:
        tags = attempt("releases", clean.release_tags) or []
        for tag in tags:
            if tag.startswith("horizon-mods-") and not LIB_TAG.fullmatch(tag):
                attempt(tag, lambda tag=tag: prune_mods(tag, now))
    except clean.Spent:
        print(f"{clean.DELETIONS} deletions done: the rest in the next run", flush=True)
    if broken:
        sys.exit(f"Not cleaned: {', '.join(broken)}")


if __name__ == "__main__":
    main()
