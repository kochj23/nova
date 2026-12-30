"""should_call() for nova_help_call.py: when Nova may ask for help aloud. No network, no audio.
Written by Jordan Koch (via Claude)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nova_help_call as hc  # noqa: E402


def test_calls_when_red_long_enough_in_hours_and_not_yet_asked():
    assert hc.should_call("trouble", hc.SUSTAINED_MIN + 1, False, 14)[0]


def test_a_blip_is_not_an_emergency():
    assert not hc.should_call("trouble", hc.SUSTAINED_MIN - 1, False, 14)[0]
    assert not hc.should_call("trouble", None, False, 14)[0]


def test_only_red_speaks():
    for state in ("calm", "attention", "unknown"):
        assert not hc.should_call(state, 999, False, 14)[0]


def test_once_per_episode():
    assert not hc.should_call("trouble", 999, True, 14)[0]


def test_only_from_ten_to_ten():
    assert [h for h in range(24) if hc.should_call("trouble", 999, False, h)[0]] == list(range(10, 22))


def test_only_the_office_and_outdoor_speakers():
    assert [s["name"] for s in hc.SPEAKERS] == ["OfficePod", "Outpod"]
