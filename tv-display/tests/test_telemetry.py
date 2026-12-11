import unittest
from unittest.mock import Mock, call, patch

from telemetry import Reporter, SYSTEMCTL


class PowerTests(unittest.TestCase):
    def test_device_uses_the_two_narrow_sudo_permissions_and_runs_the_requested_action(self):
        reporter = Reporter.__new__(Reporter)
        reporter.stopped = Mock()
        reporter.stopped.is_set.return_value = False
        reporter.request = Mock(return_value={"command": {
            "action": "restart", "id": "09c76a7b-5943-4f2c-9df5-c3dd892fd663",
        }})
        with patch("telemetry.command", return_value="") as run:
            reporter.run_power()
        self.assertTrue(reporter.power_controls)
        self.assertEqual(run.call_args_list, [
            call("sudo", "-n", "-l", *SYSTEMCTL, "poweroff"),
            call("sudo", "-n", "-l", *SYSTEMCTL, "reboot"),
            call("sudo", "-n", *SYSTEMCTL, "reboot"),
        ])

    def test_device_does_not_poll_for_power_without_permission(self):
        reporter = Reporter.__new__(Reporter)
        reporter.request = Mock()
        with patch("telemetry.command", return_value=None):
            reporter.run_power()
        self.assertFalse(reporter.power_controls)
        reporter.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
