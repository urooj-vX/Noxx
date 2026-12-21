"""Stdlib mutation fuzzing of the strict ustar reader (Phase 1 U2; Phase 0D F3).

Usage: python scripts/fuzz_artifact_reader.py [iterations] [seed]

Pass criteria (Phase 0D): 0 unexpected exceptions (anything but ImportRejected), and every accepted
archive's change set re-validates through `check_change_set` and contains only policy-clean paths.
Coverage-guided fuzzing (Atheris) is a separate, later requirement.
"""
from __future__ import annotations

import io
import json
import random
import sys
import tarfile
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from noxx.artifact_reader import read_ustar  # noqa: E402
from noxx.path_policy import ImportRejected, check_change_set, check_path  # noqa: E402

BASELINE = {"README.md": ("100644", ""), "src/app.py": ("100644", ""), "bin/run.sh": ("100755", "")}


def _seed_archive(members: list[tuple[str, int, bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:  # writer only
        for name, mode, data in members:
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode, ti.mtime = len(data), mode, 0
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


SEEDS = [
    _seed_archive([("src/app.py", 0o644, b"x = 2\n"), ("src/new.py", 0o644, b"y = 1\n")]),
    _seed_archive([("bin/run.sh", 0o755, b"#!/bin/sh\necho 2\n")]),
    _seed_archive([("docs/" + "d" * 60 + "/" + "a" * 90 + ".md", 0o644, b"long name via prefix\n")]),
    _seed_archive([("README.md", 0o644, bytes(range(256)) * 3)]),
]


def mutate(rng: random.Random, data: bytes) -> bytes:
    b = bytearray(data)
    for _ in range(rng.randint(1, 8)):
        op = rng.random()
        if op < 0.45 and b:
            b[rng.randrange(len(b))] = rng.randrange(256)
        elif op < 0.6 and b:
            i = rng.randrange(len(b))
            b[i:i + rng.randint(1, 64)] = b""
        elif op < 0.75:
            i = rng.randrange(len(b) + 1)
            b[i:i] = bytes(rng.randrange(256) for _ in range(rng.randint(1, 64)))
        elif op < 0.85 and b:
            b = b[: rng.randrange(len(b))]
        elif op < 0.95 and len(b) >= 512:  # rewrite a header field and fix the checksum
            h = rng.randrange(len(b) // 512) * 512
            field = rng.choice([(0, 100), (100, 8), (124, 12), (156, 1), (157, 100), (257, 8), (345, 155)])
            for k in range(field[1]):
                b[h + field[0] + k] = rng.choice(b"0123456789./\0 aA\xc3\xa9.GIT~")
            b[h + 148:h + 156] = b" " * 8
            b[h + 148:h + 156] = f"{sum(b[h:h + 512]):06o}\0 ".encode()
        else:
            b += b"\0" * rng.choice((512, 1024, 10240))
    return bytes(b)


def main() -> int:
    iterations = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000
    rng = random.Random(int(sys.argv[2]) if len(sys.argv) > 2 else 1)
    stats = {"iterations": iterations, "accepted": 0, "rejected": 0, "unexpected": 0, "revalidation_failures": 0}
    t0 = time.time()
    first_unexpected = ""
    for _ in range(iterations):
        data = mutate(rng, rng.choice(SEEDS))
        try:
            changes = read_ustar(io.BytesIO(data), BASELINE)
        except ImportRejected:
            stats["rejected"] += 1
            continue
        except Exception:  # noqa: BLE001 - the property under test
            stats["unexpected"] += 1
            first_unexpected = first_unexpected or traceback.format_exc()[-1500:]
            continue
        stats["accepted"] += 1
        try:
            for path in changes:
                check_path(path, BASELINE)
            check_change_set(changes, BASELINE)
        except ImportRejected:
            stats["revalidation_failures"] += 1
    stats["seconds"] = round(time.time() - t0, 1)
    print(json.dumps(stats))
    if first_unexpected:
        print(first_unexpected, file=sys.stderr)
    return 0 if stats["unexpected"] == 0 and stats["revalidation_failures"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
