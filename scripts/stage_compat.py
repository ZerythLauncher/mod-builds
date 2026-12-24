#!/usr/bin/env python3
"""Stage HEAD with this build's compatibility patches applied before the staging pass.

    python3 scripts/stage_compat.py ENGINE_ROOT PATCHES TARGET [--widen]

`tools/prebuilt_game.py stage` copies HEAD's tracked files to a scratch tree, widens it (`--widen`), syncs that tree
to TARGET/stage-in (the unstaged source kept beside the result), then runs the staging pass on the scratch tree. A
compatibility patch must be in the tree the pass reads: a `#[replaceable]` attribute or a restored hook API has to
be there when the pass writes functions.json and the generated mod API, and .unstaged must hold the same source a
mixin patch crate copies functions from. This runs the same `stage()`, with the one sync to TARGET/stage-in
preceded by `git apply` of every PATCHES/*.patch (sorted); a patch that does not apply stops the base with the
staged file's context around the failing hunk. Its last output line is the staged path, as
`prebuilt_game.py stage` prints it.
"""
import re
import subprocess
import sys
from pathlib import Path

CONTEXT = 25


def apply_patches(tree: Path, patches: Path) -> None:
    files = sorted(patches.glob("*.patch"))
    if not files:
        sys.exit(f"No compat patches in {patches}")
    for patch in files:
        # stderr: store_base.sh captures this process's stdout for the staged path alone.
        print(f"Compat patch: {patch.name}", file=sys.stderr, flush=True)
        applied = subprocess.run(["git", "apply", str(patch)], cwd=tree, text=True,
                                 capture_output=True)
        if applied.returncode == 0:
            continue
        text = patch.read_text(errors="replace")
        file = next((line[6:] for line in text.splitlines() if line.startswith("+++ b/")), "")
        hunk = next((int(m.group(1)) for line in text.splitlines()
                     if (m := re.match(r"@@ -(\d+)", line))), 1)
        print(f"::error::{patch.name} does not apply; {file} around line {hunk}:",
              file=sys.stderr)
        staged = tree / file
        if file and staged.is_file():
            lines = staged.read_text(errors="replace").splitlines()
            for number in range(max(hunk - CONTEXT, 1), min(hunk + CONTEXT, len(lines)) + 1):
                print(f"{number:6}: {lines[number - 1]}", file=sys.stderr)
        if applied.stderr.strip():
            print(applied.stderr.strip(), file=sys.stderr)
        sys.exit(1)


def main(argv: list[str]) -> None:
    if len(argv) < 3:
        raise SystemExit(__doc__)
    engine, patches, target = Path(argv[0]).resolve(), Path(argv[1]), Path(argv[2]).resolve()
    widen = "--widen" in argv[3:]
    sys.path.insert(0, str(engine / "tools"))
    import prebuilt_game

    original = prebuilt_game.sync_stage
    stage_in = target / "stage-in"

    def sync_stage(source: Path, destination: Path) -> None:
        # The sync to stage-in is the one the pass reads from and .unstaged keeps: patches go in first, so the
        # staged source and the unstaged source a mixin copies from are the same patched tree.
        if destination == stage_in:
            apply_patches(source, patches)
        original(source, destination)

    prebuilt_game.sync_stage = sync_stage
    print(prebuilt_game.stage(target, widen=widen))


if __name__ == "__main__":
    main(sys.argv[1:])
