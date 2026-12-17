"""Tests for nova_claude_session_speed.py — transcript parsing only; no database, no real transcripts."""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import nova_claude_session_speed as ss  # noqa: E402


def _req(rid, at):
    return json.dumps({"type": "api-request", "id": rid, "timestamp": at})


def _block(rid, at, out, entry="cli", model="claude-x", cached=1000):
    return json.dumps({"type": "assistant", "requestRef": rid, "timestamp": at, "entrypoint": entry,
                       "message": {"model": model, "content": [{"type": "text", "text": "SECRET PROSE"}],
                                   "usage": {"input_tokens": 2, "cache_read_input_tokens": cached, "output_tokens": out}}})


def test_one_request_with_several_blocks_is_one_row_spanning_start_to_last_block():
    rows = ss.requests_in([_req("a", "2026-12-17T10:00:00.000Z"),
                           _block("a", "2026-12-17T10:00:04.000Z", 600),
                           _block("a", "2026-12-17T10:00:10.000Z", 600)])
    assert len(rows) == 1
    r = rows[0]
    assert (r["total_ms"], r["completion"], r["prompt"], r["model"]) == (10000, 600, 1002, "claude-x")


def test_non_interactive_orphan_instant_and_torn_lines_are_skipped():
    rows = ss.requests_in([
        _req("p", "2026-12-17T10:00:00Z"), _block("p", "2026-12-17T10:00:05Z", 50, entry="sdk-cli"),   # claude -p
        _block("ghost", "2026-12-17T10:00:05Z", 50),                                                    # no request line
        _req("i", "2026-12-17T10:00:00.000Z"), _block("i", "2026-12-17T10:00:00.050Z", 50),             # under MIN_MS
        _req("z", "2026-12-17T10:00:00Z"), _block("z", "2026-12-17T10:00:05Z", 0),                      # no output
        '{"type": "assistant", "requestRef": ', "not json", json.dumps([1, 2]), json.dumps({"type": "assistant"}),
    ])
    assert rows == []


def test_rows_never_carry_message_text():
    rows = ss.requests_in([_req("a", "2026-12-17T10:00:00Z"), _block("a", "2026-12-17T10:00:03Z", 90)])
    assert "SECRET PROSE" not in repr(rows)
    assert set(rows[0]) == {"completion", "prompt", "end", "model", "total_ms"}


def test_collect_reads_only_recent_files_and_sorts_by_end(tmp_path):
    new = tmp_path / "proj" / "new.jsonl"
    old = tmp_path / "proj" / "old.jsonl"
    new.parent.mkdir()
    new.write_text("\n".join([_req("b", "2026-12-17T11:00:00Z"), _block("b", "2026-12-17T11:00:02Z", 10),
                              _req("a", "2026-12-17T10:00:00Z"), _block("a", "2026-12-17T10:00:02Z", 10)]))
    old.write_text("\n".join([_req("c", "2026-11-01T10:00:00Z"), _block("c", "2026-11-01T10:00:02Z", 10)]))
    os.utime(old, (time.time() - 30 * 86400,) * 2)
    rows = ss.collect(2, root=tmp_path)
    assert [r["end"].hour for r in rows] == [10, 11]


def test_via_ssh_hands_the_run_to_the_other_machine_without_touching_the_database(monkeypatch):
    seen = {}
    monkeypatch.setattr(ss.subprocess, "call", lambda cmd, **kw: seen.update(cmd=cmd) or 0)
    assert ss.main(["--via-ssh", "someone@host.example", "--days", "3"]) == 0
    assert seen["cmd"][:1] == ["ssh"] and "someone@host.example" in seen["cmd"] and seen["cmd"][-2:] == ["--days", "3.0"]
