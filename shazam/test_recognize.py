"""Offline tests of /shazam/recognize/* with `all_songs`: every song of a
long file, in playing order. ffmpeg, the fingerprint and the tag call are
faked per window. No network.

    python -m pytest shazam/test_recognize.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from schema_fields import load_query  # noqa: E402
from shazam import recognize, schemas, sigx  # noqa: E402
from shazam.sigx import AudioDecodeError  # noqa: E402


def tag(key, title, artist, offset):
    """A tag answer naming one song (the raw shape parsers.recognition reads)."""
    return {"matches": [{"id": key, "offset": offset, "timeskew": 0.0, "frequencyskew": 0.0}],
            "track": {"key": key, "title": title, "subtitle": artist, "url": f"https://www.shazam.com/track/{key}/x"}}


# What Shazam answered for the 12 s windows of three Apple previews joined
# into one 90 s file (probes/scan-two-songs-joined.json, 2026-12-05): two
# keys for "Timeless" (clean and explicit release) and two for "Can't Feel My Face".
PROBED = {
    0.0: tag("503576063", "Blinding Lights", "The Weeknd", 60.03),
    12.0: tag("503576063", "Blinding Lights", "The Weeknd", 72.03),
    24.0: tag("503576063", "Blinding Lights", "The Weeknd", 84.04),
    36.0: tag("715447885", "Timeless", "The Weeknd & Playboi Carti", 39.02),
    48.0: tag("715455543", "Timeless", "The Weeknd & Playboi Carti", 51.02),
    60.0: tag("269065410", "Can't Feel My Face", "The Weeknd", 37.87),
    72.0: tag("480592985", "Can't Feel My Face", "The Weeknd", 41.37),
    84.0: tag("269065410", "Can't Feel My Face", "The Weeknd", 61.87),
}


@pytest.fixture
def windows(monkeypatch):
    """The file is 90 s long; each window's answer comes from `answers` by its start."""
    answers = dict(PROBED)
    asked = []
    monkeypatch.setattr(sigx, "probe_duration", lambda audio: 90.019)

    def decode_window(path, start, duration):
        if start > 87:
            raise AudioDecodeError("no audio in that window")
        return start

    def signature_uri(samples):
        return f"sig@{samples}", int(min(12.0, 90.019 - samples) * 1000)

    def recognize_signature(uri, sample_ms, **kwargs):
        start = float(uri.split("@")[1])
        asked.append(start)
        answer = answers.get(start, {"matches": []})
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(sigx, "decode_window", decode_window)
    monkeypatch.setattr(sigx, "signature_uri", signature_uri)
    monkeypatch.setattr(recognize, "recognize_signature", recognize_signature)
    return answers, asked


def test_every_song_in_playing_order(windows):
    out = recognize.from_bytes(b"x" * 1000, all_songs=True, source="https://x.com/mix.mp3")
    songs = out["songs"]
    assert [s["track"]["title"] for s in songs] == ["Blinding Lights", "Timeless", "Can't Feel My Face"]
    assert [s["song_number"] for s in songs] == [1, 2, 3]
    assert [(s["start_in_file_seconds"], s["end_in_file_seconds"]) for s in songs] == [(0.0, 36.0), (36.0, 60.0), (60.0, 90.019)]
    assert [s["windows_matched"] for s in songs] == [3, 2, 3]
    # the first window of a song says where in the song the file is
    assert songs[1]["offset_in_song_seconds"] == 39.02 and songs[1]["track"]["shazam_key"] == "715447885"
    assert out["is_matched"] is True and out["track"]["title"] == "Blinding Lights"
    assert out["windows_checked"] == 8 and out["windows_failed"] == 0 and out["scanned_to_seconds"] == 90.019
    assert [a["offset_seconds"] for a in out["attempts"]] == [0.0, 12.0, 24.0, 36.0, 48.0, 60.0, 72.0, 84.0]
    assert out["audio"] == {"bytes": 1000, "duration_seconds": 90.019}


def test_a_quiet_or_failed_window_does_not_split_a_song(windows):
    answers, _ = windows
    answers[12.0] = {"matches": []}                                   # heard nothing
    answers[72.0] = RuntimeError("HTTP 502 from recognize")           # failed after its retries
    out = recognize.from_bytes(b"x", all_songs=True)
    assert [(s["track"]["title"], s["windows_matched"]) for s in out["songs"]] == [
        ("Blinding Lights", 2), ("Timeless", 2), ("Can't Feel My Face", 2)]
    assert out["songs"][0]["end_in_file_seconds"] == 36.0
    assert out["windows_checked"] == 7 and out["windows_failed"] == 1


def test_the_scan_starts_at_the_offset_and_steps_by_the_window(windows):
    _, asked = windows
    out = recognize.from_bytes(b"x", all_songs=True, offset_seconds=30, duration_seconds=20)
    assert sorted(asked) == [30.0, 50.0, 70.0]
    assert recognize.scan_starts(90.019, 30, 20) == [30.0, 50.0, 70.0]
    assert out["windows_checked"] == 3
    assert recognize.scan_starts(None, None, 12)[-1] == recognize.SCAN_MAX_SECONDS   # unknown length: up to the cap
    assert len(recognize.scan_starts(7200, None, 12)) == recognize.SCAN_MAX_SECONDS // 12 + 1


def test_no_song_in_the_whole_file(windows):
    answers, _ = windows
    answers.clear()
    out = recognize.from_bytes(b"x", all_songs=True)
    assert out["is_matched"] is False and out["songs"] == [] and out["track"] is None and out["windows_checked"] == 8


def test_every_window_failing_is_an_error(windows):
    answers, _ = windows
    for start in list(answers):
        answers[start] = RuntimeError("HTTP 502 from recognize")
    with pytest.raises(RuntimeError):
        recognize.from_bytes(b"x", all_songs=True)


def test_without_all_songs_the_answer_is_unchanged(windows, monkeypatch):
    monkeypatch.setattr(sigx, "decode_pcm", lambda audio, start, duration: start)
    out = recognize.from_bytes(b"x")
    # the middle of a long file first (no answer there), then the start: the first match wins
    assert "songs" not in out and "windows_checked" not in out
    assert out["track"]["title"] == "Blinding Lights"
    assert [a["is_matched"] for a in out["attempts"]] == [False, True] and out["attempts"][1]["offset_seconds"] == 0.0


def test_the_param():
    data, error = load_query(schemas.RecognizeUrlSchema, {"url": "https://x.com/a.mp3", "all_songs": "true"})
    assert error is None and data["all_songs"] is True
    data, _ = load_query(schemas.RecognizeUrlSchema, {"url": "https://x.com/a.mp3"})
    assert data["all_songs"] is False
    assert "all_songs" in load_query(schemas.RecognizeUrlSchema, {"url": "https://x.com/a.mp3", "all_songs": "maybe"})[1]["errors"]
