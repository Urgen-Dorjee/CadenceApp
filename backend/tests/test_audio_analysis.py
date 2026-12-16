import numpy as np

from services.audio_analysis import (
    add_strong_changes,
    boundaries_from_silences,
    cuts_in_range,
    cuts_inside,
    find_cut_offset,
    novelty_curve,
    same_song_both_sides,
    silences_from_rms,
    tracks_from_profile,
)
from services.audio_profile import BLOCK_S, FRAME_S, RATE, AudioProfile, profile_from_samples, downsample_peaks


def test_silences_from_rms_finds_quiet_runs():
    rms = np.full(200, 0.3)       # 10 s of loud audio at 50 ms frames
    rms[40:60] = 0.001            # 1.0 s gap at 2.0-3.0 s
    rms[100:104] = 0.001          # 0.2 s blip: too short
    assert silences_from_rms(rms) == [(2.0, 3.0)]


def test_boundaries_prefer_long_gaps_and_respect_min_length():
    silences = [
        (200.0, 202.0),  # real gap between songs
        (230.0, 230.5),  # quiet bridge 30 s later: would make a too-short song
        (420.0, 421.0),  # second real gap
        (10.0, 12.0),    # intro silence: too close to the start
    ]
    cuts = boundaries_from_silences(silences, duration=650, min_track=90)
    assert [round(t, 2) for t, _ in cuts] == [201.0, 420.5]
    assert cuts[0][1] > cuts[1][1]  # the longer gap is more confident


def _step_features(change_blocks: list[int], n: int, seed: int = 0) -> np.ndarray:
    """Noisy features where each "new song" shifts a different group of 6 features."""
    rng = np.random.default_rng(seed)
    feats = rng.normal(0, 0.2, (n, 36))
    for i, b in enumerate(change_blocks):
        dims = slice((i * 6) % 36, (i * 6) % 36 + 6)
        feats[b:, dims] += 1.0 if i % 2 == 0 else -1.0
    return feats


def test_novelty_peaks_at_a_change_in_sound():
    feats = _step_features([400], n=800)
    curve = novelty_curve(feats)
    assert abs(int(np.argmax(curve)) - 400) <= 2
    assert curve.max() > 4


def test_strong_changes_become_cuts_with_low_confidence():
    n = 1200  # 600 s
    curve = novelty_curve(_step_features([300, 700], n=n))  # changes at 150 s and 350 s
    cuts = add_strong_changes([], curve, duration=n * BLOCK_S)
    assert [abs(t - expected) <= 1 for (t, _), expected in zip(cuts, [150, 350])] == [True, True]
    assert len(cuts) == 2
    assert all(c < 0.7 for _, c in cuts)


def test_strong_changes_respect_existing_silence_cuts():
    n = 1200
    curve = novelty_curve(_step_features([300], n=n))
    cuts = add_strong_changes([(160.0, 0.85)], curve, duration=n * BLOCK_S)
    assert cuts == [(160.0, 0.85)]  # the change at 150 s is within 90 s of a real gap


def test_profile_finds_gaps_and_crossfades_in_synthetic_audio():
    """Song 1 -> 1.5 s silence -> song 2 crossfading straight into song 3."""
    t = lambda s: np.arange(int(s * RATE)) / RATE
    rng = np.random.default_rng(1)
    s1 = 0.3 * np.sin(2 * np.pi * 220 * t(140))
    gap = np.zeros(int(1.5 * RATE))
    s2 = 0.3 * np.sin(2 * np.pi * 523 * t(150))
    s3 = 0.3 * np.sin(2 * np.pi * 1245 * t(150)) + 0.05 * rng.normal(size=int(150 * RATE))
    fade = np.linspace(0, 1, 3 * RATE)
    s2[-len(fade):] *= 1 - fade
    s3[:len(fade)] *= fade
    overlap = s2[-len(fade):] + s3[:len(fade)]
    audio = np.concatenate([s1, gap, s2[:-len(fade)], overlap, s3[len(fade):]]).astype(np.float32)

    profile = profile_from_samples(audio)
    tracks = tracks_from_profile(profile, "src")
    starts = [tr["start"] for tr in tracks]
    assert len(tracks) == 3
    assert abs(starts[1] - 140.75) < 0.5           # silence gap, confident
    assert abs(starts[2] - (141.5 + 148.5)) < 4    # crossfade, flagged
    assert tracks[1]["confidence"] < 0.7 or tracks[2]["confidence"] < 0.7


def test_downsample_peaks_is_bounded_and_normalised():
    peaks = downsample_peaks(np.abs(np.sin(np.linspace(0, 50, 10000))), 500)
    assert len(peaks) == 500
    assert max(peaks) == 1.0 and min(peaks) >= 0


def _music(seconds: float, rate: int = 8000, seed: int = 0) -> np.ndarray:
    """Noisy "music" with a 40 ms near-silence between notes every 0.4 s."""
    rng = np.random.default_rng(seed)
    x = rng.normal(0, 0.3, int(seconds * rate)).astype(np.float32)
    for t in np.arange(0.2, seconds, 0.4):
        x[int(t * rate):int((t + 0.04) * rate)] *= 0.001
    return x


def test_cut_lands_in_the_gap():
    rate = 8000
    samples = _music(4)
    samples[int(2.6 * rate):int(2.8 * rate)] = 0.0  # gap 0.6 s after the rough cut at 2.0 s
    offset = find_cut_offset(samples, rate, center=2.0)
    assert 2.6 <= offset <= 2.8


def test_dips_between_notes_do_not_trap_the_cut():
    """The old snapper picked the quietest 20 ms, which is often a dip inside a song."""
    rate = 8000
    samples = _music(10)
    samples[int(8.0 * rate):int(8.3 * rate)] = 0.0  # real gap 3 s after the timestamp
    offset = find_cut_offset(samples, rate, center=5.0)
    assert 8.0 <= offset <= 8.3


def test_cut_prefers_the_gap_nearest_the_timestamp():
    rate = 8000
    samples = _music(10)
    samples[int(1.0 * rate):int(1.3 * rate)] = 0.0   # pause far from the timestamp
    samples[int(5.4 * rate):int(5.7 * rate)] = 0.0   # gap next to it
    assert 5.4 <= find_cut_offset(samples, rate, center=5.0) <= 5.7


def test_cut_goes_mid_silence_not_to_the_end_of_a_fade():
    """Digital silence at the end of a fade and gap hiss are equally inaudible."""
    rate = 8000
    rng = np.random.default_rng(1)
    samples = _music(6)
    samples[int(2.0 * rate):int(3.0 * rate)] *= np.linspace(1, 0, rate) ** 2  # fade-out to exact zero
    samples[int(3.0 * rate):int(4.0 * rate)] = rng.normal(0, 1e-4, rate)      # 1 s gap with hiss
    offset = find_cut_offset(samples, rate, center=3.0)
    assert 3.0 <= offset <= 4.0


def test_crossfade_cuts_at_the_loudness_valley():
    rate = 8000
    rng = np.random.default_rng(2)
    n = 10 * rate
    t = np.arange(n) / rate
    gain = np.clip(np.abs(t - 6.0) / 1.5, 0.15, 1.0)  # songs crossfade around 6 s, never silent
    samples = (rng.normal(0, 0.3, n) * gain).astype(np.float32)
    assert abs(find_cut_offset(samples, rate, center=4.5) - 6.0) < 0.4


def test_cut_stays_put_in_silence():
    samples = np.zeros(8000 * 2, dtype=np.float32)
    assert abs(find_cut_offset(samples, 8000, center=1.0) - 1.0) < 0.05


def test_refine_tracks_drift_and_flags_cuts_without_a_gap(monkeypatch):
    import asyncio

    from services import audio_analysis
    from services.tracklist import make_track

    calls = []

    async def fake_snap(path, t, window, duration, min_gap=0.15, allow_crossfade=True, also=None):
        calls.append(round(t, 2))
        if t < 150:
            return 104.0, True        # first cut: real gap 4 s after its timestamp
        return t + 0.5, False         # second cut: no gap anywhere

    monkeypatch.setattr(audio_analysis, "snap_to_gap", fake_snap)
    tracks = [
        make_track(title="A", start=0, end=100, origin="chapters", source_id="s"),
        make_track(title="B", start=100, end=200, origin="chapters", source_id="s"),
        make_track(title="C", start=200, end=300, origin="chapters", source_id="s"),
    ]
    asyncio.run(audio_analysis.refine_boundaries(tracks, "x", 300, 5.0))
    assert calls[0] == 100.0
    assert calls[1] == 204.0            # searched at its timestamp plus the 4 s drift
    assert tracks[1]["confidence"] == 0.95
    assert tracks[2]["confidence"] == 0.6  # no gap: shown as "Check"
    assert tracks[1]["end"] == tracks[2]["start"] == 204.5


def _profile_with_dips(duration: float, dips: list[float]) -> AudioProfile:
    rms = np.full(int(duration / FRAME_S), 0.25)
    for t in dips:
        rms[int(t / FRAME_S):int(t / FRAME_S) + 4] = 1e-5   # 0.2 s of silence between songs
    return AudioProfile(duration=duration, rms=rms, peak=rms, features=np.zeros((int(duration / BLOCK_S), 4)))


def test_known_number_of_songs_is_found_at_brief_silences():
    profile = _profile_with_dips(2000, [300, 610, 905, 1210, 1530])
    cuts = cuts_in_range(profile, 0, 2000, 5)
    assert [round(t) for t, _ in cuts] == [300, 610, 905, 1210, 1530]
    assert all(conf >= 0.7 for _, conf in cuts)


def test_extra_silences_are_left_out_by_song_length():
    # 400 is a pause 100 s into a song; the other dips are ~5 minutes apart.
    profile = _profile_with_dips(1800, [300, 400, 600, 900, 1200, 1500])
    cuts = cuts_in_range(profile, 0, 1800, 5)
    assert [round(t) for t, _ in cuts] == [300, 600, 900, 1200, 1500]


def test_short_songs_from_brief_silences_are_flagged():
    profile = _profile_with_dips(1200, [300, 400, 800])
    cuts = cuts_in_range(profile, 0, 1200, 3)
    assert [round(t) for t, _ in cuts] == [300, 400, 800]
    assert [conf for _, conf in cuts] == [0.5, 0.5, 0.75]


def test_listening_finds_songs_at_brief_silences():
    # A jukebox with only 0.2 s of silence between songs, every ~5 minutes.
    profile = _profile_with_dips(1800, [300, 610, 905, 1210, 1530])
    tracks = tracks_from_profile(profile, "s")
    assert [round(t["start"]) for t in tracks] == [0, 300, 610, 905, 1210, 1530]


def test_cuts_inside_a_range_come_from_listening():
    profile = _profile_with_dips(1800, [300, 610, 905, 1210, 1530])
    assert [round(t) for t, _ in cuts_inside(profile, 600, 1800)] == [905, 1210, 1530]


def test_tracklist_songs_too_long_to_be_one_song_are_split_by_listening():
    from services import pipeline
    from services.tracklist import make_track

    profile = _profile_with_dips(1800, [300, 610, 905, 1210, 1530])
    # The description timed only the first two songs.
    timed = [make_track(title="A", start=0, end=300, origin="description", source_id="s"),
             make_track(title="B", start=300, end=1800, origin="description", source_id="s")]
    tracks = pipeline._split_long_tracks(timed, profile, "s")
    assert [round(t["start"]) for t in tracks] == [0, 300, 610, 905, 1210, 1530]
    assert [t["title"] for t in tracks[:2]] == ["A", "B"]
    assert all(t["confidence"] < 0.7 for t in tracks[2:])   # new songs are marked Check


def test_long_songs_from_chapters_or_a_full_list_are_never_split():
    from services import pipeline
    from services.tracklist import make_track

    # A 10.8-minute song with a silence in the middle, between 5-minute songs.
    profile = _profile_with_dips(1500, [300, 600, 950, 1250])
    for origin in ("chapters", "description"):
        tracks = [make_track(title=n, start=a, end=b, origin=origin, source_id="s")
                  for n, a, b in [("A", 0, 300), ("Long", 300, 950), ("B", 950, 1250), ("C", 1250, 1500)]]
        assert [t["title"] for t in pipeline._split_long_tracks(tracks, profile, "s")] == ["A", "Long", "B", "C"]


def test_listening_keeps_a_long_song_whole_between_clear_gaps():
    # Songs of ~5 minutes with gaps, and one 9.5-minute song (no gap inside it).
    edges = [300, 600, 900, 1470, 1770, 2070]
    profile = _profile_with_dips(2370, edges)
    profile.features[:] = np.random.default_rng(1).normal(size=profile.features.shape)
    starts = [round(t["start"]) for t in tracks_from_profile(profile, "s")]
    assert starts == [0] + edges


# --- Songs with structure: verses, a chorus that comes back, instrumental breaks ---

_NOTES = {"C": 0, "C#": 1, "D": 2, "D#": 3, "E": 4, "F": 5, "F#": 6, "G": 7, "G#": 8, "A": 9, "A#": 10, "B": 11}


def _chord(name: str, seconds: float, rng: np.random.Generator, bright: bool = False) -> np.ndarray:
    """A major or minor ("m") triad with harmonics, plus a hi-hat-like hiss when `bright`."""
    root = _NOTES[name.rstrip("m")]
    steps = (0, 3, 7) if name.endswith("m") else (0, 4, 7)
    t = np.arange(int(seconds * RATE)) / RATE
    x = np.zeros_like(t)
    for step in steps:
        f = 220 * 2 ** ((root + step) / 12)
        x += sum(np.sin(2 * np.pi * f * k * t) / k for k in (1, 2, 3))
    x = 0.08 * x + (0.12 if bright else 0.02) * rng.normal(size=len(t))
    return x.astype(np.float32)


def _structured_song(sections: str, parts: dict[str, list[str]], seed: int, chord_s: float = 4.0) -> np.ndarray:
    """Sections like "VCIVC": each letter plays its chord progression; "I" is a bright break."""
    rng = np.random.default_rng(seed)
    return np.concatenate([_chord(c, chord_s, rng, bright=s == "I") for s in sections for c in parts[s] * 2])


_SONG_A = {"V": ["C", "Am", "F", "G"], "C": ["F", "G", "C", "Em"], "I": ["Dm", "E", "Dm", "E"]}
_SONG_B = {"V": ["F#", "D#m", "B", "C#"], "C": ["G#m", "F#", "C#", "B"], "I": ["A#m", "G#", "A#m", "G#"]}


def test_a_returning_chorus_means_one_song_and_different_songs_do_not_repeat():
    a = _structured_song("VCIVC", _SONG_A, seed=1)          # 160 s, sharp change at the break
    b = _structured_song("VCVC", _SONG_B, seed=2)
    one = profile_from_samples(a)
    assert same_song_both_sides(one, 64.0)                   # the break: chorus before and after
    two = profile_from_samples(np.concatenate([a, b]))
    assert not same_song_both_sides(two, len(a) / RATE)


def test_a_long_song_with_sharp_changes_is_kept_whole_between_other_songs():
    """8.5 minutes, louder bright breaks between choruses: the old splitter cut it for its length."""
    gap = np.zeros(int(1.5 * RATE), np.float32)
    first = _structured_song("VCVC", _SONG_B, seed=3)                  # 128 s
    long_song = _structured_song("VCIVCIVCIVCIVCC", _SONG_A, seed=4)   # 480 s
    last = _structured_song("VCVC", _SONG_B, seed=5)
    audio = np.concatenate([first, gap, long_song, gap, last])
    starts = [t["start"] for t in tracks_from_profile(profile_from_samples(audio), "s")]
    assert len(starts) == 3
    assert abs(starts[1] - 128.75) < 1 and abs(starts[2] - (128 + 1.5 + 480 + 0.75)) < 1


def test_a_short_video_without_any_silence_is_one_song():
    song = _structured_song("VCIVCIVC", _SONG_A, seed=6)                # 256 s with sharp breaks
    tracks = tracks_from_profile(profile_from_samples(song), "s")
    assert len(tracks) == 1 and tracks[0]["confidence"] >= 0.7


def test_snapping_never_moves_a_cut_past_the_next_one(monkeypatch):
    """Two stamps 10 s apart used to snap to the same gap and leave a song of 0 s."""
    import asyncio

    from services import audio_analysis
    from services.tracklist import make_track

    async def fake_snap(path, t, window, duration, min_gap=0.15, allow_crossfade=True, also=None):
        return 211.5, True  # the one clear gap, past the second stamp

    monkeypatch.setattr(audio_analysis, "snap_to_gap", fake_snap)
    tracks = [
        make_track(title="A", start=0, end=200, origin="chapters", source_id="s"),
        make_track(title="B", start=200, end=210, origin="chapters", source_id="s"),
        make_track(title="C", start=210, end=400, origin="chapters", source_id="s"),
    ]
    asyncio.run(audio_analysis.refine_boundaries(tracks, "x", 400, 5.0))
    assert all(t["end"] > t["start"] for t in tracks)


def _song(freqs, seconds, rng):
    t = np.arange(int(seconds * RATE)) / RATE
    tone = sum(np.sin(2 * np.pi * f * t) for f in freqs) / len(freqs)
    beat = 0.6 + 0.4 * (np.sin(2 * np.pi * 2 * t) > 0)       # a pulse, so loudness moves inside the song
    return (0.3 * tone * beat + 0.02 * rng.standard_normal(len(t))).astype(np.float32)


def test_crossfade_cut_goes_where_the_music_changes():
    """An early tracklist time and no gap: the cut moves to the crossfade, not a soft moment nearby."""
    from services.audio_analysis import strongest_change

    rng = np.random.default_rng(0)
    a, b = _song([220, 277, 330], 64, rng), _song([392, 494, 587, 784], 60, rng)
    k = 4 * RATE                                             # 4 s crossfade, centred on 62 s
    ramp = np.linspace(0, 1, k, dtype=np.float32)
    audio = np.concatenate([a[:-k], a[-k:] * (1 - ramp) + b[:k] * ramp, b[k:]])
    at, strength = strongest_change(audio, center=52.0, reach=15.0)   # the list says 52 s: 10 s early
    assert abs(at - 62.0) <= 1.5
    assert strength >= 3.0


def test_music_change_needs_enough_audio():
    from services.audio_analysis import strongest_change

    assert strongest_change(np.zeros(5 * RATE, np.float32), 2.0, 15.0) == (2.0, 0.0)


def _profile_from_levels(levels_db_per_second):
    """A profile whose loudness follows one value per second (dBFS)."""
    per = int(1 / FRAME_S)
    rms = np.repeat(10 ** (np.array(levels_db_per_second, dtype=float) / 20), per)
    return AudioProfile(duration=len(levels_db_per_second), rms=rms, peak=rms, features=np.zeros((1, 36)))


def _track(start, end, confidence=0.95):
    from services.tracklist import make_track
    return make_track(title="x", start=start, end=end, origin="description", source_id="s", confidence=confidence)


def test_song_cut_off_while_loud_is_marked_check():
    from services.audio_analysis import flag_suspect_cuts

    # Two songs at -20 dB with a real gap at 200 s; the list cut the first one at 150 s.
    levels = [-20.0] * 200 + [-90.0] * 2 + [-20.0] * 198
    tracks = [_track(0, 150), _track(150, 400)]
    flag_suspect_cuts(tracks, _profile_from_levels(levels))
    assert tracks[0]["confidence"] < 0.7 and tracks[0]["check_cut"] == "end"
    assert "still loud" in tracks[0]["check"]


def test_piece_of_the_neighbour_is_marked_check():
    from services.audio_analysis import flag_suspect_cuts

    # The cut is 8 s early: song 2 starts with 8 s of song 1, then the real gap.
    levels = [-20.0] * 190 + [-90.0] * 2 + [-20.0] * 208 + [-90.0] * 2
    tracks = [_track(0, 182), _track(182, 402)]
    tracks[0]["end"] = 182
    flag_suspect_cuts(tracks, _profile_from_levels(levels))
    assert tracks[1]["check_cut"] == "start" and "another song" in tracks[1]["check"]


def test_breaths_inside_a_song_are_not_gaps():
    from services.audio_analysis import flag_suspect_cuts

    # Cut in a real gap; the song dips to -55 dB every 7 s (phrasing), which is no gap.
    song = []
    for i in range(200):
        song.append(-55.0 if i % 7 == 6 else -22.0)
    levels = [-22.0] * 120 + [-90.0] * 2 + song + [-90.0] * 2
    tracks = [_track(0, 121), _track(121, 324)]
    flag_suspect_cuts(tracks, _profile_from_levels(levels))
    assert all(t["confidence"] > 0.7 and "check" not in t for t in tracks)


def test_songs_already_in_doubt_keep_their_reason():
    from services.audio_analysis import flag_suspect_cuts

    levels = [-20.0] * 400
    tracks = [_track(0, 150, confidence=0.6), _track(150, 400)]
    flag_suspect_cuts(tracks, _profile_from_levels(levels))
    assert "check" not in tracks[0]   # already shows Check; its own reason stays
