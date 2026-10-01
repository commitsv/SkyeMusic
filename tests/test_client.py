import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Importing the `tests` package establishes the isolated XDG_CONFIG_HOME/TMPDIR
# before tune.queue snapshots them, so nothing here can touch the real socket.
from tests import _env  # noqa: E402,F401

from tune import client  # noqa: E402
from tune.client import TuneError  # noqa: E402


class TestReadOnlyVerbsFailFast(unittest.TestCase):
    """A read-only query must never pay for a cold daemon start."""

    def test_readonly_verbs_do_not_start_a_daemon(self):
        with patch.object(client, "_connect", side_effect=ConnectionRefusedError(61)), \
             patch.object(client, "start_daemon") as start, \
             patch.object(client, "_clear_dead_socket"):
            res = client.send_cmd("status")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "daemon not running")
        start.assert_not_called()

    def test_mutating_verbs_do_start_a_daemon(self):
        ok = {"ok": True, "data": {}}
        with patch.object(client, "_connect", side_effect=ConnectionRefusedError(61)), \
             patch.object(client, "start_daemon") as start, \
             patch.object(client, "_clear_dead_socket"), \
             patch.object(client, "_wait_for_daemon", return_value=ok) as wait:
            res = client.send_cmd("toggle")
        self.assertTrue(res["ok"])
        start.assert_called_once()
        wait.assert_called_once()

    def test_quit_never_starts_a_daemon(self):
        with patch.object(client, "_connect", side_effect=ConnectionRefusedError(61)), \
             patch.object(client, "start_daemon") as start:
            res = client.send_cmd("quit")
        self.assertTrue(res["ok"])
        start.assert_not_called()


class TestNoRetryOnInFlightCommands(unittest.TestCase):
    """A daemon that has accepted the command must not be asked twice."""

    def test_tune_error_is_raised_not_retried(self):
        with patch.object(client, "_connect", side_effect=TuneError("still working")) as c, \
             patch.object(client, "start_daemon") as start:
            with self.assertRaises(TuneError):
                client.send_cmd("play", "url")
        self.assertEqual(c.call_count, 1, "an in-flight command was duplicated")
        start.assert_not_called()


class TestSocketSafety(unittest.TestCase):
    def test_live_daemon_socket_is_never_unlinked(self):
        """TimeoutError means a daemon IS serving; its socket must survive.

        Only a refused connect proves the path is stale. Unlinking on a timeout
        is what orphaned a healthy daemon and wedged the lock originally.
        """
        with patch.object(client, "_connect", side_effect=TuneError("daemon timed out")), \
             patch.object(client, "_unlink_socket") as unlink:
            with self.assertRaises(TuneError):
                client.send_cmd("status")
        unlink.assert_not_called()

    def test_refused_connect_clears_the_stale_socket(self):
        with patch.object(client, "_connect", side_effect=ConnectionRefusedError(61)), \
             patch.object(client, "_clear_dead_socket") as clear, \
             patch.object(client, "_lock_holder_pid", return_value=None):
            client.send_cmd("status")
        clear.assert_called_once()


class TestReclaimDiscipline(unittest.TestCase):
    """Never signal a process we have not positively identified."""

    def test_reclaim_refuses_a_non_tune_process(self):
        with patch.object(client, "_recorded_pid", return_value=None), \
             patch.object(client, "_pid_holding", return_value=4242), \
             patch.object(client, "_is_tune_daemon", return_value=False), \
             patch.object(client, "_terminate") as term, \
             patch.object(client, "_unlink_socket"):
            client._clear_dead_socket()
        term.assert_not_called()

    def test_reclaim_terminates_a_wedged_tune_daemon_and_its_mpv(self):
        with patch.object(client, "_recorded_pid", return_value=None), \
             patch.object(client, "_pid_holding", side_effect=[111, 222]), \
             patch.object(client, "_is_tune_daemon", return_value=True), \
             patch.object(client, "_pid_alive", return_value=True), \
             patch.object(client, "_terminate") as term, \
             patch.object(client, "_unlink_socket"):
            client._clear_dead_socket()
        self.assertEqual([c.args[0] for c in term.call_args_list], [111, 222])

    def test_daemon_publishes_a_pidfile(self):
        from tune.paths import LOCK_FILE
        self.assertEqual(client.PID_FILE, LOCK_FILE.with_suffix(".pid"))


if __name__ == "__main__":
    unittest.main()
