"""nova_wifi_survey: the monitor-interface setup must work on a host without NetworkManager."""
import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
survey = importlib.import_module("nova_wifi_survey")


def _fake_sh(calls, monitor_names=()):
    def sh(*cmd, timeout=120):
        calls.append(cmd)
        if cmd[:2] == ("iw", "dev") and cmd[2] in monitor_names:
            return "Interface x\n\ttype monitor\n"
        return ""
    return sh


def test_no_networkmanager_never_calls_nmcli(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(survey, "sh", _fake_sh(calls))
    monkeypatch.setattr(survey.shutil, "which", lambda name: None)
    monkeypatch.setattr(survey, "NM_CONF", str(tmp_path / "missing-dir" / "sensor.conf"))
    assert survey.monitor_iface() == survey.IFACE + "mon"
    assert not [c for c in calls if c[0] == "nmcli"]
    assert ("airmon-ng", "start", survey.IFACE) in calls


def test_networkmanager_is_told_to_unmanage_the_radio(monkeypatch, tmp_path):
    calls = []
    conf = tmp_path / "sensor.conf"
    monkeypatch.setattr(survey, "sh", _fake_sh(calls))
    monkeypatch.setattr(survey.shutil, "which", lambda name: "/usr/bin/nmcli")
    monkeypatch.setattr(survey, "NM_CONF", str(conf))
    survey.monitor_iface()
    assert survey.IFACE in conf.read_text()
    assert ("nmcli", "dev", "set", survey.IFACE, "managed", "no") in calls


def test_existing_monitor_interface_is_reused(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(survey, "sh", _fake_sh(calls, monitor_names=(survey.IFACE + "mon",)))
    monkeypatch.setattr(survey.shutil, "which", lambda name: None)
    assert survey.monitor_iface() == survey.IFACE + "mon"
    assert not [c for c in calls if c[0] == "airmon-ng"]


def test_parse_csv_counts_aps_and_stations(tmp_path):
    f = tmp_path / "s-01.csv"
    f.write_text(
        "BSSID, First time seen, Last time seen, channel, Speed, Privacy, Cipher, Authentication, Power, # beacons, # IV, LAN IP, ID-length, ESSID, Key\n"
        "AA:BB:CC:DD:EE:01, 2026-01-01 00:00:00, 2026-01-01 00:01:00,  6, 130, WPA2, CCMP, PSK, -55, 12, 0, 0.0.0.0, 4, Home, \n"
        "\n"
        "Station MAC, First time seen, Last time seen, Power, # packets, BSSID, Probed ESSIDs\n"
        "11:22:33:44:55:66, 2026-01-01 00:00:00, 2026-01-01 00:01:00, -60, 3, AA:BB:CC:DD:EE:01,\n"
    )
    aps, stations = survey.parse_csv(str(f))
    assert stations == 1
    assert aps == [{"bssid": "aa:bb:cc:dd:ee:01", "channel": 6, "privacy": "WPA2", "power": -55,
                    "beacons": 12, "essid": "Home"}]
