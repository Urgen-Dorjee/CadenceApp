"""Find songs from the audio itself, and snap cuts to the quietest point.

Used when a video has no tracklist. Two signals, from one AudioProfile:

1. Silent gaps (strong): runs of quiet 50 ms frames between songs.
2. Music change (weaker): where the sound before a point differs most from
   the sound after it, which is how songs in a crossfaded jukebox meet.

Either kind of cut is kept only if the music on its two sides isn't the same song
(see merge_same_song). A song is never cut for being long.
"""

import asyncio
import subprocess
from typing import Any

import numpy as np

from core.ffmpeg_utils import get_ffmpeg_path
from services.audio_profile import BLOCK, BLOCK_S, FRAME_S, AudioProfile, block_features
from services.tracklist import make_track

ANALYSIS_RATE = 8000
MIN_TRACK_SECONDS = 90.0
SILENCE_DB = -38.0
MIN_SILENCE_SECONDS = 0.4
NOVELTY_WINDOW_SECONDS = 12.0
STRONG_NOVELTY_Z = 4.0  # enough to cut anywhere

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# --- Silent gaps -----------------------------------------------------------------

def silences_from_rms(rms: np.ndarray, threshold_db: float = SILENCE_DB,
                      min_length: float = MIN_SILENCE_SECONDS) -> list[tuple[float, float]]:
    """(start, end) of every run of frames quieter than `threshold_db` dBFS."""
    if len(rms) == 0:
        return []
    quiet = 20 * np.log10(np.maximum(rms, 1e-9)) < threshold_db
    padded = np.concatenate([[False], quiet, [False]])
    changes = np.flatnonzero(padded[1:] != padded[:-1])
    runs = changes.reshape(-1, 2)
    min_frames = int(round(min_length / FRAME_S))
    return [(round(a * FRAME_S, 3), round(b * FRAME_S, 3)) for a, b in runs if b - a >= min_frames]


def boundaries_from_silences(
    silences: list[tuple[float, float]], duration: float, min_track: float = MIN_TRACK_SECONDS
) -> list[tuple[float, float]]:
    """Choose cut points from silent gaps. Returns (time, confidence), sorted by time.

    Longer gaps win. A gap is skipped if accepting it would create a song shorter
    than `min_track`, which filters out quiet bridges inside one song.
    """
    candidates = sorted(silences, key=lambda s: s[1] - s[0], reverse=True)
    accepted: list[tuple[float, float]] = []
    for start, end in candidates:
        mid = (start + end) / 2
        if mid < min_track or duration - mid < min_track:
            continue
        if any(abs(mid - t) < min_track for t, _ in accepted):
            continue
        gap = end - start
        accepted.append((mid, min(0.85, 0.45 + gap / 5)))
    return sorted(accepted)


# --- Music change ----------------------------------------------------------------

def novelty_curve(features: np.ndarray, window_s: float = NOVELTY_WINDOW_SECONDS) -> np.ndarray:
    """For each 0.5 s block: how different the next `window_s` sounds from the last.

    Features are standardised per dimension, then the distance between the mean
    of the window before and the window after is taken (prefix sums keep it O(n)).
    Returned as a robust z-score so thresholds don't depend on the recording.
    """
    n = len(features)
    w = max(1, int(round(window_s / BLOCK_S)))
    curve = np.zeros(n)
    if n < 2 * w + 1:
        return curve
    std = features.std(axis=0)
    z = (features - features.mean(axis=0)) / np.where(std > 1e-9, std, 1)
    csum = np.vstack([np.zeros(z.shape[1]), np.cumsum(z, axis=0)])
    i = np.arange(w, n - w + 1)
    before = (csum[i] - csum[i - w]) / w
    after = (csum[i + w] - csum[i]) / w
    curve[i] = np.linalg.norm(after - before, axis=1)
    # Light smoothing, then a robust z-score (median / MAD).
    curve = np.convolve(curve, np.ones(3) / 3, mode="same")
    valid = curve[w:n - w]
    med = np.median(valid)
    mad = np.median(np.abs(valid - med)) * 1.4826 or 1.0
    out = (curve - med) / mad
    out[:w] = out[n - w:] = 0
    return out


def add_strong_changes(
    cuts: list[tuple[float, float]], novelty: np.ndarray, duration: float,
    min_z: float = STRONG_NOVELTY_Z, min_track: float = MIN_TRACK_SECONDS,
) -> list[tuple[float, float]]:
    """Add cuts at very clear music changes, strongest first, keeping songs ≥ `min_track`.

    This is what finds songs in a crossfaded jukebox, where there are no gaps. The caller
    checks each one with merge_same_song.
    """
    result = list(cuts)
    for idx in np.argsort(novelty)[::-1]:
        z = float(novelty[idx])
        if z < min_z:
            break
        t = (idx + 0.5) * BLOCK_S
        if t < min_track or duration - t < min_track:
            continue
        if any(abs(t - c) < min_track for c, _ in result):
            continue
        result.append((round(t, 3), round(min(0.65, 0.45 + 0.04 * z), 2)))
    return sorted(result)


# Jukeboxes often leave only a split second of silence between songs: too short for
# silences_from_rms, but much deeper than any pause inside a song.
DIP_BELOW_MEDIAN_DB = 37.0  # a dip is at least this much quieter than the typical level...
DIP_FLOOR_DB = -50.0        # ...and quieter than this
DIP_MERGE_S = 3.0
SONG_MIN_S = 150.0          # songs found this way should be 2.5 to 10 minutes long
SONG_MAX_S = 600.0


def short_dips(profile: AudioProfile, start: float, end: float, margin: float = 60.0) -> list[tuple[float, float]]:
    """(time, depth below the typical level in dB) of every brief near-silence inside (start, end)."""
    db = 20 * np.log10(np.maximum(profile.rms, 1e-9))
    if not len(db):
        return []
    threshold = min(DIP_FLOOR_DB, float(np.median(db)) - DIP_BELOW_MEDIAN_DB)
    quiet = np.concatenate([[False], db < threshold, [False]])
    runs = np.flatnonzero(quiet[1:] != quiet[:-1]).reshape(-1, 2)
    dips: list[tuple[float, float]] = []
    for a, b in runs:
        i = int(a + np.argmin(db[a:b]))
        t = round((a + b) / 2 * FRAME_S, 3)  # the middle of the silence
        if not (start + margin < t < end - margin):
            continue
        depth = float(np.median(db)) - max(float(db[i]), -100.0)
        if dips and t - dips[-1][0] < DIP_MERGE_S:
            if depth > dips[-1][1]:
                dips[-1] = (t, depth)
            continue
        dips.append((t, depth))
    return dips


def _choose(candidates: list[tuple[float, float]], start: float, end: float, count: int) -> list[tuple[float, float]]:
    """Exactly `count` of `candidates`, giving songs of believable, similar lengths (deeper dips win ties)."""
    typical = (end - start) / (count + 1)

    def cost(a: float, b: float) -> float:
        length = b - a
        outside = max(0.0, SONG_MIN_S - length) + max(0.0, length - SONG_MAX_S)
        return outside / 10 + ((length - typical) / typical) ** 2

    times = [t for t, _ in candidates]
    bonus = [-depth / 1000 for _, depth in candidates]
    m = len(times)
    inf = float("inf")
    # best[k][j]: lowest cost with k + 1 cuts chosen, the last at candidate j
    best = [[inf] * m for _ in range(count)]
    back = [[-1] * m for _ in range(count)]
    for j in range(m):
        best[0][j] = cost(start, times[j]) + bonus[j]
    for k in range(1, count):
        for j in range(k, m):
            for i in range(k - 1, j):
                c = best[k - 1][i] + cost(times[i], times[j]) + bonus[j]
                if c < best[k][j]:
                    best[k][j], back[k][j] = c, i
    j = min(range(m), key=lambda j: best[count - 1][j] + cost(times[j], end))
    chosen = []
    for k in range(count - 1, -1, -1):
        chosen.append(candidates[j])
        j = back[k][j]
    return chosen[::-1]


def cuts_in_range(profile: AudioProfile, start: float, end: float, count: int,
                  min_track: float = MIN_TRACK_SECONDS) -> list[tuple[float, float]]:
    """`count` cuts between `start` and `end`, for when the number of songs there is known.

    Brief silences between songs come first, choosing the ones that give songs of
    believable lengths; then longer silent gaps and, last, the clearest music changes
    (with a low confidence, so the review screen asks about them).
    Returns (time, confidence) sorted by time.
    """
    if count <= 0 or end - start < 2 * min_track:
        return []
    dips = short_dips(profile, start, end)
    if len(dips) >= count:
        chosen = _choose(dips, start, end, count)
        edges = [start] + [t for t, _ in chosen] + [end]
        cuts = []
        for i, (t, _) in enumerate(chosen):
            believable = all(SONG_MIN_S <= b - a <= SONG_MAX_S for a, b in ((edges[i], t), (t, edges[i + 2])))
            cuts.append((t, 0.75 if believable else 0.5))
        return cuts

    cuts = [(t, 0.7) for t, _ in dips]
    inside = [(a - start, b - start) for a, b in silences_from_rms(profile.rms) if a > start and b < end]
    for t, conf in sorted(boundaries_from_silences(inside, end - start, min_track), key=lambda c: c[1], reverse=True):
        if len(cuts) >= count:
            break
        if all(abs(t + start - c) >= min_track for c, _ in cuts):
            cuts.append((round(t + start, 3), min(conf, 0.6)))
    if len(cuts) < count:
        novelty = novelty_curve(profile.features)
        lo, hi = int((start + min_track) / BLOCK_S), min(int((end - min_track) / BLOCK_S), len(novelty) - 1)
        for idx in (lo + np.argsort(novelty[lo:hi + 1])[::-1] if hi > lo else []):
            if len(cuts) >= count:
                break
            t = round((int(idx) + 0.5) * BLOCK_S, 3)
            if all(abs(t - c) >= min_track for c, _ in cuts):
                cuts.append((t, 0.45))
    return sorted(cuts)


SAME_MUSIC_SIMILARITY = 0.75   # sound before and after this alike: still the same song
SAME_MUSIC_WINDOW_S = 60.0


def _quiet_passage(profile: AudioProfile, t: float) -> bool:
    """A quiet moment that isn't real silence, with the same music on both sides: a soft
    passage inside a song, not the gap between two songs."""
    db = 20 * np.log10(np.maximum(profile.rms, 1e-9))
    i, w = int(t / FRAME_S), int(2.0 / FRAME_S)
    if len(db) == 0 or float(db[max(0, i - w):i + w].min()) < DIP_FLOOR_DB:
        return False
    features = profile.features
    if len(features) < 4:
        return False
    z = (features - features.mean(0)) / (features.std(0) + 1e-9)
    b, span = int(t / BLOCK_S), int(SAME_MUSIC_WINDOW_S / BLOCK_S)
    before, after = z[max(0, b - span):max(0, b - 4)], z[b + 4:b + span]
    if len(before) < 10 or len(after) < 10:
        return False
    x, y = before.mean(0), after.mean(0)
    similarity = float(np.dot(x, y) / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-9))
    return similarity > SAME_MUSIC_SIMILARITY


# --- Same song on both sides of a cut? --------------------------------------------
#
# Songs repeat themselves: a chorus or refrain comes back. When a passage after a cut
# plays again something heard before it, both sides are one song, however much the sound
# changed at the cut (a chorus giving way to an instrumental break, a quiet bridge).
# Two different songs don't share passages. Passages are compared by their chroma (which
# notes are playing), allowing a key change of a semitone for a last chorus.

PASSAGE_BLOCKS = 16        # 8 s passages...
PASSAGE_HOP_BLOCKS = 2     # ...starting every second
REPEAT_REACH_S = 240.0     # compared up to 4 minutes either side of the cut
REPEAT_SIMILARITY = 0.6
SAME_SONG_REPEAT_S = 8.0   # a stretch this long heard on both sides: one song
CUT_EDGE_S = 3.0           # the seconds right at the cut are left out


def _passages(chroma: np.ndarray, a: int, b: int) -> np.ndarray:
    """Normalised 8 s passages of chroma blocks a..b, one per second (rows)."""
    starts = range(max(0, a), b - PASSAGE_BLOCKS + 1, PASSAGE_HOP_BLOCKS)
    if len(starts) == 0:
        return np.zeros((0, PASSAGE_BLOCKS * chroma.shape[1]))
    rows = np.stack([chroma[i:i + PASSAGE_BLOCKS].ravel() for i in starts])
    rows = rows - rows.mean(axis=1, keepdims=True)
    return rows / (np.linalg.norm(rows, axis=1, keepdims=True) + 1e-9)


def _longest_diagonal(hit: np.ndarray) -> int:
    """Longest run of True along any diagonal: the same passage playing on, on both sides."""
    run = np.zeros(hit.shape[1] + 1, dtype=np.int32)
    best = 0
    for row in hit:
        run[1:] = np.where(row, run[:-1] + 1, 0)
        best = max(best, int(run.max()))
    return best


def _chroma(profile: AudioProfile) -> np.ndarray:
    chroma = profile.features[:, -12:]
    return chroma / (chroma.sum(axis=1, keepdims=True) + 1e-9)


def repeated_seconds(profile: AudioProfile, t: float, lo: float, hi: float, chroma: np.ndarray | None = None) -> float:
    """How many seconds of music after `t` (up to `hi`) repeat music before it (from `lo`)."""
    chroma = _chroma(profile) if chroma is None else chroma
    edge = int(CUT_EDGE_S / BLOCK_S)
    cut = int(t / BLOCK_S)
    before = _passages(chroma, int(max(lo, t - REPEAT_REACH_S) / BLOCK_S), cut - edge)
    if not len(before):
        return 0.0
    stop = int(min(hi, t + REPEAT_REACH_S) / BLOCK_S)
    best = 0
    for shift in (0, 1, -1):
        after = _passages(np.roll(chroma, shift, axis=1), cut + edge, stop)
        if len(after):
            best = max(best, _longest_diagonal(before @ after.T >= REPEAT_SIMILARITY))
    return best * PASSAGE_HOP_BLOCKS * BLOCK_S


SILENT_CUT_REPEAT_S = 12.0  # a cut in a real silence needs a longer repeat to be dropped


def same_song_both_sides(profile: AudioProfile, t: float, silent: bool = False, chroma: np.ndarray | None = None) -> bool:
    """True when music after `t` repeats music before it: one song, so no cut belongs there.

    The comparison reaches REPEAT_REACH_S either side whatever other cuts lie in between,
    so one wrong cut can't hide the evidence against another.
    """
    need = SILENT_CUT_REPEAT_S if silent else SAME_SONG_REPEAT_S
    return repeated_seconds(profile, t, 0.0, profile.duration, chroma) >= need


def merge_same_song(profile: AudioProfile, cuts: list[tuple[float, float]],
                    silent: frozenset[float] = frozenset()) -> list[tuple[float, float]]:
    """`cuts` without those that have the same song on both sides. Cuts in `silent` sit in a real silence."""
    chroma = _chroma(profile)
    return [(t, c) for t, c in sorted(cuts) if not same_song_both_sides(profile, t, t in silent, chroma)]


def cuts_inside(profile: AudioProfile, start: float, end: float) -> list[tuple[float, float]]:
    """Where songs change between `start` and `end`, found by listening (number of songs unknown)."""
    edges = [(t["start"], t["confidence"]) for t in tracks_from_profile(profile, "")][1:]
    return [(t, c) for t, c in edges if start + MIN_TRACK_SECONDS <= t <= end - MIN_TRACK_SECONDS]


CHANGE_Z = 3.0              # music changes this clear are candidates (each must pass the same-song test)
REJECTED_REACH_S = 5.0      # a change dropped as "same song" isn't tried again this close by
ONE_SONG_MAX_S = 12 * 60.0  # a video this short with no silence anywhere is one song


def _cuts_at_changes(profile: AudioProfile, cuts: list[tuple[float, float]], duration: float) -> list[tuple[float, float]]:
    """Add cuts at clear music changes, keeping only those with different songs either side.

    Changes are taken strongest first and keep MIN_TRACK_SECONDS apart, so a change inside
    a song can hide a real boundary next to it. Once it is dropped, the stretch is looked
    at again for the next strongest change.
    """
    silent = frozenset(t for t, _ in cuts)
    novelty = novelty_curve(profile.features).copy()
    reach = int(REJECTED_REACH_S / BLOCK_S)
    for _ in range(20):
        candidates = add_strong_changes(cuts, novelty, duration, min_z=CHANGE_Z)
        cuts = merge_same_song(profile, candidates, silent)
        kept = {t for t, _ in cuts}
        dropped = [t for t, _ in candidates if t not in kept]
        if not dropped:
            break
        for t in dropped:
            i = int(t / BLOCK_S)
            novelty[max(0, i - reach):i + reach + 1] = -np.inf
    return cuts


def tracks_from_profile(profile: AudioProfile, source_id: str) -> list[dict[str, Any]]:
    """Songs found from the audio alone.

    Silences between songs and clear music changes are the candidates. Every cut must then
    pass one test: the music on its two sides must not be the same song (see
    `merge_same_song`). A piece is never cut for being long.
    """
    duration = profile.duration
    # Split-second silences first: they are how many jukeboxes separate songs, and they are
    # far deeper than a quiet passage inside a song. Then longer quiet gaps.
    cuts: list[tuple[float, float]] = []
    for t, _ in short_dips(profile, 0, duration, margin=MIN_TRACK_SECONDS):
        if all(abs(t - c) >= MIN_TRACK_SECONDS for c, _ in cuts):
            cuts.append((t, 0.7))
    for t, conf in boundaries_from_silences(silences_from_rms(profile.rms), duration):
        if all(abs(t - c) >= MIN_TRACK_SECONDS for c, _ in cuts) and not _quiet_passage(profile, t):
            cuts.append((t, conf))
    cuts.sort()
    if not cuts and duration <= ONE_SONG_MAX_S:
        return [make_track(title="Track 1", start=0, end=duration, origin="silence", source_id=source_id, confidence=0.8)]
    # Crossfaded songs meet without any silence: look for clear music changes too.
    cuts = _cuts_at_changes(profile, cuts, duration)
    if not cuts:
        return [make_track(title="Track 1", start=0, end=duration, origin="silence", source_id=source_id, confidence=0.5)]
    tracks = []
    edges = [(0.0, 1.0)] + cuts + [(duration, 1.0)]
    for i in range(len(edges) - 1):
        start, start_conf = edges[i]
        end, end_conf = edges[i + 1]
        tracks.append(
            make_track(
                title=f"Track {i + 1}", start=start, end=end, origin="silence",
                source_id=source_id, confidence=min(start_conf, end_conf),
            )
        )
    return tracks


# --- Snapping cuts to the gap between songs -------------------------------------
#
# Timestamps from chapters and descriptions are whole seconds and often a few
# seconds off, so each cut is moved to where one song really ends and the next
# begins. Two cases:
#
# 1. A gap: a stretch of near-silence at least GAP_MIN_S long. Short dips
#    between notes or drum hits (30-80 ms) are not gaps, so they can't trap the cut.
#    The cut goes in the deepest part of the gap.
# 2. No gap (crossfade): the cut goes to the lowest point of the smoothed
#    loudness, which is the middle of the crossfade.
#
# Nearby candidates are preferred, so a cut never jumps to a pause inside a song
# when a real gap is closer to the timestamp.
#
# Timestamps often drift: a tracklist made from an edited video can fall 10 s or
# more behind the audio by its end. Each cut that lands in a gap tells us the
# current drift, and the next cut is searched from its own timestamp to its
# timestamp plus that drift (preferring the latter), so both a drifting list and
# one that is only randomly off are covered.
# When there is still no gap in range, a wider search accepts only a clear gap;
# failing that, the crossfade cut is kept and flagged for review.

SNAP_HOP_S = 0.01          # loudness measured every 10 ms...
SNAP_FRAME_S = 0.03        # ...over 30 ms
GAP_BELOW_DB = 30.0        # a gap is this much quieter than the music around it
GAP_FLOOR_DB = -50.0       # anything below this is silence, however quiet the music
GAP_MIN_S = 0.15
DEEPEST_WITHIN_DB = 3.0    # cut in the part of the gap within 3 dB of its quietest point
SILENCE_FLOOR_DB = -70.0   # below this everything counts as equally silent
CROSSFADE_SMOOTH_S = 0.4
WIDE_SEARCH_S = 15.0       # second, wider search when no gap is within the normal window...
WIDE_GAP_MIN_S = 0.4       # ...which only accepts a clear gap
MAX_DRIFT_S = 30.0
UNSURE_CONFIDENCE = 0.6    # crossfade cut with no gap found: shown as "Check"
MIN_SNAPPED_S = 1.0        # a snapped cut stays at least this far inside the song either side


def _loudness_db(samples: np.ndarray, rate: int) -> tuple[np.ndarray, np.ndarray]:
    """(times, level in dBFS) every SNAP_HOP_S, measured over SNAP_FRAME_S."""
    frame = max(1, int(rate * SNAP_FRAME_S))
    hop = max(1, int(rate * SNAP_HOP_S))
    if len(samples) < frame:
        return np.zeros(0), np.zeros(0)
    n = 1 + (len(samples) - frame) // hop
    squares = np.concatenate([[0.0], np.cumsum(np.square(samples.astype(np.float64)))])
    starts = hop * np.arange(n)
    power = (squares[starts + frame] - squares[starts]) / frame
    times = (starts + frame / 2) / rate
    return times, 10 * np.log10(np.maximum(power, 1e-12))


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """(start, end) index pairs of every run of True values, end exclusive."""
    padded = np.concatenate([[False], mask, [False]])
    changes = np.flatnonzero(padded[1:] != padded[:-1])
    return [(int(a), int(b)) for a, b in changes.reshape(-1, 2)]


def _deepest_middle(level: np.ndarray, a: int, b: int) -> int:
    """Index in the middle of the quietest part of level[a:b].

    Digital silence at the end of a fade and the hiss of a gap are both inaudible,
    so levels below SILENCE_FLOOR_DB count as equal and the cut lands mid-silence.
    """
    gap = np.maximum(level[a:b], SILENCE_FLOOR_DB)
    deep = _runs(gap <= float(gap.min()) + DEEPEST_WITHIN_DB)
    lo, hi = max(deep, key=lambda r: r[1] - r[0])
    return a + (lo + hi - 1) // 2


def find_cut_offset(samples: np.ndarray, rate: int, center: float) -> float:
    """Offset (seconds into `samples`) where one song ends and the next begins."""
    return find_cut(samples, rate, center)[0]


def find_cut(
    samples: np.ndarray, rate: int, center: float, min_gap: float = GAP_MIN_S, allow_crossfade: bool = True
) -> tuple[float, bool]:
    """(offset in seconds, whether it is in a real gap) for the boundary nearest `center`.

    `center` is the rough cut. Without a gap, the crossfade point is returned, or
    `center` itself when `allow_crossfade` is False.
    """
    times, level = _loudness_db(samples, rate)
    if len(times) < 3:
        return center, False
    span = max(center, times[-1] - center, 1e-6)
    music = float(np.percentile(level, 90))
    threshold = max(min(music - GAP_BELOW_DB, -20.0), GAP_FLOOR_DB)
    hop_s = times[1] - times[0]

    gaps = [(a, b) for a, b in _runs(level < threshold) if (b - a) * hop_s >= min_gap]
    if gaps:
        def score(run: tuple[int, int]) -> float:
            a, b = run
            length = min((b - a) * hop_s, 1.0)          # up to 1 s, longer gaps are more convincing
            depth = min(threshold - float(level[a:b].min()), 30.0) / 30.0
            middle = times[(a + b - 1) // 2]
            return length + 0.5 * depth - 1.2 * abs(middle - center) / span
        a, b = max(gaps, key=score)
        return float(times[_deepest_middle(level, a, b)]), True
    if not allow_crossfade:
        return center, False

    # No gap: songs crossfade. Cut at the lowest point of the smoothed loudness.
    k = max(1, int(round(CROSSFADE_SMOOTH_S / hop_s)))
    power = np.convolve(10 ** (level / 10), np.ones(k) / k, mode="same")
    smooth = 10 * np.log10(np.maximum(power, 1e-12))
    smooth[: k // 2] = smooth[len(smooth) - k // 2:] = np.inf  # edges only see half a window
    penalty = 1.5 * np.abs(times - center) / span   # dB: a clearly deeper dip may sit further away
    return float(times[int(np.argmin(smooth + penalty))]), False


def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW, **kwargs)


def _decode_window(path: str, start: float, length: float) -> np.ndarray:
    cmd = [
        get_ffmpeg_path(), "-nostdin", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", path,
        "-ac", "1", "-ar", str(ANALYSIS_RATE), "-f", "s16le", "-",
    ]
    proc = _run(cmd)
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0


async def snap_to_gap(
    path: str, t: float, window: float, duration: float, min_gap: float = GAP_MIN_S,
    allow_crossfade: bool = True, also: float | None = None,
) -> tuple[float, bool]:
    """(cut, found a real gap) for the boundary between songs within ±window seconds of `t`.

    With `also`, the search reaches ±window around it too, still preferring points near `t`.
    """
    if window <= 0 or t <= 0 or t >= duration:
        return t, False
    lo, hi = (t, t) if also is None else (min(t, also), max(t, also))
    start = max(0.0, lo - window)
    length = min(duration, hi + window) - start
    samples = await asyncio.to_thread(_decode_window, path, start, length)
    if samples.size == 0:
        return t, False
    offset, found = find_cut(samples, ANALYSIS_RATE, t - start, min_gap, allow_crossfade)
    return round(start + offset, 3), found


# --- Crossfades: where does the music change? ------------------------------------
#
# Two loud songs crossfading are barely quieter in the middle (about 3 dB), so the
# quietest point near a rough time is often just a soft moment of one song, and an
# early tracklist leaves the song cut off. What does change at a crossfade is the music:
# instruments, key and voice. With no real gap near the time, the cut goes where the
# sound before differs most from the sound after, within CHANGE_REACH_S.

CHANGE_REACH_S = 15.0
CHANGE_WINDOW_S = 6.0      # sound compared over 6 s either side
CHANGE_MIN_Z = 3.0         # a change at least this clear (robust z) moves the cut


def strongest_change(samples: np.ndarray, center: float, reach: float) -> tuple[float, float]:
    """(offset in seconds, strength as a robust z) of the clearest change of music within
    `reach` of `center`. Strength 0 when the window is too short to tell."""
    n = len(samples) // BLOCK
    w = int(round(CHANGE_WINDOW_S / BLOCK_S))
    if n < 2 * w + 3:
        return center, 0.0
    features = np.array([block_features(samples[i * BLOCK:(i + 1) * BLOCK]) for i in range(n)])
    curve = novelty_curve(features, CHANGE_WINDOW_S)
    times = np.arange(n) * BLOCK_S          # curve[i]: blocks before i against blocks from i
    near = (np.abs(times - center) <= reach) & (curve != 0)
    if not near.any():
        return center, 0.0
    # A mild pull towards the rough time: of two equally clear changes, the nearer one.
    score = np.where(near, curve - 0.05 * np.abs(times - center), -np.inf)
    i = int(np.argmax(score))
    return float(times[i]), float(curve[i])


async def find_change(path: str, t: float, duration: float, also: float | None = None) -> tuple[float, float]:
    """(time, strength) of the clearest change of music within CHANGE_REACH_S of `t` (and of `also`)."""
    lo, hi = (t, t) if also is None else (min(t, also), max(t, also))
    start = max(0.0, lo - CHANGE_REACH_S - CHANGE_WINDOW_S)
    length = min(duration, hi + CHANGE_REACH_S + CHANGE_WINDOW_S) - start
    samples = await asyncio.to_thread(_decode_window, path, start, length)
    if samples.size == 0:
        return t, 0.0
    reach = CHANGE_REACH_S + (hi - lo)
    offset, z = strongest_change(samples, t - start, reach)
    return round(start + offset, 3), z


async def refine_boundaries(tracks: list[dict[str, Any]], path: str, duration: float, window: float) -> None:
    """Snap every shared boundary between consecutive tracks, in place.

    Consecutive tracks share one cut point, so there is never a gap or an
    overlap between songs. Drift found at one cut is applied to the next.
    """
    if window <= 0:
        return
    drift = 0.0
    for prev, nxt in zip(tracks, tracks[1:]):
        if abs(prev["end"] - nxt["start"]) > 0.5:
            continue  # not contiguous (user removed a section); leave both edges alone
        stamp = nxt["start"]
        guess = min(max(stamp + drift, 0.0), duration)
        cut, found = await snap_to_gap(path, guess, window, duration, also=stamp)
        if not found:
            wide, found = await snap_to_gap(
                path, guess, max(window, WIDE_SEARCH_S), duration, min_gap=WIDE_GAP_MIN_S, allow_crossfade=False, also=stamp,
            )
            if found:
                cut = wide
            else:
                change, strength = await find_change(path, guess, duration, also=stamp)
                if strength >= CHANGE_MIN_Z:
                    cut = change
        # Never move a cut onto or past the song's other edge: two stamps a few seconds
        # apart would otherwise snap to the same gap and leave a song with no length.
        lo, hi = prev["start"] + MIN_SNAPPED_S, nxt["end"] - MIN_SNAPPED_S
        if found and not lo <= cut <= hi:
            cut, found = stamp, False
        if found:
            drift = max(-MAX_DRIFT_S, min(MAX_DRIFT_S, cut - stamp))
        elif nxt.get("origin") != "manual":
            nxt["confidence"] = min(nxt.get("confidence", 1.0), UNSURE_CONFIDENCE)
        prev["end"] = nxt["start"] = cut


# --- Cuts the audio says are wrong ------------------------------------------------
#
# A cut can land in a real gap and still be the wrong one, and then the song shows
# "Sure". After cutting, each song is checked for the two ways that sounds:
#   - it ends while its music is still loud (cut off before its end);
#   - a clear gap sits a few seconds inside its start or end, with music on the far
#     side: that gap is the real boundary and the song holds a piece of its neighbour.
# Such songs, and any over LONG_SONG_S, are marked Check: the reason is in "check", and
# "check_cut" says which cut it is about ("start", "end", or "" for the whole song).

SUSPECT_EDGE_S = 30.0      # a neighbour's piece is looked for this far inside a song
SUSPECT_EDGE_MIN_S = 1.5   # gaps closer to the cut than this are the cut's own gap
ENDS_LOUD_DB = 10.0        # last half second within this much of the song's level: still playing
# A gap between songs is near silence. Breaths and pauses inside a song dip to about
# -55 dBFS, so they don't count: the gap must be 40 dB under the song and under -60 dBFS.
EDGE_GAP_BELOW_DB = 40.0
EDGE_GAP_CEILING_DB = -60.0
EDGE_GAP_MIN_S = 0.3
LONG_SONG_S = 20 * 60.0
SUSPECT_CONFIDENCE = 0.5


def _quiet_runs(db: np.ndarray, quiet: float, lo: int, hi: int) -> list[tuple[int, int]]:
    """Frame ranges [a, b) inside lo..hi quieter than `quiet` for EDGE_GAP_MIN_S or longer."""
    found, start = [], None
    for i in range(max(lo, 0), min(hi, len(db)) + 1):
        if i < min(hi, len(db)) and db[i] < quiet:
            start = i if start is None else start
        elif start is not None:
            if (i - start) * FRAME_S >= EDGE_GAP_MIN_S:
                found.append((start, i))
            start = None
    return found


def suspect_reason(db: np.ndarray, start: float, end: float, last: bool) -> tuple[str, str]:
    """(why the song from `start` to `end` sounds badly cut, which cut: "start", "end" or "" for
    the whole song), or ("", ""). `db`: loudness per 50 ms frame."""
    a, b = int(start / FRAME_S), min(int(end / FRAME_S), len(db))
    song = db[a:b]
    if len(song) < int(60 / FRAME_S):
        return "", ""
    loud = song[song > -60]
    if not len(loud):
        return "", ""
    level = float(np.median(loud))
    quiet = min(level - EDGE_GAP_BELOW_DB, EDGE_GAP_CEILING_DB)
    if end - start > LONG_SONG_S:
        return f"Over {int(LONG_SONG_S // 60)} minutes: probably more than one song", ""
    if not last and float(np.mean(song[-11:-1])) > level - ENDS_LOUD_DB:
        return "Ends while the music is still loud: it may be cut off", "end"
    reach = int(min(SUSPECT_EDGE_S, (end - start) / 3) / FRAME_S)
    edge = int(SUSPECT_EDGE_MIN_S / FRAME_S)
    for g0, _g1 in _quiet_runs(song, quiet, edge, reach):
        if float(np.mean(song[:g0])) > level - 15:
            return f"Starts with {g0 * FRAME_S:.0f} s of another song before a gap", "start"
    for _g0, g1 in reversed(_quiet_runs(song, quiet, len(song) - reach, len(song) - edge)):
        if float(np.mean(song[g1:])) > level - 15:
            return f"Ends with {(len(song) - g1) * FRAME_S:.0f} s of another song after a gap", "end"
    return "", ""


def flag_suspect_cuts(tracks: list[dict[str, Any]], profile: AudioProfile) -> None:
    """Mark Check, with a reason in track["check"], songs that would show Sure but sound badly cut."""
    if len(tracks) < 2 or not len(profile.rms):
        return
    db = 20 * np.log10(np.maximum(profile.rms, 1e-9))
    for i, t in enumerate(tracks):
        if t["origin"] in ("playlist", "single", "manual") or t.get("confidence", 1.0) < 0.7:
            continue
        reason, cut = suspect_reason(db, t["start"], t["end"], last=i == len(tracks) - 1)
        if reason:
            t["confidence"] = SUSPECT_CONFIDENCE
            t["check"] = reason
            t["check_cut"] = cut
