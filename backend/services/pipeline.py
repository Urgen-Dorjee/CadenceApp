"""Runs a job through its stages and keeps the database and UI in sync.

analyze: resolve -> download -> find tracklist -> snap cuts  => status "review"
export:  cut + encode + tag each approved song               => status "completed"
video:   download the whole video (or course)                 => status "completed"
"""

import asyncio
import logging
import os
import re
import shutil
import threading
import time
from typing import Any
from collections.abc import Callable

from config import load_preferences, settings
from core.db import get_store
from core.websocket_manager import manager as ws
from services import (
    audio_analysis, audio_profile, cover, credits, exporter, identify, library, local_media, loudness, lyrics, name_cleanup,
    playlist,
    song_index,
    tracklist, video, youtube,
)

log = logging.getLogger(__name__)

class _Slots:
    """At most `limit()` holders at once; the limit is read each time, so a new setting
    applies to splits waiting to start."""

    def __init__(self, limit: Callable[[], int]):
        self._limit = limit
        self._busy = 0
        self._changed = asyncio.Condition()

    async def __aenter__(self) -> None:
        async with self._changed:
            await self._changed.wait_for(lambda: self._busy < max(1, self._limit()))
            self._busy += 1

    async def __aexit__(self, *exc: object) -> None:
        async with self._changed:
            self._busy -= 1
            self._changed.notify_all()

    async def limit_changed(self) -> None:
        async with self._changed:
            self._changed.notify_all()


_analyze_slots = _Slots(lambda: load_preferences().parallel_splits)
_export_slots = asyncio.Semaphore(1)
_cancel_flags: dict[str, threading.Event] = {}
_running: dict[str, asyncio.Task] = {}
_pause_requested: set[str] = set()


def job_dir(job_id: str) -> str:
    return os.path.join(settings.work_dir, job_id)


async def _update(job_id: str, **fields: Any) -> dict[str, Any] | None:
    job = get_store().update(job_id, **fields)
    if job:
        await ws.send_job(job)
    return job


def _cancelled(job_id: str) -> bool:
    flag = _cancel_flags.get(job_id)
    return bool(flag and flag.is_set())


def _check_cancel(job_id: str) -> None:
    if _cancelled(job_id):
        raise youtube.Cancelled()


def _start(job_id: str, coro) -> None:
    _cancel_flags[job_id] = threading.Event()
    task = asyncio.create_task(coro)
    _running[job_id] = task
    task.add_done_callback(lambda _t: _running.pop(job_id, None))


def is_running(job_id: str) -> bool:
    return job_id in _running


async def analyze_limit_changed() -> None:
    """Let waiting splits start if "splits at a time" was raised."""
    try:
        await _analyze_slots.limit_changed()
    except RuntimeError:
        pass  # no split has waited yet (the condition isn't tied to this event loop)


def start_analysis(job_id: str) -> None:
    _start(job_id, _analyze(job_id))


def start_export(job_id: str, replace_previous: bool = False) -> None:
    _start(job_id, _export(job_id, replace_previous))


def start_video(job_id: str) -> None:
    _start(job_id, _video(job_id))


def pause(job_id: str) -> bool:
    """Stop a video download but keep what has arrived, so Resume carries on from there."""
    flag = _cancel_flags.get(job_id)
    if flag and job_id in _running:
        _pause_requested.add(job_id)
        flag.set()
        return True
    return False


def cancel(job_id: str) -> bool:
    flag = _cancel_flags.get(job_id)
    if flag and job_id in _running:
        flag.set()
        return True
    return False


async def remove_downloads(job_id: str, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Delete downloaded source audio but keep thumbnails and waveforms. Returns updated sources.

    The user's own files (local sources) are never touched.
    """
    updated = []
    for source in sources:
        if source.get("local"):
            updated.append(source)
            continue
        path = source.get("path")
        if path and os.path.isfile(path):
            await asyncio.to_thread(os.remove, path)
        updated.append({**source, "path": ""})
    return updated


async def delete_work_files(job_id: str) -> None:
    await asyncio.to_thread(shutil.rmtree, job_dir(job_id), True)


class _Progress:
    """Throttles progress pushes coming from yt-dlp's download thread."""

    def __init__(self, job_id: str, loop: asyncio.AbstractEventLoop, base: float, span: float, label: str):
        self.job_id, self.loop, self.base, self.span, self.label = job_id, loop, base, span, label
        self._last = (0.0, -1.0)

    def __call__(self, fraction: float) -> None:
        now, pct = time.monotonic(), self.base + self.span * fraction
        if pct - self._last[1] < 1 and now - self._last[0] < 0.5 and fraction < 1:
            return
        self._last = (now, pct)
        asyncio.run_coroutine_threadsafe(
            _update(self.job_id, progress=round(pct, 1), message=f"{self.label} {fraction * 100:.0f}%"), self.loop
        )


async def _analyze(job_id: str) -> None:
    store = get_store()
    job = store.get(job_id)
    if not job:
        return
    loop = asyncio.get_running_loop()
    out_dir = job_dir(job_id)
    try:
        async with _analyze_slots:
            if is_local(job["url"]):
                await _analyze_local(job_id, job["url"], out_dir, loop)
                return
            await _update(job_id, status="resolving", progress=2, message="Reading video details", error=None)
            info = await youtube.resolve(job["url"])
            _check_cancel(job_id)

            if info.get("_type") == "playlist":
                await _analyze_playlist(job_id, info, out_dir, loop)
            else:
                await _analyze_video(job_id, info, out_dir, loop)
    except youtube.Cancelled:
        await _update(job_id, status="cancelled", message="Cancelled", progress=0)
    except Exception as e:  # noqa: BLE001 - shown to the user, full trace in the log
        log.exception("Analysis failed for job %s", job_id)
        await _update(job_id, status="failed", error=friendly_error(e), message="")


def is_local(url: str) -> bool:
    """Jobs for a file on this computer store its full path where a link would be."""
    return os.path.isabs(url) and not url.lower().startswith(("http://", "https://"))


async def _analyze_local(job_id: str, path: str, out_dir: str, loop: asyncio.AbstractEventLoop) -> None:
    if not os.path.isfile(path):
        raise local_media.LocalFileError("The file is no longer there. It may have been moved, renamed or deleted.")
    await _update(job_id, status="analyzing", progress=2, message="Reading the file", error=None)
    info = await asyncio.to_thread(local_media.probe, path)
    duration = info["duration"]
    sid = local_media.source_id(path)
    title = os.path.splitext(os.path.basename(path))[0]
    await _update(job_id, title=title, progress=4)
    source = {
        "id": sid, "title": title, "url": "", "duration": duration, "path": path, "local": True, "preview_path": "",
        "thumbnail": await asyncio.to_thread(local_media.extract_cover, path, out_dir, info),
        "uploader": info["artist"], "description": info["comment"],
    }

    # Songs from a .cue sheet next to the file, else from chapters inside it.
    tracks: list[dict[str, Any]] = []
    hint = {"artist": info["artist"], "album": info["album"], "year": info["year"]}
    cue = local_media.find_cue(path)
    if cue:
        try:
            parsed = tracklist.parse_pasted(await asyncio.to_thread(local_media.read_text, cue), duration)
            tracks = tracklist.tracks_from_pasted(parsed, duration, sid, origin="cue")
            hint = {k: parsed[k] or hint[k] for k in hint}
        except (OSError, tracklist.TracklistError) as e:
            log.warning("Ignoring cue sheet %s: %s", cue, e)
    if not tracks:
        tracks = tracklist.tracks_from_chapters(info["chapters"], duration, sid)
    _check_cancel(job_id)

    base = 5.0
    if local_media.needs_preview(path):
        await _update(job_id, progress=base, message="Preparing audio for playback")
        try:
            source["preview_path"] = await asyncio.to_thread(
                local_media.make_preview, path, out_dir, duration,
                _Progress(job_id, loop, base, 30, "Preparing audio for playback"), lambda: _cancelled(job_id),
            )
        except InterruptedError as e:
            raise youtube.Cancelled() from e
        base = 35.0
    await _find_songs(job_id, loop, out_dir, source, tracks, title, info["artist"], base, hint)


async def _analyze_video(job_id: str, info: dict[str, Any], out_dir: str, loop: asyncio.AbstractEventLoop) -> None:
    url = info.get("webpage_url") or get_store().get(job_id)["url"]
    title = info.get("title") or "Untitled"
    await _update(job_id, title=title, progress=5, message="Looking for a tracklist")

    tracks = tracklist.tracks_from_metadata(info, info["id"])
    if not tracks:
        await _update(job_id, message="Checking comments for a tracklist")
        info["comments"] = await youtube.fetch_comments(url)
        tracks = tracklist.tracks_from_metadata(info, info["id"])
    _check_cancel(job_id)

    await _update(job_id, status="downloading", progress=8, message="Downloading audio")
    downloaded = await youtube.download_audio(
        url, out_dir, _Progress(job_id, loop, 8, 72, "Downloading audio"), lambda: _cancelled(job_id)
    )
    _check_cancel(job_id)
    audio_path = downloaded["_audio_path"]
    duration = float(downloaded.get("duration") or info.get("duration") or 0)
    source = {
        "id": info["id"], "title": title, "url": url, "duration": duration,
        "path": audio_path, "thumbnail": downloaded.get("_thumbnail_path"),
        "uploader": info.get("uploader") or info.get("channel") or "",
        "description": info.get("description") or "",
    }

    # The singer from the description's credits, never a fan channel's name.
    found = credits.parse_credits(source["description"])
    singer = credits.singer_for(info)
    year = found["year"]
    hint = {
        # A collection gets an album singer only when the credits name one.
        "artist": singer if len(found["singers"]) <= 1 else "",
        "year": year, "song": found["song"], "film": found["album"],
    }
    untimed = tracklist.untimed_songs(source["description"], tracks)
    if len(tracklist.listed_films(source["description"])) > 1:
        hint["mixed_films"] = "1"
    await _find_songs(job_id, loop, out_dir, source, tracks, title, singer, 80.0, hint, untimed)


async def _find_songs(
    job_id: str, loop: asyncio.AbstractEventLoop, out_dir: str, source: dict[str, Any], tracks: list[dict[str, Any]],
    title: str, uploader: str, base: float, hint: dict[str, str] | None = None,
    untimed: list[dict[str, str]] | None = None,
) -> None:
    """Shared by videos and local files: read the waveform, find or refine the songs, name them, then review.

    `tracks` is the tracklist found so far ([] to listen for the songs). `base` is
    where progress stands. `hint` holds album details from tags or a cue sheet.
    `untimed` are songs a description lists, without times, after its last timed song:
    they are found in the audio after that song's start.
    """
    prefs = load_preferences()
    sid, audio_path, duration = source["id"], source["path"], source["duration"]
    await _update(job_id, status="analyzing", progress=base, message="Reading the waveform")
    try:
        profile = await asyncio.to_thread(
            audio_profile.build_profile, audio_path, duration,
            _Progress(job_id, loop, base, max(1.0, 92 - base), "Reading the waveform"), lambda: _cancelled(job_id),
        )
    except InterruptedError as e:
        raise youtube.Cancelled() from e
    audio_profile.save_peaks(out_dir, sid, profile)
    duration = duration or profile.duration
    source["duration"] = duration

    if not tracks:
        await _update(job_id, progress=93, message="No tracklist found. Listening for where songs change")
        tracks = audio_analysis.tracks_from_profile(profile, sid)
    else:
        await _update(job_id, progress=93, message="Fine-tuning cut points")
    if tracks:
        tracks[-1]["end"] = min(tracks[-1]["end"], duration) or duration
    if tracks and untimed:
        last = tracks[-1]
        cuts = audio_analysis.cuts_in_range(profile, last["start"], last["end"], len(untimed))
        if cuts:
            end, last["end"] = last["end"], cuts[0][0]
            for i, (song, (at, conf)) in enumerate(zip(untimed, cuts)):
                until = cuts[i + 1][0] if i + 1 < len(cuts) else end
                tracks.append(tracklist.make_track(
                    title=song["title"], artist=song["singer"], start=at, end=until,
                    origin="description", source_id=sid, confidence=conf,
                ))
    if tracks and tracks[0]["origin"] != "silence":
        tracks = _split_long_tracks(tracks, profile, sid)
    await audio_analysis.refine_boundaries(tracks, audio_path, duration, prefs.snap_window_s)
    tracklist.flag_short_tracks(tracks)
    audio_analysis.flag_suspect_cuts(tracks, profile)
    _check_cancel(job_id)

    key = identify.api_key(prefs.acoustid_key)
    if prefs.identify_songs and key and any(identify.needs_name(t) for t in tracks):
        async def progress(i: int, total: int) -> None:
            await _update(job_id, progress=96, message=f"Identifying songs {i + 1} of {total}")
        try:
            await identify.identify_tracks(tracks, {sid: source}, key, on_progress=progress)
        except identify.IdentifyError as e:
            log.warning("Song identification skipped: %s", e)
        tracks = identify.merge_same_recordings(tracks)

    collection = tracklist.classify_collection(title, len(tracks), uploader)
    if hint and hint.get("mixed_films") and collection["type"] == "album":
        # Songs from many films: a collection, not one film's album.
        collection.update(type="collection", album="", confidence=0.6)
    if hint and hint.get("album") and len(tracks) > 1:
        collection.update(type="album", name=hint["album"], album=hint["album"], confidence=0.8)
    if hint and hint.get("artist") and not collection.get("artist"):
        collection["artist"] = hint["artist"]
    if hint and hint.get("year") and not collection.get("year"):
        collection["year"] = hint["year"]
    if collection["type"] == "single" and tracks:
        tracks[0]["title"] = (hint or {}).get("song") or tracklist.clean_title(title)
        if hint and hint.get("film") and not collection.get("album"):
            collection["album"] = hint["film"]

    if prefs.tidy_names and prefs.anthropic_api_key:
        await _update(job_id, progress=98, message="Tidying names with Claude")
        try:
            suggestion = await name_cleanup.suggest_names(
                prefs.anthropic_api_key, {"title": title, "sources": [source]}, tracks
            )
            tracks, collection = name_cleanup.apply_suggestions(tracks, collection, suggestion)
        except name_cleanup.NameCleanupError as e:
            log.warning("Name tidying skipped: %s", e)
    await _update(
        job_id, status="review", progress=100, sources=[source], tracks=tracks, collection=collection,
        thumbnail=source["thumbnail"], message=_review_message(tracks),
    )


PROGRESS_EVERY_S = 0.5


async def _video(job_id: str) -> None:
    """Download a whole video, or every video of a playlist or course, into the video folder."""
    store = get_store()
    job = store.get(job_id)
    if not job:
        return
    loop = asyncio.get_running_loop()
    prefs = load_preferences()
    url, options = job["url"], job["options"]
    playlist = youtube.link_kind(url) != "video"

    def stop() -> str:
        if not _cancelled(job_id):
            return ""
        return "pause" if job_id in _pause_requested else "cancel"

    last = [0.0]

    def on_progress(fraction: float, message: str) -> None:
        now = time.monotonic()
        if now - last[0] < PROGRESS_EVERY_S and fraction < 1:
            return
        last[0] = now
        asyncio.run_coroutine_threadsafe(_update(job_id, progress=round(2 + 96 * fraction, 1), message=message), loop)

    outputs = list(job["outputs"])

    def on_saved(record: dict[str, Any]) -> None:
        store.add_video(record)
        outputs.append({"track_id": "", "video_id": record["video_id"], "title": record["title"], "path": record["path"]})
        fields: dict[str, Any] = {"outputs": list(outputs)}
        if record["thumbnail"] and not job.get("thumbnail"):
            fields["thumbnail"] = job["thumbnail"] = record["thumbnail"]
        if not playlist:
            fields["title"] = record["title"]
        elif len(outputs) < count:
            # yt-dlp now waits before the next video; say so, rather than leave "100%" showing.
            fields["message"] = f"Saved {len(outputs)} of {count} · the next video starts in a few seconds"
        asyncio.run_coroutine_threadsafe(_update(job_id, **fields), loop)

    def on_thumbnail(path: str) -> None:
        # The first video's picture, as soon as its download starts.
        if not job.get("thumbnail"):
            job["thumbnail"] = path
            asyncio.run_coroutine_threadsafe(_update(job_id, thumbnail=path), loop)

    try:
        async with _analyze_slots:
            await _update(job_id, status="resolving", progress=1, message="Reading video details", error=None)
            count, title = 1, job["title"]
            known = video.remembered(youtube.video_id(url)) if not playlist else None
            if playlist:
                listed = await youtube.list_videos(url)
                count, title = max(1, len(listed["entries"])), listed["title"] or title
            elif known:
                title = known.get("title") or title
            _check_cancel(job_id)
            skip = store.downloaded_video_ids() if prefs.video_skip_saved else set()
            skip |= {o.get("video_id", "") for o in outputs}  # resuming: videos this job already saved
            await _update(job_id, status="downloading", progress=2, message="Starting the download", title=title or url)
            result = await video.download(
                url, options, prefs.video_dir, prefs.video_layout, playlist=playlist, count=count,
                skip_ids=skip, pause_s=prefs.video_pause_s, rate_limit_mb=prefs.video_rate_limit_mb,
                on_progress=on_progress, on_saved=on_saved, stop=stop, on_thumbnail=on_thumbnail,
            )
            failed = result["failed"]
            if failed:
                # Some videos of a playlist couldn't be downloaded: say so, and let Try again fetch
                # just those (saved videos are skipped).
                n, reason = len(outputs), friendly_error(Exception(failed[0]))
                missing = f"{len(failed)} video{'s' if len(failed) != 1 else ''} couldn't be downloaded"
                await _update(
                    job_id, status="failed", outputs=outputs, message="",
                    error=f"Saved {n} of {n + len(failed)}. {missing}: {reason} Try again to get the rest.",
                )
                return
            if not outputs:
                if playlist and skip:
                    await _update(job_id, status="completed", progress=100, message="Every video in this list was already saved")
                    return
                raise RuntimeError("The download finished, but no video file was found.")
            folder = os.path.commonpath([os.path.dirname(o["path"]) for o in outputs])
            n = len(outputs)
            message = f"Saved {n} video{'s' if n != 1 else ''} to {folder}"
            if result["missing_subtitles"]:
                message += ". YouTube refused some subtitles (too many requests), so those videos were saved without them"
            await _update(job_id, status="completed", progress=100, outputs=outputs, message=message)
    except video.Paused:
        await _update(job_id, status="paused", message="Paused. Resume to carry on where it stopped.", outputs=outputs)
    except youtube.Cancelled:
        await _update(job_id, status="cancelled", message="Cancelled", progress=0, outputs=outputs)
    except Exception as e:  # noqa: BLE001 - shown to the user, full trace in the log
        log.exception("Video download failed for job %s", job_id)
        await _update(job_id, status="failed", error=friendly_error(e), message="", outputs=outputs)
    finally:
        _pause_requested.discard(job_id)


# Only a tracklist read from text can stop early; chapters, cue sheets and pasted lists are
# the uploader's or the user's own, and a long song in them is a long song.
SPLITTABLE_ORIGINS = ("description", "comment")
STOPPED_EARLY_SECONDS = 20 * 60.0


def _stopped_early(track: dict[str, Any], tracks: list[dict[str, Any]]) -> bool:
    """True for a song from a text tracklist so long the list must have stopped before the
    video did: over 20 minutes and over three times the list's typical song."""
    if track["origin"] not in SPLITTABLE_ORIGINS:
        return False
    length = track["end"] - track["start"]
    others = sorted(t["end"] - t["start"] for t in tracks if t is not track)
    typical = others[len(others) // 2] if others else 0.0
    return length > max(STOPPED_EARLY_SECONDS, 3 * typical)


def _split_long_tracks(tracks: list[dict[str, Any]], profile: Any, sid: str) -> list[dict[str, Any]]:
    """Listen inside a song from a text tracklist that stopped early (see `_stopped_early`)
    and cut it where the songs change. Songs that are merely long are left whole."""
    result: list[dict[str, Any]] = []
    for track in tracks:
        if not _stopped_early(track, tracks):
            result.append(track)
            continue
        cuts = audio_analysis.cuts_inside(profile, track["start"], track["end"])
        edges = [track["start"]] + [t for t, _ in cuts] + [track["end"]]
        result.append({**track, "end": edges[1]})
        for i, (at, conf) in enumerate(cuts):
            result.append(tracklist.make_track(
                title=f"Track {len(result) + 1}", start=at, end=edges[i + 2], origin="silence",
                source_id=sid, confidence=min(conf, 0.6),
            ))
    return result


async def _analyze_playlist(job_id: str, info: dict[str, Any], out_dir: str, loop: asyncio.AbstractEventLoop) -> None:
    entries = [e for e in (info.get("entries") or []) if e and e.get("id")]
    if not entries:
        raise RuntimeError("This playlist has no playable videos.")
    title = info.get("title") or "Playlist"
    await _update(job_id, title=title, status="downloading", progress=5, message=f"Downloading {len(entries)} videos")

    sources, tracks = [], []
    span = 90 / len(entries)
    for i, entry in enumerate(entries):
        _check_cancel(job_id)
        url = entry.get("url") or f"https://www.youtube.com/watch?v={entry['id']}"
        label = f"Downloading {i + 1} of {len(entries)}"
        try:
            downloaded = await youtube.download_audio(
                url, out_dir, _Progress(job_id, loop, 5 + span * i, span, label), lambda: _cancelled(job_id)
            )
        except youtube.Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - one private or removed video should not sink the playlist
            log.warning("Skipping playlist entry %s: %s", entry.get("id"), e)
            continue
        duration = float(downloaded.get("duration") or 0)
        sources.append({
            "id": downloaded["id"], "title": downloaded.get("title") or entry.get("title") or "",
            "url": url, "duration": duration, "path": downloaded["_audio_path"],
            "thumbnail": downloaded.get("_thumbnail_path"),
        })
        found = credits.parse_credits(downloaded.get("description") or "")
        tracks.append(tracklist.make_track(
            title=found["song"] or tracklist.clean_title(downloaded.get("title") or entry.get("title") or f"Track {i + 1}"),
            start=0, end=duration, origin="playlist", source_id=downloaded["id"], artist=credits.singer_for(downloaded),
        ))

    if not tracks:
        raise RuntimeError("None of the videos in this playlist could be downloaded.")
    collection = tracklist.classify_collection(
        title, len(tracks), credits.artist_channel(info.get("uploader") or info.get("channel") or ""),
    )
    await _update(
        job_id, status="review", progress=100, sources=sources, tracks=tracks, collection=collection,
        thumbnail=sources[0]["thumbnail"], message=_review_message(tracks),
    )


def _review_message(tracks: list[dict[str, Any]]) -> str:
    flagged = sum(1 for t in tracks if t["confidence"] < 0.7)
    found = f"{len(tracks)} song{'s' if len(tracks) != 1 else ''} found"
    return f"{found}, {flagged} need a check" if flagged else f"{found}, ready to export"


def _trash(paths: list[str]) -> list[str]:
    """Move files to the Recycle Bin. Returns the ones that were moved. Blocking."""
    from send2trash import send2trash

    moved = []
    for path in paths:
        try:
            send2trash(path)
            moved.append(path)
        except OSError as e:  # in use or already gone: leave it, saving still succeeded
            log.warning("Couldn't move %s to the Recycle Bin: %s", path, e)
    return moved


async def _export(job_id: str, replace_previous: bool = False) -> None:
    store = get_store()
    job = store.get(job_id)
    if not job:
        return
    chosen = [t for t in job["tracks"] if t.get("include", True)]
    chosen_ids = {t["id"] for t in chosen}
    track_ids = {t["id"] for t in job["tracks"]}
    earlier = list(job.get("outputs") or [])
    # Songs saved before from songs not saved this time stay saved and listed ("save the rest").
    carried = [o for o in earlier if o.get("track_id") in track_ids and o["track_id"] not in chosen_ids and os.path.isfile(o["path"])]
    carried_ids = {o["track_id"] for o in carried}
    # Songs saved last time that may be overwritten (only when the user chose to replace them):
    # those saved again now, and those whose song was taken out of the split. Unticked ones stay.
    previous = [o["path"] for o in earlier if o.get("track_id") not in carried_ids] if replace_previous else []
    # The split's playlist is rewritten with all its saved songs, except when keeping both copies
    # of songs saved again (the first copies keep their playlist).
    keeping_both = not replace_previous and any(o.get("track_id") in chosen_ids for o in earlier)
    if job.get("playlist") and not keeping_both:
        previous.append(job["playlist"])
    replaceable = frozenset(library.same_file_key(p) for p in previous)
    # Numbered by place in the split, counting songs saved before, so a later save doesn't start at 01 again.
    in_order = [t for t in job["tracks"] if t["id"] in chosen_ids or t["id"] in carried_ids]
    number = {t["id"]: i for i, t in enumerate(in_order, start=1)}
    try:
        async with _export_slots:
            prefs = load_preferences()
            sources = {s["id"]: s for s in job["sources"]}
            collection = job["collection"]
            root = job.get("destination") or prefs.library_dir
            outputs: list[dict[str, Any]] = []
            with_lyrics = 0
            lyrics_offline = False
            await _update(job_id, status="exporting", progress=0, message="Saving songs", error=None, outputs=carried)

            # Pass 1 (only when needed): trim silent edges and measure loudness. The
            # album's ReplayGain needs every song measured before any is tagged.
            spans = [(t["start"], t["end"]) for t in chosen]
            measured: list[dict[str, Any] | None] = [None] * len(chosen)
            preparing = prefs.trim_silence or prefs.loudness != "off"
            for n, track in enumerate(chosen if preparing else [], start=1):
                _check_cancel(job_id)
                src = sources[track["source_id"]]["path"]
                await _update(
                    job_id, progress=round(30 * (n - 1) / len(chosen), 1),
                    message=f"Preparing {n} of {len(chosen)}: {track['title']}",
                )
                if prefs.trim_silence:
                    spans[n - 1] = await asyncio.to_thread(loudness.trim_bounds, src, *spans[n - 1])
                if prefs.loudness != "off":
                    measured[n - 1] = await asyncio.to_thread(loudness.measure, src, *spans[n - 1])
            covers: dict[str, str | None] = {}

            async def cover_for(source: dict[str, Any]) -> str | None:
                """The split's own cover if the user chose one, else the video's thumbnail (square if wanted)."""
                if job.get("cover") and os.path.isfile(job["cover"]):
                    return job["cover"]
                if source["id"] not in covers:
                    thumb = source.get("thumbnail")
                    if thumb and os.path.isfile(thumb) and prefs.square_cover:
                        out = os.path.join(job_dir(job_id), f"cover-square-{source['id']}.jpg")
                        thumb = await asyncio.to_thread(cover.square, thumb, out)
                    covers[source["id"]] = thumb
                return covers[source["id"]]

            # "Original": each source's audio as it is, in its own file type. Volume changes and
            # audible fades need a re-encode, so "Adjust volume" falls back to ReplayGain tags.
            original = prefs.audio_format == "original"
            formats: dict[str, tuple[str, str | None]] = {}
            for s in job["sources"]:
                if s["id"] in {t["source_id"] for t in chosen}:
                    formats[s["id"]] = await asyncio.to_thread(exporter.original_format, s["path"]) if original else (prefs.audio_format, None)
            loudness_mode = "tags" if original and prefs.loudness == "normalize" else prefs.loudness

            album_lufs, album_peak = None, float("-inf")
            if loudness_mode == "tags":
                songs = [(end - start, m) for (start, end), m in zip(spans, measured) if m]
                album_lufs = loudness.album_loudness(songs)
                album_peak = max((m["sample_peak_db"] for _, m in songs), default=float("-inf"))
            saving_from = 30 if preparing else 0

            for n, track in enumerate(chosen, start=1):
                _check_cancel(job_id)
                source = sources[track["source_id"]]
                fmt, muxer = formats[track["source_id"]]
                rel = library.fit_path(root, library.relative_path(track, number[track["id"]], collection, prefs), fmt)
                dest = library.unique_path(os.path.join(root, f"{rel}.{fmt}"), replaceable)
                if any(library.same_file_key(dest) == library.same_file_key(o["path"]) for o in outputs):
                    dest = library.unique_path(dest)  # two songs with the same name in this save
                await _update(
                    job_id, progress=round(saving_from + (100 - saving_from) * (n - 1) / len(chosen), 1),
                    message=f"Saving {n} of {len(chosen)}: {track['title']}",
                )
                m = measured[n - 1]
                gain = loudness.normalize_gain(m, prefs.loudness_target) if m and loudness_mode == "normalize" else 0.0
                replaygain = loudness.replaygain(m, album_lufs, album_peak) if m and loudness_mode == "tags" else None
                start, end = spans[n - 1]
                await exporter.cut_track(
                    source["path"], start, end, dest, fmt, prefs.audio_bitrate, prefs.edge_fade_ms,
                    gain_db=gain, fade_in_s=prefs.song_fade_in_s, fade_out_s=prefs.song_fade_out_s, copy_muxer=muxer,
                )
                album_artist = collection.get("artist") or ""
                await asyncio.to_thread(
                    exporter.write_tags, dest, fmt,
                    {
                        "title": track["title"],
                        "artist": track.get("artist") or album_artist,
                        "album_artist": album_artist,
                        "album": collection.get("album") or collection.get("name") or "",
                        "year": collection.get("year") or "",
                        "track": number[track["id"]], "total": len(in_order),
                    },
                    await cover_for(source),
                    replaygain,
                )
                if prefs.lyrics != "off" and not lyrics_offline:
                    try:
                        found = await asyncio.to_thread(
                            lyrics.fetch, track["title"], track.get("artist") or album_artist,
                            collection.get("album") or "", end - start,
                        )
                    except OSError as e:  # offline or LRCLIB down: save the rest without asking again
                        log.warning("Lyrics lookup failed: %s", e)
                        lyrics_offline, found = True, None
                    if found:
                        await asyncio.to_thread(lyrics.embed, dest, fmt, found["synced"] or found["plain"])
                        lrc = lyrics.lrc_path(dest)
                        mine = library.same_file_key(lrc) in replaceable or library.same_file_key(dest) in replaceable
                        if prefs.lyrics == "lrc" and found["synced"] and (mine or not os.path.exists(lrc)):
                            await asyncio.to_thread(lyrics.write_lrc, dest, found["synced"])
                        with_lyrics += 1
                outputs.append({"track_id": track["id"], "title": track["title"], "path": dest})

            folder = os.path.commonpath([os.path.dirname(o["path"]) for o in outputs]) if outputs else root
            await asyncio.to_thread(song_index.get_index().add_paths, [o["path"] for o in outputs])
            # The playlist lists every saved song of the split in order, those saved before too.
            saved_path = {o["track_id"]: o["path"] for o in carried + outputs}
            album_artist = collection.get("artist") or ""
            entries = [
                {"path": saved_path[t["id"]], "title": t["title"], "duration": t["end"] - t["start"],
                 "artist": t.get("artist") or album_artist}
                for t in in_order if t["id"] in saved_path
            ]
            playlist_file = ""
            if prefs.write_playlist and len(entries) > 1:
                target = library.unique_path(playlist.playlist_path(folder, collection), replaceable)
                playlist_file = await asyncio.to_thread(playlist.write, target, entries)
            # Old songs this save didn't overwrite (renamed or left out) go to the Recycle Bin.
            kept = {library.same_file_key(o["path"]) for o in carried + outputs} | {library.same_file_key(playlist_file)}
            stale = [p for p in previous if library.same_file_key(p) not in kept and os.path.isfile(p)]
            # A replaced song's .lrc goes with it (only ones Cadence wrote: next to its own songs).
            stale += [lyrics.lrc_path(p) for p in stale if p.lower().endswith(tuple(f".{f}" for f in ("mp3", "m4a", "flac", "opus")))
                      and os.path.isfile(lyrics.lrc_path(p)) and library.same_file_key(lyrics.lrc_path(p)) not in kept]
            if stale:
                trashed = await asyncio.to_thread(_trash, stale)
                await asyncio.to_thread(song_index.get_index().remove_paths, trashed)
                await asyncio.to_thread(store.forget_saved_songs, trashed)
            # Which part of which video each song is, so the link is recognised next time.
            by_id = {t["id"]: t for t in chosen}
            await asyncio.to_thread(store.record_saved_songs, [
                {"path": o["path"], "video_id": by_id[o["track_id"]]["source_id"], "title": o["title"], "job_id": job_id,
                 "start": by_id[o["track_id"]]["start"], "end": by_id[o["track_id"]]["end"]}
                for o in outputs if not sources[by_id[o["track_id"]]["source_id"]].get("local")
            ])
            sources_after = job["sources"]
            if not prefs.keep_downloads:
                sources_after = await remove_downloads(job_id, job["sources"])
            # Remember the videos, so playlists and channels can show what was saved before.
            store.remember_saved_videos([(src["id"], src.get("title", "")) for src in job["sources"] if not src.get("local")])
            await _update(
                job_id, status="completed", progress=100, outputs=carried + outputs, sources=sources_after, playlist=playlist_file,
                message=f"Saved {len(outputs)} song{'s' if len(outputs) != 1 else ''} to {folder}"
                + (f" (lyrics for {with_lyrics})" if prefs.lyrics != "off" and not lyrics_offline else "")
                + (" (lyrics skipped: couldn't reach LRCLIB)" if lyrics_offline else ""),
            )
    except youtube.Cancelled:
        await _update(job_id, status="review", progress=0, message="Export cancelled. Songs already saved were kept.")
    except Exception as e:  # noqa: BLE001
        log.exception("Export failed for job %s", job_id)
        await _update(job_id, status="review", error=friendly_error(e), message="Export failed")


def friendly_error(e: Exception) -> str:
    text = str(e).replace("ERROR: ", "").strip()
    lowered = text.lower()
    if "private video" in lowered:
        return "This video is private."
    if "video unavailable" in lowered or "not available" in lowered:
        return "This video is unavailable. It may have been removed or blocked in your region."
    if "could not copy" in lowered and "cookie" in lowered or "failed to decrypt" in lowered:
        return ("Couldn't read the browser's YouTube sign-in: Chrome, Edge and Brave lock it on Windows. In Settings → YouTube, "
                "use Firefox or a cookies.txt file exported from your browser.")
    if "sign in to confirm your age" in lowered or "age-restricted" in lowered:
        return ("This video is age-restricted, so YouTube needs you signed in. Set up YouTube sign-in in Settings → YouTube "
                "(Firefox or a cookies.txt file), then try again.")
    if "sign in to confirm" in lowered:
        return ("YouTube asked to confirm you are not a bot. Set up YouTube sign-in in Settings → YouTube "
                "(Firefox or a cookies.txt file), or try again later.")
    if "unsupported url" in lowered:
        return "That link isn't a YouTube video or playlist."
    if "http error 429" in lowered or "too many requests" in lowered:
        return ("YouTube is limiting downloads from your connection right now. Wait a few minutes, then use Try again. "
                "YouTube sign-in (Settings → YouTube) also helps.")
    if "playlist does not exist" in lowered or "this playlist is private" in lowered:
        return "This playlist doesn't exist or is private."
    if "ffmpeg not found" in lowered:
        return text
    # yt-dlp's own wording, without its "[youtube:tab] <id>: " prefix.
    text = re.sub(r"^\[[\w:]+\]\s*[\w-]+:\s*", "", text)
    return text[:400] or e.__class__.__name__
