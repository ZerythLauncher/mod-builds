#!/usr/bin/env python3
"""The compat prototype's samples: download them and make mod_lib.py's jobs, then summarize its answers.

    python3 scripts/compat_prototype.py prepare MODS JOBS ABI
    python3 scripts/compat_prototype.py summarize RESULT

`prepare` reads scripts/compat/prototype_samples.json (each package's registry URL and SHA-256, from Stage 1),
downloads each into MODS/<sha256>.hmod (an .smod is the same zip an .hmod is), verifies the digest, and writes
JOBS/<job>.json, one job per package, which `mod_lib.py build` takes. It changes nothing else and publishes nothing.

`summarize` reads RESULT/<job>.status.json (mod_lib.py's answer) and RESULT/<job>.log (the workflow's capture of
that build's output): RESULT/summary.json and RESULT/summary.txt, a row per sample with a built library's name,
size and SHA-256, or the errors it failed with and the last lines of its output.
"""
import hashlib
import json
import pathlib
import sys
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
SAMPLES = HERE / "compat" / "prototype_samples.json"
LAST_LINES = 40


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while chunk := source.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def job_of(source, abi):
    """mod_lib.py's job of a package: <sha256[:32]>.<abi> (store.py job_of)."""
    return f"{source[:32]}.{abi}"


def fetch(url, into):
    """`url` into `into`, retrying a few times as GitHub's release download does."""
    for attempt in range(1, 5):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "compat-prototype"})
            with urllib.request.urlopen(request, timeout=120) as answer, open(into, "wb") as target:
                while chunk := answer.read(1 << 20):
                    target.write(chunk)
            return
        except OSError as e:
            into.unlink(missing_ok=True)
            if attempt == 4:
                raise SystemExit(f"{url}: {e}")
            print(f"{url}: {e}; trying again", flush=True)
            time.sleep(5 * attempt)


def prepare(argv):
    if len(argv) != 4:
        raise SystemExit(__doc__)
    mods, jobs, abi = pathlib.Path(argv[1]), pathlib.Path(argv[2]), argv[3]
    mods.mkdir(parents=True, exist_ok=True)
    jobs.mkdir(parents=True, exist_ok=True)
    samples = json.loads(SAMPLES.read_text())["samples"]
    for sample in samples:
        digest = sample["sha256"]
        package = mods / f"{digest}.hmod"
        if package.is_file() and sha256_of(package) == digest:
            print(f"{sample['id']} {sample['version']}: kept {package.name}", flush=True)
        else:
            print(f"{sample['id']} {sample['version']}: {sample['url']}", flush=True)
            fetch(sample["url"], package)
            got = sha256_of(package)
            if got != digest:
                package.unlink(missing_ok=True)
                raise SystemExit(f"{sample['id']} {sample['version']}: SHA-256 {got}, not {digest}")
            if package.stat().st_size != sample["size"]:
                raise SystemExit(f"{sample['id']} {sample['version']}: {package.stat().st_size} bytes, not {sample['size']}")
        job = job_of(digest, abi)
        (jobs / f"{job}.json").write_text(json.dumps([{
            "job": job, "abi": abi, "sha256": digest,
            "id": sample["id"], "version": sample["version"], "role": sample["role"],
        }]))
        print(f"{sample['id']} {sample['version']}: job {job}", flush=True)


def summarize(argv):
    if len(argv) != 2:
        raise SystemExit(__doc__)
    result = pathlib.Path(argv[1])
    rows = []
    for status_file in sorted(result.glob("*.status.json")):
        status = json.loads(status_file.read_text())
        job = status_file.name[: -len(".status.json")]
        row = {"job": job, "id": status.get("id"), "version": status.get("version"),
               "abi": status.get("abi"), "state": status.get("state")}
        log = result / f"{job}.log"
        lines = log.read_text(errors="replace").splitlines() if log.is_file() else []
        if status.get("state") == "done":
            library = result / f"{job}.so"
            row.update(library=status.get("library"), identity=status.get("identity"),
                       sha256=status.get("sha256"), size=status.get("size"),
                       file=library.name, file_exists=library.is_file())
        else:
            row.update(error=status.get("error"), settled=status.get("settled"),
                       last=[line for line in lines if line.strip()][-LAST_LINES:])
        rows.append(row)
    (result / "summary.json").write_text(json.dumps(rows, indent=1) + "\n")
    table = ["| mod | version | state | result |", "|---|---|---|---|"]
    for row in rows:
        if row["state"] == "done":
            answer = f"`{row['library']}` {row['size']} B sha256:{row['sha256']}"
        else:
            answer = (row.get("error") or "").replace("\n", " / ").replace("|", "\\|") or "failed"
        table.append(f"| {row['id']} | {row['version']} | {row['state']} | {answer[:400]} |")
    text = "# Compat prototype: " + ", ".join(sorted({str(row['abi']) for row in rows})) + "\n\n" + "\n".join(table) + "\n"
    for row in rows:
        if row["state"] != "done" and row.get("last"):
            text += f"\n## {row['id']} {row['version']} ({row['job']}): last {LAST_LINES} lines\n```\n" + "\n".join(row["last"]) + "\n```\n"
    (result / "summary.txt").write_text(text)
    print(text)


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("prepare", "summarize"):
        raise SystemExit(__doc__)
    (prepare if sys.argv[1] == "prepare" else summarize)(sys.argv[1:])
