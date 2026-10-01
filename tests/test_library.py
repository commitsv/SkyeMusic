import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tune.library import load_library, scan_directory


class TestLibraryScanner(unittest.TestCase):
    def test_scan_directory_empty_or_nonexistent(self):
        res = scan_directory("/nonexistent_directory_abc_123")
        self.assertEqual(res.get("count"), 0)
        self.assertIn("error", res)

    def test_scan_directory_with_mock_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Create a mock mp3 file
            song_p = os.path.join(tmpdir, "Artist Name - Cool Track.mp3")
            with open(song_p, "w") as f:
                f.write("mock mp3 content")

            res = scan_directory(tmpdir)
            self.assertTrue(res.get("ok"))
            self.assertEqual(res.get("count"), 1)

            lib = load_library()
            self.assertGreaterEqual(lib.get("count", 0), 1)


if __name__ == "__main__":
    unittest.main()
