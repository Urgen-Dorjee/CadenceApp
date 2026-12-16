"""Listen to every saved song in a folder and list the ones that sound badly cut.

Nothing is changed or uploaded. Two signs, each read from the song file alone:
  - it ends mid-music: still loud in its last half second, so the song was cut off;
  - it holds a piece of its neighbour: a clear gap a few seconds from the start (or the
    end) with music on both sides, so the real boundary between songs is there.

Usage (from backend/): venv/Scripts/python.exe ../scripts/audit-library.py "<music folder>"
"""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import numpy as np

sys.path.insert(0, os.getcwd())
from core.ffmpeg_utils import get_ffmpeg_path  # noqa: E402

RATE = 8000
HOP_S = 0.05
AUDIO = (".mp3", ".m4a", ".flac", ".opus", ".ogg")
EDGE_S = 30.0         # a neighbour's piece is looked for this far from either end
ENDS_LOUD_DB = 10.0   # last half second within this much of the song's typical level: cut off
GAP_BELOW_DB = 30.0   # a gap is this much quieter than the song...
GAP_FLOOR_DB = -55.0  # ...or quieter than this
GAP_MIN_S = 0.3


def decode(path: str) -> np.ndarray:
    cmd = [get_ffmpeg_path(), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", path,
           "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    out = subprocess.run(cmd, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    return np.frombuffer(out, dtype=np.int16).astype(np.float32) / 32768.0


def levels_db(samples: np.ndarray) -> np.ndarray:
    n = int(RATE * HOP_S)
    k = len(samples) // n
    rms = np.sqrt(np.mean(samples[: k * n].reshape(k, n) ** 2, axis=1) + 1e-12)
    return 20 * np.log10(rms + 1e-9)


def quiet_runs(db: np.ndarray, quiet: float, lo_s: float, hi_s: float) -> list[tuple[float, float]]:
    runs, start = [], None
    lo, hi = int(lo_s / HOP_S), min(int(hi_s / HOP_S), len(db))
    for i in range(lo, hi + 1):
        if i < hi and db[i] < quiet:
            start = i if start is None else start
        elif start is not None:
            if (i - start) * HOP_S >= GAP_MIN_S:
                runs.append((start * HOP_S, i * HOP_S))
            start = None
    return runs


def check(path: str) -> list[str]:
    db = levels_db(decode(path))
    if len(db) < 40:
        return []
    duration = len(db) * HOP_S
    loud = db[db > -60]
    level = float(np.median(loud)) if len(loud) else -60.0
    quiet = max(level - GAP_BELOW_DB, GAP_FLOOR_DB)
    found = []
    tail = float(np.mean(db[-11:-1]))
    if tail > level - ENDS_LOUD_DB:
        found.append(f"ends mid-music (last half second {tail - level:+.0f} dB against the song)")
    for a, b in quiet_runs(db, quiet, 1.5, min(EDGE_S, duration / 3)):
        if np.mean(db[: int(a / HOP_S)]) > level - 15:
            found.append(f"starts with {a:.0f} s of the previous song (gap at {a:.1f}-{b:.1f} s)")
            break
    for a, b in reversed(quiet_runs(db, quiet, max(duration - EDGE_S, duration * 2 / 3), duration - 1.5)):
        if np.mean(db[int(b / HOP_S):]) > level - 15:
            found.append(f"ends with {duration - b:.0f} s of the next song (gap {duration - a:.1f} s before the end)")
            break
    return found


def main() -> None:
    root = sys.argv[1]
    files = sorted(os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs if f.lower().endswith(AUDIO))
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(check, files))
    bad = [(p, r) for p, r in zip(files, results) if r]
    print(f"{len(files)} songs checked, {len(bad)} sound badly cut")
    folder = None
    for path, problems in bad:
        where, name = os.path.split(os.path.relpath(path, root))
        if where != folder:
            folder = where
            print(f"\n{where}")
        print(f"  {name}")
        for p in problems:
            print(f"      {p}")


if __name__ == "__main__":
    main()
