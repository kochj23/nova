#!/usr/bin/env python3
"""Tests for nova_python_guard.py fleet sweep: a node that is powered off on purpose (node_power_schedule) is
skipped, an unexpected outage still counts as broken. Written by Jordan Koch (via Claude). ssh is mocked."""
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("nova_python_guard_t", SCRIPTS / "nova_python_guard.py")
pg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pg)
import nova_power_schedule  # noqa: E402

DOWN = SimpleNamespace(returncode=255, stdout="", stderr="ssh: connect to host 192.168.1.252 port 22: No route to host")
OK = SimpleNamespace(returncode=0, stdout="", stderr="")


def _ssh(cmd, **kw):
    return DOWN if "192.168.1.252" in cmd else OK


class TestSweepFleet(unittest.TestCase):
    def test_scheduled_off_node_is_skipped(self):
        with patch.object(pg, "scheduled_off", side_effect=lambda n, ip: n if n == "nova-core6" else None), \
                patch.object(pg.subprocess, "run", side_effect=_ssh) as run:
            self.assertEqual(pg.sweep_fleet({"--quiet"}), 0)
        self.assertEqual(run.call_count, len(pg.FLEET_MACS) - 1)
        self.assertFalse([c for c in run.call_args_list if "192.168.1.252" in c[0][0]])

    def test_unreachable_mac_is_not_counted_broken(self):   # it got this guard quarantined before the 2026-12-14 outage
        with patch.object(pg, "scheduled_off", return_value=None), patch.object(pg.subprocess, "run", side_effect=_ssh), \
                patch("sys.stderr"):
            self.assertEqual(pg.sweep_fleet({"--quiet"}), 0)
        with patch.object(pg, "scheduled_off", return_value=None), patch("sys.stderr"), \
                patch.object(pg.subprocess, "run", side_effect=pg.subprocess.TimeoutExpired("ssh", 600)):
            self.assertEqual(pg.sweep_fleet({"--quiet"}), 0)

    def test_reachable_mac_with_broken_python_counts(self):
        bad = SimpleNamespace(returncode=1, stdout="", stderr="BROKEN: python3 -> 3.15")
        with patch.object(pg, "scheduled_off", return_value=None), patch("sys.stderr"), \
                patch.object(pg.subprocess, "run", side_effect=lambda cmd, **kw: bad if "192.168.1.77" in cmd else OK):
            self.assertEqual(pg.sweep_fleet({"--quiet"}), 1)

    def test_scheduled_off_matches_name_or_ip_and_fails_open(self):
        with patch.object(nova_power_schedule, "mentioned_off_node", return_value="nova-core6") as m:
            self.assertEqual(pg.scheduled_off("nova-core6", "192.168.1.252"), "nova-core6")
        m.assert_called_once_with("nova-core6 192.168.1.252")
        with patch.object(nova_power_schedule, "mentioned_off_node", side_effect=RuntimeError("pg")):
            self.assertIsNone(pg.scheduled_off("nova-core6", "192.168.1.252"))


if __name__ == "__main__":
    unittest.main()
