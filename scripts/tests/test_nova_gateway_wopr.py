"""wopr: board-game turns bypass the LLM and go to nova_wopr_games verbatim (2026-11-30)."""
import asyncio

from nova_gateway import agent


def test_wopr_regex_matches_last_line_only():
    assert agent._WOPR_RE.search("wopr play chess").group(1) == "wopr play chess"
    threaded = '(This is a reply in a Slack thread. The thread starts with this message: "x")\n\nwopr e4'
    assert agent._WOPR_RE.search(threaded).group(1) == "wopr e4"
    assert agent._WOPR_RE.search("what is wopr?") is None
    assert agent._WOPR_RE.search("woprish nonsense") is None


class _Resp:
    def __init__(self, d): self._d = d
    def json(self): return self._d


class _HTTP:
    def __init__(self, fail=False): self.fail, self.sent = fail, None
    async def post(self, url, json=None, timeout=None):
        if self.fail:
            raise OSError("down")
        self.sent = (url, json)
        return _Resp({"ok": True, "reply": "Nova: *e5*"})


class _Ctx:
    def __init__(self, http): self.http = http


def test_wopr_turn_posts_verbatim_and_survives_outage():
    http = _HTTP()
    out = asyncio.run(agent._wopr_turn(_Ctx(http), "wopr e4", "slack:C1:U1", "jordan",
                                       {"slack_channel": "C1", "slack_thread": "1.2"}))
    assert out == "Nova: *e5*"
    url, body = http.sent
    assert body == {"person": "jordan", "venue": "C1", "text": "wopr e4", "slack_channel": "C1", "slack_thread": "1.2"}
    out = asyncio.run(agent._wopr_turn(_Ctx(_HTTP(fail=True)), "wopr e4", "signal:x", "jordan", None))
    assert "offline" in out
