"""Lyrics correctness: a song must never be shown with another song's words.

Three defects this locks down:

  1. `fetch_lyricsovh` returned whatever the API gave back with no
     `is_matching_song` check at all. lyrics.ovh is a fuzzy endpoint, so an
     ambiguous query returned a different track's lyrics and they were cached
     under the correct URL -- permanently wrong.
  2. LRCLIB's `/api/get` endpoint is also fuzzy, but only got a loose duration
     check. No artist/title validation at all.
  3. The on-disk cache was keyed on URL alone (falling back to a bare
     `title_artist` string), with no record of *which* song the entry actually
     belongs to. A positional id like `u1` from a library scan therefore served
     whatever that position held on a previous scan.
"""
import json
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests import _env  # noqa: E402,F401

from tune import lyrics as L  # noqa: E402

WRONG = ["This belongs to a completely different song",
         "Nothing here matches the track that is playing"]


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestUnverifiableSourceIsExcluded(unittest.TestCase):
    """lyrics.ovh is fuzzy and echoes no identity, so it must not supply words."""

    def test_lyricsovh_is_not_in_the_fetch_chain(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "tune", "lyrics.py")) as fh:
            body = fh.read().split("def fetch(")[1]
        self.assertNotIn("fetch_lyricsovh(", body,
                         "an unverifiable source is still in the fetch chain")

    def test_fetch_returns_nothing_when_only_ovh_would_have_answered(self):
        def fake_urlopen(req, timeout=None):
            return _Resp({"lyrics": "\n".join(WRONG)})
        with patch.object(L, "_load_cached_lyrics", return_value=None), \
             patch.object(L, "fetch_lrclib", return_value=[]), \
             patch.object(L, "fetch_ytdlp", return_value=[]), \
             patch.object(L, "fetch_jiosaavn", return_value=[]), \
             patch.object(L, "fetch_genius", return_value=[]), \
             patch.object(L, "_save_cached_lyrics", lambda *a, **k: None), \
             patch.object(L.urllib.request, "urlopen", fake_urlopen):
            out = L.fetch(title="Kesariya", artist="Arijit Singh",
                          duration=280.0, url="https://youtu.be/aaaaaaaaaaa")
        self.assertEqual(out, [], "unverifiable lyrics reached the caller")


class TestLrclibExactEndpointMustMatch(unittest.TestCase):
    """`/api/get` is a fuzzy endpoint: it answers with the closest track, which
    is not necessarily the one playing."""

    def _run(self, payload, target=("Kesariya", "Arijit Singh", 280.0)):
        title, artist, dur = target
        with patch.object(L, "_load_cached_lyrics", return_value=None):
            def fake_urlopen(req, timeout=None):
                return _Resp(payload)
            with patch.object(L.urllib.request, "urlopen", fake_urlopen), \
                 patch.object(L, "fetch_ytdlp", return_value=[]), \
                 patch.object(L, "fetch_jiosaavn", return_value=[]), \
                 patch.object(L, "fetch_genius", return_value=[]), \
                 patch.object(L, "_save_cached_lyrics", lambda *a, **k: None):
                return L.fetch(title=title, artist=artist, duration=dur,
                               url="https://youtu.be/ccccccccccc")

    def test_wrong_track_from_exact_endpoint_is_rejected(self):
        out = self._run({
            "trackName": "Kesariya (Remix)",
            "artistName": "DJ Aqeel",        # remix credit -> different cut
            "duration": 281.0,
            "plainLyrics": "\n".join(WRONG),
        })
        self.assertEqual(out, [], "mismatched /api/get response was accepted")

    def test_feature_credit_on_the_same_song_is_still_accepted(self):
        """Extra artists on the *same* song share its words, so keep them."""
        out = self._run({
            "trackName": "Kesariya",
            "artistName": "Arijit Singh, Tulsi Kumar",
            "duration": 280.0,
            "plainLyrics": "Silly liye tune\nAansuon ko barbad karna",
        })
        self.assertTrue(out, "a genuine feature listing was rejected")

    def test_wrong_song_with_similar_length_is_rejected(self):
        out = self._run({
            "trackName": "Kesariya",
            "artistName": "Some Other Artist",
            "duration": 279.0,
            "plainLyrics": "\n".join(WRONG),
        })
        self.assertEqual(out, [], "a different artist's song was accepted")

    def test_genuine_match_is_accepted(self):
        out = self._run({
            "trackName": "Kesariya",
            "artistName": "Arijit Singh",
            "duration": 280.0,
            "plainLyrics": "Silly liye tune\nAansuon ko barbad karna",
        })
        self.assertTrue(out, "the genuine match was rejected")
        self.assertIn("Aansuon", out[1].get("text", ""))


class TestCacheIsIdentitySafe(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(_env.TMP) / "lyr_cache_test"
        self.dir.mkdir(parents=True, exist_ok=True)
        patcher = patch.object(L, "_get_cache_dir", return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_key_includes_track_identity(self):
        a = L._cache_key("https://youtu.be/aaaaaaaaaaa", "Kesariya", "Arijit Singh")
        b = L._cache_key("https://youtu.be/bbbbbbbbbbb", "Kesariya", "Arijit Singh")
        self.assertNotEqual(a, b, "two different URLs must not share a cache key")

    def test_same_url_different_song_does_not_collide(self):
        """A reused/placeholder id must not serve another song's lyrics.

        The key folds in a hash of the real identity, so two songs that share
        the positional id `u1` land in different files entirely.
        """
        L._save_cached_lyrics(
            L._cache_key("u1", "Kesariya", "Arijit Singh", 280.0),
            [{"text": "Kesariya line", "start": 0.0, "synced": True}],
            title="Kesariya", artist="Arijit Singh", duration=280.0)
        # A different song that happens to reuse the same positional id.
        out = L._load_cached_lyrics(
            L._cache_key("u1", "Tum Hi Ho", "Arijit Singh", 260.0),
            title="Tum Hi Ho", artist="Arijit Singh", duration=260.0)
        self.assertIsNone(out, "a positional id leaked lyrics across songs")

    def test_stored_identity_is_checked_on_load(self):
        """Even when both songs resolve to the same file, the mismatch is caught.

        This is the belt to the key-hash braces: a pre-existing entry, or one
        written before this change, must not be trusted blindly.
        """
        key = "shared_entry.json"
        L._save_cached_lyrics(key,
                              [{"text": "Kesariya line", "start": 0.0, "synced": True}],
                              title="Kesariya", artist="Arijit Singh", duration=280.0)
        same = L._load_cached_lyrics(key, title="Kesariya", artist="Arijit Singh",
                                     duration=280.0)
        self.assertTrue(same, "a matching identity was rejected")
        other = L._load_cached_lyrics(key, title="Tum Hi Ho", artist="Arijit Singh",
                                      duration=260.0)
        self.assertIsNone(other, "a stale identity was served")

    def test_legacy_list_entry_still_loads(self):
        """Cache files written by the old bare-list format must keep working."""
        (self.dir / "legacy.json").write_text(
            json.dumps([{"text": "old entry", "start": 0.0, "synced": True}]),
            encoding="utf-8")
        out = L._load_cached_lyrics("legacy.json")
        self.assertTrue(out, "a legacy cache entry was discarded")
        self.assertEqual(out[0]["text"], "old entry")

    def test_entry_with_a_recorded_mismatch_never_loads(self):
        """A recorded identity that disagrees is a hard refusal, no exceptions."""
        L._save_cached_lyrics("one.json",
                              [{"text": "x", "start": 0.0, "synced": True}],
                              title="Kesariya", artist="Arijit Singh", duration=280.0)
        self.assertIsNone(
            L._load_cached_lyrics("one.json", title="Kesariya",
                                  artist="Arijit Singh", duration=400.0),
            "a wildly different duration was accepted")


if __name__ == "__main__":
    unittest.main()
