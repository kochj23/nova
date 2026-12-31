"""decide() for nova_status_light.py: facts in, lamp state out. No network, no lamp.
Written by Jordan Koch (via Claude)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nova_status_light as sl  # noqa: E402

HEALTHY = {"pg_ok": True, "studio_scheduler_ok": True, "stale_nodes": [], "telemetry_age_s": 20.0,
           "auth_errors": 0, "journal_age_h": 1.0, "down_services": [], "slo_states": {"chat": "ok"},
           "open_incidents": [], "pending_approvals": 0, "pending_proposals": 0, "quarantined": []}


def state(**over):
    return sl.decide({**HEALTHY, **over})


def test_healthy_is_calm():
    assert state() == ("calm", [])


def test_no_facts_is_calm_not_trouble():
    assert sl.decide({})[0] == "calm"


def test_this_weeks_outage_is_trouble():
    s, why = state(studio_scheduler_ok=False, telemetry_age_s=7200.0, stale_nodes=["mac-studio"])
    assert s == "trouble" and len(why) == 3


def test_each_trouble_signal_alone():
    for over in ({"pg_ok": False}, {"studio_scheduler_ok": False}, {"stale_nodes": ["n"]},
                 {"telemetry_age_s": sl.TELEMETRY_STALE_S + 1}, {"auth_errors": sl.AUTH_ERRORS_MIN},
                 {"journal_age_h": sl.JOURNAL_STALE_H + 1}, {"down_services": ["plex@n"]},
                 {"slo_states": {"chat": "page"}}, {"open_incidents": [["critical", "x"]]}):
        assert state(**over)[0] == "trouble", over


def test_thresholds_are_not_trouble():
    assert state(telemetry_age_s=float(sl.TELEMETRY_STALE_S), auth_errors=sl.AUTH_ERRORS_MIN - 1,
                 journal_age_h=float(sl.JOURNAL_STALE_H))[0] == "calm"


def test_each_attention_signal_alone():
    for over in ({"pending_approvals": 1}, {"pending_proposals": 2}, {"quarantined": ["some_task"]},
                 {"slo_states": {"web": "ticket"}}, {"open_incidents": [["warning", "x"]]}):
        assert state(**over)[0] == "attention", over


def test_expected_quarantine_is_ignored():
    assert state(quarantined=["synology_monitor"])[0] == "calm"


def test_stale_or_missing_slo_is_not_a_signal():
    assert state(slo_states={"a": "stale", "b": "no_data"})[0] == "calm"


def test_trouble_outranks_attention_and_keeps_both_reasons():
    s, why = state(pg_ok=False, pending_approvals=1)
    assert s == "trouble" and why[0] == "database unreachable" and len(why) == 2


def test_calm_has_no_look_she_hands_the_lamp_back():
    assert set(sl.LOOKS) == {"attention", "trouble"}
    assert sl.LOOKS["attention"]["bri"] < sl.LOOKS["trouble"]["bri"]


def test_planned_off_nodes_are_quiet_overnight_only():
    night = dict(stale_nodes=["nova-core6", "nova-core7"],
                 down_services=["ollama@nova-core7", "llm:ollama@nova-core6/.252"])
    assert state(planned_off_window=True, **night)[0] == "calm"
    assert state(planned_off_window=False, **night)[0] == "trouble"
    assert state(planned_off_window=True, stale_nodes=["nova-core3"])[0] == "trouble"


def test_is_mine_recognises_her_looks_only():
    assert sl._is_mine({"on": True, **{"xy": sl.LOOKS["trouble"]["xy"]}})
    assert not sl._is_mine({"on": True, "ct": 366})
    assert not sl._is_mine({"on": False, "xy": sl.LOOKS["trouble"]["xy"]})


def test_plan_takes_every_lamp_and_remembers_what_each_showed():
    now = {"1": {"on": True, "bri": 200, "ct": 366}, "2": {"on": False}}
    writes, keep = sl.plan("attention", "calm", {}, now)
    assert writes == {} and keep == now


def test_plan_keeps_the_first_snapshot_while_she_holds_the_lamps():
    mine = {"on": True, "bri": 150, "xy": sl.LOOKS["attention"]["xy"]}
    first = {"1": {"on": True, "bri": 200, "ct": 366}}
    assert sl.plan("trouble", "attention", first, {"1": mine})[1] == first


def test_plan_calm_gives_each_lamp_back_or_switches_it_off():
    mine = {"on": True, "bri": 150, "xy": sl.LOOKS["attention"]["xy"]}
    prior = {"1": {"on": True, "bri": 200, "ct": 366}}
    writes, keep = sl.plan("calm", "attention", prior, {"1": mine, "2": mine})
    assert writes == {"1": prior["1"], "2": {"on": False}} and keep == {}


def test_plan_calm_leaves_the_house_alone_when_she_was_already_calm():
    assert sl.plan("calm", "calm", {}, {"1": {"on": True, "bri": 254, "ct": 250}})[0] == {}


def test_one_busy_model_backend_is_not_trouble():
    assert state(down_services=["llm:mlx@nova-core10/.77"])[0] == "calm"
    assert state(down_services=["nova_gateway@nova-core"])[0] == "trouble"


def test_a_scene_set_while_she_holds_the_lamps_is_what_she_gives_back():
    mine = dict(sl.LOOKS["trouble"])
    sunshine = {"on": True, "bri": 200, "ct": 300}
    keep = sl.plan("trouble", "trouble", {"1": {"on": False}}, {"1": sunshine})[1]
    assert keep == {"1": sunshine}
    assert sl.plan("calm", "trouble", keep, {"1": mine})[0] == {"1": sunshine}


def test_calm_never_touches_a_lamp_that_is_not_showing_her_look():
    sunshine = {"on": True, "bri": 200, "ct": 300}
    assert sl.plan("calm", "trouble", {}, {"1": sunshine})[0] == {}
