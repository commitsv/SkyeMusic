"""The lyrics panel must always describe the track that is actually playing.

Two failure modes are locked down here, both reported by the user:

  1. `changing songs keeps previous lyrics` -- the lyrics view keyed the track
     on its URL. A track that had not finished resolving reports an empty URL,
     which reads as "unchanged", so the outgoing song's words survived the
     switch and stayed up.

  2. A slow fetch for the outgoing track could land after the switch and paint
     the old song's lyrics back over the new one.
"""
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import _env  # noqa: E402,F401

from tune import tui  # noqa: E402

SONG_A = [{"start": 0.0, "synced": True, "text": "words belonging to song A"}]
SONG_B = [{"start": 0.0, "synced": True, "text": "words belonging to song B"}]


def _ui(**over):
    ui = {
        "lyr_on": True, "lyr_lines": [], "lyr_loading": False, "lyr_note": "",
        "lyr_url": "", "lyr_track_id": "", "lyr_fetched_track": "",
        "lyr_scroll": 0, "lyr_offset": 0.0, "lyr_loading_t": 0.0, "lyr_req": 0,
        "layout": "studio",
    }
    ui.update(over)
    return ui


class TestTrackIdentity(unittest.TestCase):
    def test_url_is_the_identity_when_present(self):
        self.assertEqual(
            tui._track_identity({"url": "https://youtu.be/x", "title": "T"}),
            "https://youtu.be/x")

    def test_unresolved_tracks_still_get_distinct_identities(self):
        """Two different upcoming tracks must not collide while unresolved."""
        a = tui._track_identity({"url": "", "title": "Kesariya", "channel": "T-Series"})
        b = tui._track_identity({"url": "", "title": "Tum Hi Ho", "channel": "T-Series"})
        self.assertNotEqual(a, b, "unresolved tracks collapsed to one identity")

    def test_repeat_of_the_same_track_is_the_same_identity(self):
        one = tui._track_identity({"url": "", "title": "Kesariya", "channel": "T"})
        two = tui._track_identity({"url": "", "title": "Kesariya", "channel": "T"})
        self.assertEqual(one, two)

    def test_no_track_at_all_is_empty(self):
        self.assertEqual(tui._track_identity({}), "")


class TestUnresolvedTrackClearsLyrics(unittest.TestCase):
    def test_switch_to_unresolved_track_drops_previous_lyrics(self):
        """The reported bug: change the song, the old words stay up.

        The next track reports an empty URL while it resolves. That used to
        compare equal to "nothing changed", so song A's lyrics survived.
        """
        ui = _ui(lyr_lines=list(SONG_A), lyr_fetched_track="https://youtu.be/aaa",
                 lyr_url="https://youtu.be/aaa")
        tui._lyrics_on_status(
            ui, {"url": "", "title": "Next Song", "channel": "X", "state": "loading"})
        self.assertEqual(ui["lyr_lines"], [],
                         "the previous song's lyrics survived the switch")

    def test_switch_to_a_resolved_track_drops_previous_lyrics(self):
        ui = _ui(lyr_lines=list(SONG_A), lyr_fetched_track="https://youtu.be/aaa",
                 lyr_url="https://youtu.be/aaa")
        with patch.object(tui, "send_cmd",
                          lambda cmd, arg="": {"ok": True, "data": {"lines": list(SONG_B)}}):
            tui._lyrics_on_status(
                ui, {"url": "https://youtu.be/bbb", "title": "B", "state": "playing"})
            time.sleep(0.2)
        self.assertNotIn("song A", str(ui["lyr_lines"]))

    def test_unchanged_track_does_not_refetch(self):
        """A steady stream of status updates for one track must be free."""
        ui = _ui(lyr_lines=list(SONG_A), lyr_fetched_track="https://youtu.be/aaa",
                 lyr_url="https://youtu.be/aaa")
        with patch.object(tui, "send_cmd",
                          lambda cmd, arg="": {"ok": True, "data": {"lines": list(SONG_B)}}):
            tui._lyrics_on_status(
                ui, {"url": "https://youtu.be/aaa", "title": "A", "state": "playing"})
            tui._lyrics_on_status(
                ui, {"url": "https://youtu.be/aaa", "title": "A", "state": "playing"})
        self.assertIn("song A", str(ui["lyr_lines"]),
                      "an unchanged track was refetched or cleared")

    def test_stopping_keeps_the_last_lyrics_until_the_track_changes(self):
        ui = _ui(lyr_lines=list(SONG_A), lyr_fetched_track="https://youtu.be/aaa",
                 lyr_url="https://youtu.be/aaa")
        tui._lyrics_on_status(ui, {"url": "https://youtu.be/aaa", "state": "paused"})
        self.assertIn("song A", str(ui["lyr_lines"]))

    def test_hidden_panel_is_cleared_without_a_fetch(self):
        """With the pane hidden there is no fetch, so the clear must stand alone.

        Tabbing away and back is the common case; leaving the old words parked
        in `lyr_lines` is what the user saw as the previous song's lyrics.
        """
        ui = _ui(layout="queue", lyr_on=False, lyr_lines=list(SONG_A),
                 lyr_fetched_track="https://youtu.be/aaa",
                 lyr_url="https://youtu.be/aaa")
        with patch.object(tui, "send_cmd") as sc:
            tui._lyrics_on_status(
                ui, {"url": "https://youtu.be/bbb", "title": "B", "state": "playing"})
            time.sleep(0.1)
            sc.assert_not_called()
        self.assertEqual(ui["lyr_lines"], [],
                         "a hidden pane kept the outgoing track's lyrics")


class TestUnresolvedTrackNote(unittest.TestCase):
    def test_resolving_note_while_loading(self):
        ui = _ui()
        tui._update_lyrics(ui, {"url": "", "title": "T", "state": "loading"})
        self.assertEqual(ui["lyr_lines"], [])
        self.assertIn("resolving", ui["lyr_note"])

    def test_no_track_note_when_stopped(self):
        ui = _ui()
        tui._update_lyrics(ui, {"url": "", "state": "stopped"})
        self.assertIn("no track playing", ui["lyr_note"])


class TestStaleWorkerCannotOverwrite(unittest.TestCase):
    def test_slow_fetch_for_old_track_is_discarded(self):
        """The outgoing track's fetch resolves after the switch; it must not win."""
        ui = _ui()
        gate = threading.Event()
        released = threading.Event()

        def slow_send(cmd, arg=""):
            gate.wait(timeout=5.0)
            released.set()
            return {"ok": True, "data": {"lines": list(SONG_A)}}

        with patch.object(tui, "send_cmd", slow_send):
            tui._update_lyrics(ui, {"url": "https://youtu.be/aaa", "state": "playing"})
            # The switch happens while the worker is blocked.
            ui["lyr_fetched_track"] = "https://youtu.be/bbb"
            ui["lyr_url"] = "https://youtu.be/bbb"
            ui["lyr_lines"] = []
            tui._update_lyrics(ui, {"url": "https://youtu.be/bbb", "state": "playing"})
            gate.set()
            self.assertTrue(released.wait(timeout=5.0))
            time.sleep(0.15)

        self.assertNotIn("song A", str(ui["lyr_lines"]),
                         "a stale fetch repainted the old song's lyrics")

    def test_matching_fetch_is_applied(self):
        ui = _ui()
        with patch.object(tui, "send_cmd",
                          lambda cmd, arg="": {"ok": True, "data": {"lines": list(SONG_B)}}):
            tui._update_lyrics(ui, {"url": "https://youtu.be/bbb", "state": "playing"})
            time.sleep(0.2)
        self.assertTrue(ui["lyr_lines"], "a valid fetch was dropped")
        self.assertIn("song B", str(ui["lyr_lines"]))
        self.assertFalse(ui["lyr_loading"], "loading never cleared")

    def test_refresh_while_fetch_in_flight_wins(self):
        """Pressing `r` starts a second fetch for the same URL.

        A URL-only guard cannot tell the two apart, so the first (now stale)
        response would land last and overwrite the refresh. The track identity
        is what distinguishes them.
        """
        ui = _ui()
        gate = threading.Event()
        calls = []
        lock = threading.Lock()

        def send(cmd, arg=""):
            with lock:
                calls.append(1)
                n = len(calls)
            if n == 1:
                gate.wait(timeout=5.0)
                return {"ok": True, "data": {"lines": list(SONG_A)}}
            return {"ok": True, "data": {"lines": list(SONG_B)}}

        with patch.object(tui, "send_cmd", send):
            tui._update_lyrics(ui, {"url": "https://youtu.be/bbb", "state": "playing"})
            time.sleep(0.1)
            # Manual refresh of the same track: same URL, new request.
            ui["lyr_fetched_track"] = ""
            tui._update_lyrics(ui, {"url": "https://youtu.be/bbb", "state": "playing"},
                               force=True)
            time.sleep(0.15)
            gate.set()
            time.sleep(0.25)

        with lock:
            self.assertGreaterEqual(len(calls), 2, "the refresh never issued a fetch")
        self.assertIn("song B", str(ui["lyr_lines"]),
                      "the stale in-flight response overwrote the refresh")


if __name__ == "__main__":
    unittest.main()
