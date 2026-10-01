import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tune.discord import DiscordRPC


class TestDiscordRPC(unittest.TestCase):
    def test_discord_rpc_initialization(self):
        rpc = DiscordRPC(client_id="123456789")
        self.assertEqual(rpc.client_id, "123456789")
        self.assertFalse(rpc.connected)

    def test_discord_rpc_graceful_connect_fail(self):
        rpc = DiscordRPC(client_id="123456789")
        # In test environments without active Discord IPC socket, connect should return False without crashing
        res = rpc.connect()
        self.assertIsInstance(res, bool)
        # Update should also handle unconnected gracefully
        rpc.update(title="Test Song", channel="Test Artist", position=10.0, duration=200.0)


if __name__ == "__main__":
    unittest.main()
