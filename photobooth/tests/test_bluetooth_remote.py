# Copyright (C) 2026 Jonas Brehmer

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from bluetooth_remote import BluetoothRemote


ADDRESS = "2A:00:00:00:00:01"
DISCONNECTED = "\tPaired: yes\n\tConnected: no\n"
CONNECTED = "\tPaired: yes\n\tConnected: yes\n"


class BluetoothReconnectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.stop = Mock()
        marker = Path(temporary.name) / ".selfie-button"
        marker.write_text(ADDRESS)
        self.remote = BluetoothRemote(marker, self.stop, Mock(), Mock(), Mock(), enabled=False)

    def run_reconnect_loop(self, ticks):
        self.stop.wait.side_effect = [False] * len(ticks) + [True]
        self.stop.is_set.return_value = False
        with patch("bluetooth_remote.time.monotonic", side_effect=ticks):
            self.remote.reconnect()

    def test_persistent_pending_connection_is_reset_then_retried(self):
        pending = RuntimeError("Failed to connect: org.bluez.Error.InProgress In Progress")
        connect = Mock(side_effect=[pending, pending, pending, None])

        def command(operation, address, **kwargs):
            if operation == "info":
                return DISCONNECTED
            if operation == "connect":
                connect()

        self.remote.command = Mock(side_effect=command)
        # A failed Connect samples the clock again after the reply.
        self.stop.wait.side_effect = [False] * 4 + [True]
        self.stop.is_set.return_value = False
        with (
            patch("bluetooth_remote.time.monotonic", side_effect=[5, 5, 10, 10, 50, 50, 55]),
            self.assertLogs("bluetooth_remote", "WARNING"),
        ):
            self.remote.reconnect()

        self.assertEqual(self.remote.command.call_args_list[6], call("disconnect", ADDRESS))
        self.assertEqual(self.remote.command.call_args_list[-1], call("connect", ADDRESS, timeout=10))
        self.assertEqual(self.remote.marker.read_text(), ADDRESS)

    def test_connected_without_input_is_reset_with_grace_and_cooldown(self):
        self.remote.command = Mock(return_value=CONNECTED)
        with self.assertLogs("bluetooth_remote", "WARNING"):
            self.run_reconnect_loop([5, 15, 20, 25, 45, 80])

        self.assertEqual(self.remote.command.call_args_list, [
            call("info", ADDRESS), call("info", ADDRESS),
            call("info", ADDRESS), call("disconnect", ADDRESS),
            call("info", ADDRESS), call("info", ADDRESS),
            call("info", ADDRESS), call("disconnect", ADDRESS),
        ])

    def test_sleeping_remote_keeps_retrying_without_a_reset(self):
        self.remote.command = Mock(side_effect=[
            DISCONNECTED, RuntimeError("Bluetooth did not respond."),
            DISCONNECTED, RuntimeError("Bluetooth did not respond."),
            DISCONNECTED, RuntimeError("Bluetooth did not respond."),
        ])
        self.run_reconnect_loop([5, 55, 105])

        self.assertEqual(self.remote.command.call_args_list, [
            call("info", ADDRESS), call("connect", ADDRESS, timeout=10),
        ] * 3)

    def test_ready_remote_is_left_connected(self):
        self.remote.ready_address = ADDRESS
        self.remote.command = Mock()
        self.run_reconnect_loop([5, 55])

        self.remote.command.assert_not_called()
