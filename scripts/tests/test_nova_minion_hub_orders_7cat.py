#!/usr/bin/env python3
"""7-category tests for the hub's `orders` block (2026-12-03, Nova Cluster 1.8.0): what the Claude hub tells the
fleet — claude_messages orders + reply state, claude_queue lanes from Claude sessions, nova_delegate delegations.

Offline: PostgreSQL is a fake cursor that answers by query shape. Written by Jordan Koch (via Claude)."""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))

import nova_minion_hub as hub  # noqa: E402

NOW = time.time()
SIG = {"sig": "ab" * 32, "ts": int(NOW), "nonce": "n"}


def msg(mid, direction="to_claude_code", sender="claude-code@office-2", text="ls", meta=None, reply=None):
    r = reply or (None, None, None)
    return (mid, direction, sender, text, meta if meta is not None else {**SIG, "to_host": "nova-core8"}, NOW - 60, *r)


class Cur:
    def __init__(self, msgs=(), lanes=(), deleg=(), counts=(1, 2, 300)):
        self.msgs, self.lanes, self.deleg, self.counts = list(msgs), list(lanes), list(deleg), counts
        self.sql, self.calls = "", []

    def execute(self, sql, params=None):
        self.sql = sql
        self.calls.append((sql, params))

    def fetchall(self):
        if "FROM claude_messages" in self.sql:
            return self.msgs
        if "FROM claude_actions" in self.sql:
            return self.deleg
        if "FROM claude_queue" in self.sql:
            return self.lanes
        return []

    def fetchone(self):
        return self.counts


def lane(qid=7, status="in_progress", who="office-2/abc", desc="build it", prog="claimed\nnote: halfway", age=30):
    return (qid, status, who, desc, prog, age)


def deleg(target="jr/qwen3.5-9b@nova-core10", desc="summarise [/var/log/x]", outcome="ok 4654 tok 51.2 tok/s 414.0s"):
    return (NOW - 30, target, desc, outcome)


class TestSecurity(unittest.TestCase):
    def test_tokens_and_keys_are_masked(self):
        o = hub.collect_orders(Cur(msgs=[msg(1, text="use sk-abcdefghijklmnop and " + "f" * 64)]))
        self.assertNotIn("sk-abcdefghijklmnop", o["orders"][0]["text"])
        self.assertNotIn("f" * 64, o["orders"][0]["text"])
        self.assertIn("•••", o["orders"][0]["text"])

    def test_control_and_bidi_characters_stripped(self):
        o = hub.collect_orders(Cur(msgs=[msg(1, text="a\x1b[31mb‮c\nd")]))
        t = o["orders"][0]["text"]
        self.assertNotIn("\x1b", t)
        self.assertNotIn("‮", t)
        self.assertNotIn("\n", t)

    def test_signature_value_never_leaves_the_hub(self):
        o = hub.collect_orders(Cur(msgs=[msg(1)]))
        self.assertNotIn(SIG["sig"], json.dumps(o))
        self.assertTrue(o["orders"][0]["signed"])

    def test_unsigned_slack_row_is_not_called_jordan(self):
        o = hub.collect_orders(Cur(msgs=[msg(1, sender="U049EPC2W", meta={}), msg(2, sender="U049EPC2W")]))
        self.assertEqual([x["from"] for x in o["orders"]], ["Slack", "Jordan · Slack"])

    def test_sql_is_parameterised(self):
        cur = Cur()
        hub.collect_orders(cur)
        for sql, params in cur.calls:
            self.assertEqual(params, (hub.ORDERS_WINDOW,))
            self.assertNotIn("{", sql.replace("{8}", "").replace("{4}", "").replace("{12}", ""))


class TestPerformance(unittest.TestCase):
    def test_payload_is_bounded(self):
        big = "x" * 10_000
        o = hub.collect_orders(Cur(msgs=[msg(i, text=big, reply=("claude-code@a", big, 5)) for i in range(20)],
                                   lanes=[lane(i, desc=big) for i in range(12)], deleg=[deleg(desc=big)] * 40))
        self.assertLess(len(json.dumps(o)), 40_000)
        self.assertEqual(len(o["delegations"]), 15)

    def test_queries_are_limited(self):
        cur = Cur()
        hub.collect_orders(cur)
        self.assertTrue(all("LIMIT" in s for s, _ in cur.calls if "count(*)" not in s))

    def test_runs_as_a_background_collector(self):
        self.assertIn(("orders", hub.collect_orders, 10), hub.COLLECTORS)


class TestRetry(unittest.TestCase):
    def test_collector_failure_keeps_last_value(self):
        hub._EXTRAS["orders"] = {"today": {"orders": 9}}
        hub._EXTRAS["_t_orders"] = 0
        with mock.patch.object(hub, "db", return_value=Cur()), \
                mock.patch.object(hub, "COLLECTORS", [("orders", mock.Mock(side_effect=RuntimeError("pg down")), 10)]), \
                mock.patch.object(hub, "log"):
            hub.refresh_extras(force=True)
        self.assertEqual(hub.orders_view(), {"today": {"orders": 9}})

    def test_garbled_metadata_and_outcomes_do_not_raise(self):
        o = hub.collect_orders(Cur(msgs=[msg(1, meta="not json")], deleg=[deleg(target="weird", outcome="")]))
        self.assertEqual(o["orders"][0]["state"], "waiting")
        self.assertIsNone(o["delegations"][0]["tier"])
        self.assertEqual(o["delegations"][0]["state"], "unknown")


class TestUnit(unittest.TestCase):
    def test_states(self):
        rows = [msg(1, reply=("claude-code@nova-core8", "done", 42)),
                msg(2, meta={**SIG, "to_host": "x", "claimed_by": "x"}),
                msg(3, direction="to_claude_session", meta={**SIG, "to_session": "48336c5c-e9fc", "delivered_to": "s"}),
                msg(4, meta={})]
        o = hub.collect_orders(Cur(msgs=rows))
        self.assertEqual([x["state"] for x in o["orders"]], ["answered", "working", "delivered", "waiting"])
        self.assertEqual(o["orders"][0]["reply_from"], "nova-core8")
        self.assertEqual(o["orders"][0]["reply_s"], 42)
        self.assertEqual(o["orders"][2]["to"], "session 48336c5c")
        self.assertEqual(o["orders"][2]["kind"], "note")

    def test_unaddressed_order_shows_who_took_it(self):
        o = hub.collect_orders(Cur(msgs=[msg(1, meta={**SIG, "claimed_by": "nova-core8"})]))
        self.assertEqual(o["orders"][0]["to"], "nova-core8")

    def test_delegation_parse(self):
        d = hub.collect_orders(Cur(deleg=[deleg(outcome="escalated 3660 tok 48.1 tok/s 105.3s")]))["delegations"][0]
        self.assertEqual((d["tier"], d["model"], d["node"], d["state"], d["tokens"], d["tok_s"], d["secs"]),
                         ("jr", "qwen3.5-9b", "nova-core10", "escalated", 3660, 48.1, 105.3))

    def test_lane_progress_is_last_line_and_who_is_host(self):
        l0 = hub.collect_orders(Cur(lanes=[lane()]))["lanes"][0]
        self.assertEqual((l0["who"], l0["progress"]), ("office-2", "note: halfway"))

    def test_today_counts(self):
        o = hub.collect_orders(Cur(msgs=[msg(1, reply=("a", "b", 1)), msg(2)], deleg=[deleg(), deleg(outcome="escalated")]))
        self.assertEqual(o["today"], {"orders": 2, "answered": 1, "lanes_working": 1, "lanes_done": 2, "backlog": 300,
                                      "delegations": 2, "escalated": 1, "tokens": 4654})


class TestIntegration(unittest.TestCase):
    def test_cluster_snapshot_carries_orders_when_collected(self):
        with hub._EXTRAS_LOCK:
            hub._EXTRAS["orders"] = {"today": {"orders": 1}, "orders": [], "lanes": [], "delegations": []}
        self.assertEqual(hub.orders_view()["today"]["orders"], 1)
        src = (SCRIPTS / "nova_minion_hub.py").read_text()
        self.assertIn('snap["orders"] = orders', src)


class TestFunctional(unittest.TestCase):
    def test_full_block_shape(self):
        o = hub.collect_orders(Cur(msgs=[msg(1)], lanes=[lane()], deleg=[deleg()]))
        self.assertEqual(set(o), {"updated", "window_h", "today", "orders", "lanes", "delegations"})
        self.assertEqual(set(o["orders"][0]), {"id", "ts", "kind", "from", "to", "text", "signed", "state", "by",
                                               "reply", "reply_from", "reply_s"})
        json.dumps(o)


class TestFrame(unittest.TestCase):
    def test_documented_in_module_header(self):
        self.assertIn("/cluster `orders`", hub.__doc__ or "")


if __name__ == "__main__":
    unittest.main()
