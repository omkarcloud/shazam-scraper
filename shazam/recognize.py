"""/shazam/recognize/*: identify a song from audio.

The upload (or the file behind a URL) is decoded by ffmpeg into 16 kHz
mono PCM, fingerprinted with sigx.py and POSTed to the discovery tag
endpoint. Without an explicit `offset_seconds` the clip is tried in up to
config.SHAZAM_RECOGNIZE_WINDOWS 12 s windows — the middle first for long
recordings (the reference client's heuristic), then from the start — and
the first window with a match wins. The result carries the discovery
track (Shazam key, Apple id, ISRC, artwork, preview) plus the alignment
matches (offset of the clip inside the song, time / frequency skew).

With `all_songs` the whole file is listened to instead, in back-to-back
windows of `duration_seconds` from `offset_seconds` (or the start), up to
SCAN_MAX_SECONDS of audio, SCAN_WORKERS windows at a time. Each window is
decoded on its own (ffmpeg seeks in the input), so a scan never holds the
whole file as PCM. Back-to-back windows that name the same title and
artist are one song: Shazam can name the clean and the explicit release of
one recording in turn (measured 2026-12-05: "Timeless" came back as keys
715447885 and 715455543 from two windows of one clip). The answer adds
`songs` (one entry per song, in playing order, with where it starts and
ends in the file), `windows_checked`, `windows_failed` and
`scanned_to_seconds`; `track` / `matches` are the first song's.
"""
import config
from shazam import parsers as P
from shazam import sigx
from shazam.fetch import ShazamBadRequest, download_session, recognize_signature, run_parallel
from shazam.sigx import AudioDecodeError

DOWNLOAD_TIMEOUT = 60
# A whole-file scan: windows recognized at once (the direct egress takes
# about 10 concurrent tag calls before it answers 429, test_egress.py), and
# the audio it covers (60 min = 300 windows of 12 s, well inside the load
# balancer's 300 s).
SCAN_WORKERS = 4
SCAN_MAX_SECONDS = 3600


def _windows(total_seconds, offset_seconds, duration_seconds):
    if offset_seconds is not None:
        return [float(offset_seconds)]
    tries = max(1, int(getattr(config, "SHAZAM_RECOGNIZE_WINDOWS", 3)))
    starts = []
    if total_seconds and total_seconds > 3 * duration_seconds:
        starts.append(max(0.0, total_seconds / 2 - duration_seconds / 2))
    cursor = 0.0
    while len(starts) < tries:
        if cursor not in starts and (total_seconds is None or cursor < total_seconds - sigx.MIN_WINDOW_SECONDS):
            starts.append(cursor)
        cursor += duration_seconds
        if total_seconds is not None and cursor >= total_seconds:
            break
    return starts or [0.0]


def scan_starts(total_seconds, offset_seconds, duration_seconds):
    """Where each window of a whole-file scan starts: back to back from the
    offset (or 0) while at least MIN_WINDOW_SECONDS of audio is left, up to
    SCAN_MAX_SECONDS of audio. An unknown length scans up to the cap; the
    windows past the end then fail to decode and are skipped."""
    start = float(offset_seconds or 0.0)
    end = start + SCAN_MAX_SECONDS
    if total_seconds:
        end = min(end, total_seconds - sigx.MIN_WINDOW_SECONDS)
    starts = []
    while start <= end:
        starts.append(round(start, 3))
        start += duration_seconds
    return starts


def _same_song(a, b):
    def ident(track):
        return ((track.get("title") or "").strip().casefold(), (track.get("artist_name") or "").strip().casefold())
    return ident(a) == ident(b)


def group_songs(windows):
    """Windows in file order ({offset_seconds, duration_seconds, parsed}) ->
    the songs they heard, in playing order. A window that heard nothing (or
    failed) does not end the song before it: the song goes on while the next
    window that names a song names the same title and artist."""
    songs = []
    for w in windows:
        parsed = w.get("parsed") or {}
        if not parsed.get("is_matched"):
            continue
        end = round(w["offset_seconds"] + w["duration_seconds"], 3)
        if songs and _same_song(songs[-1]["track"], parsed["track"]):
            songs[-1]["end_in_file_seconds"] = end
            songs[-1]["windows_matched"] += 1
            continue
        best = (parsed.get("matches") or [{}])[0]
        songs.append({
            "song_number": len(songs) + 1,
            "start_in_file_seconds": w["offset_seconds"],
            "end_in_file_seconds": end,
            "windows_matched": 1,
            "offset_in_song_seconds": round(best["offset_seconds"], 3) if isinstance(best.get("offset_seconds"), (int, float)) else None,
            "matches": parsed["matches"],
            "track": parsed["track"],
        })
    return songs


def _scan(audio_bytes, total, offset_seconds, duration_seconds, country, language):
    """Every window of the file recognized -> (attempts, songs, failed count, scanned-to seconds)."""
    starts = scan_starts(total, offset_seconds, duration_seconds)
    with sigx.audio_on_disk(audio_bytes) as path:
        def window(start):
            def run():
                try:
                    samples = sigx.decode_window(path, start, duration_seconds)
                    uri, sample_ms = sigx.signature_uri(samples)
                except AudioDecodeError:
                    return None                     # no audio there (past the end): not a window
                try:
                    body = recognize_signature(uri, sample_ms, country=country, language=language)
                except Exception as e:  # noqa: BLE001 - one window's failure is counted, the scan goes on
                    return {"offset_seconds": start, "duration_seconds": round(sample_ms / 1000, 3), "error": e}
                return {"offset_seconds": start, "duration_seconds": round(sample_ms / 1000, 3),
                        "parsed": P.recognition(body)}
            return run
        results = [r for r in run_parallel([window(s) for s in starts], workers=SCAN_WORKERS) if r]
    if not results:
        raise ShazamBadRequest("could not decode audio: no window of the file holds audio")
    failed = [r for r in results if "error" in r]
    if len(failed) == len(results):
        raise failed[0]["error"]
    attempts = [{"offset_seconds": r["offset_seconds"], "duration_seconds": r["duration_seconds"],
                 "is_matched": bool((r.get("parsed") or {}).get("is_matched"))} for r in results if "parsed" in r]
    last = results[-1]
    return attempts, group_songs(results), len(failed), round(last["offset_seconds"] + last["duration_seconds"], 3)


def from_bytes(audio_bytes, *, offset_seconds=None, duration_seconds=sigx.DEFAULT_WINDOW_SECONDS,
               country="US", language="en-US", source=None, all_songs=False):
    if not audio_bytes:
        raise ShazamBadRequest("no audio received")
    limit = getattr(config, "SHAZAM_MAX_AUDIO_BYTES", 30 * 1024 * 1024)
    if len(audio_bytes) > limit:
        raise ShazamBadRequest(f"audio is larger than {limit // (1024 * 1024)} MB")
    total = sigx.probe_duration(audio_bytes)
    audio = {"bytes": len(audio_bytes), "duration_seconds": round(total, 3) if total else None}
    if all_songs:
        attempts, songs, failed, scanned_to = _scan(audio_bytes, total, offset_seconds, duration_seconds,
                                                    country, language)
        first = songs[0] if songs else {}
        return {
            "is_matched": bool(songs),
            "source": source,
            "audio": audio,
            "attempts": attempts,
            "matches": first.get("matches"),
            "track": first.get("track"),
            "songs": songs,
            "windows_checked": len(attempts),
            "windows_failed": failed,
            "scanned_to_seconds": scanned_to,
        }
    attempts = []
    result = None
    for start in _windows(total, offset_seconds, duration_seconds):
        try:
            samples = sigx.decode_pcm(audio_bytes, start, duration_seconds)
            uri, sample_ms = sigx.signature_uri(samples)
        except AudioDecodeError as e:
            if not attempts:
                raise ShazamBadRequest(str(e))
            break
        body = recognize_signature(uri, sample_ms, country=country, language=language)
        parsed = P.recognition(body)
        attempts.append({"offset_seconds": round(start, 3), "duration_seconds": round(sample_ms / 1000, 3),
                         "is_matched": parsed["is_matched"]})
        if parsed["is_matched"]:
            result = parsed
            break
    if result is None:
        result = {"is_matched": False, "matches": None, "track": None, "tag_id": None}
    return {
        "is_matched": result["is_matched"],
        "source": source,
        "audio": audio,
        "attempts": attempts,
        "matches": result["matches"],
        "track": result["track"],
    }


def from_url(url, offset_seconds=None, duration_seconds=sigx.DEFAULT_WINDOW_SECONDS,
             country="US", language="en-US", all_songs=False):
    limit = getattr(config, "SHAZAM_MAX_AUDIO_BYTES", 30 * 1024 * 1024)
    try:
        resp = download_session().get(url, timeout=DOWNLOAD_TIMEOUT, stream=True,
                              headers={"accept": "*/*", "user-agent": "Mozilla/5.0"})
    except Exception as e:
        raise ShazamBadRequest(f"could not download the audio: {type(e).__name__}: {e}")
    try:
        if resp.status_code != 200:
            raise ShazamBadRequest(f"the audio URL answered HTTP {resp.status_code}")
        chunks, size = [], 0
        for chunk in resp.iter_content():
            size += len(chunk)
            if size > limit:
                raise ShazamBadRequest(f"audio is larger than {limit // (1024 * 1024)} MB")
            chunks.append(chunk)
    finally:
        try:
            resp.close()
        except Exception:
            pass
    return from_bytes(b"".join(chunks), offset_seconds=offset_seconds, duration_seconds=duration_seconds,
                      country=country, language=language, source=url, all_songs=all_songs)
