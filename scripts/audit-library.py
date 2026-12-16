"""Listen to every saved song in a folder and list the ones that sound badly cut.

Nothing is changed or uploaded. Each song file is checked the way Cadence checks a cut
before saving (services/audio_analysis.suspect_reason): it ends while its music is still
loud, or a clear gap sits a few seconds inside it with another song on the far side.

Usage (from backend/): venv/Scripts/python.exe ../scripts/audit-library.py "<music folder>"
"""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import numpy as np

sys.path.insert(0, os.getcwd())
from core.ffmpeg_utils import get_ffmpeg_path  # noqa: E402
from services.audio_analysis import suspect_reason  # noqa: E402
from services.audio_profile import FRAME, RATE  # noqa: E402

AUDIO = (".mp3", ".m4a", ".flac", ".opus", ".ogg")


def levels_db(path: str) -> np.ndarray:
    """Loudness per 50 ms frame, as Cadence measures it."""
    cmd = [get_ffmpeg_path(), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", path,
           "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    out = subprocess.run(cmd, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    x = np.frombuffer(out, dtype=np.int16).astype(np.float32) / 32768.0
    k = len(x) // FRAME
    rms = np.sqrt(np.mean(x[: k * FRAME].reshape(k, FRAME) ** 2, axis=1))
    return 20 * np.log10(np.maximum(rms, 1e-9))


def check(path: str) -> str:
    db = levels_db(path)
    # A saved song is one whole file: only its own last second is its end.
    return suspect_reason(db, 0.0, len(db) * FRAME / RATE, last=False)[0]


def main() -> None:
    root = sys.argv[1]
    files = sorted(os.path.join(d, f) for d, _, fs in os.walk(root) for f in fs if f.lower().endswith(AUDIO))
    with ThreadPoolExecutor(6) as pool:
        reasons = list(pool.map(check, files))
    bad = [(p, r) for p, r in zip(files, reasons) if r]
    print(f"{len(files)} songs checked, {len(bad)} sound badly cut")
    folder = None
    for path, reason in bad:
        where, name = os.path.split(os.path.relpath(path, root))
        if where != folder:
            folder = where
            print(f"\n{where}")
        print(f"  {name}\n      {reason}")


if __name__ == "__main__":
    main()
