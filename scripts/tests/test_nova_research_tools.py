"""Pure parts of nova_crawl.py / nova_research.py / the perspective questions in nova_research_paper.py.
No network, no browser, no model. Written by Jordan Koch (via Claude)."""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nova_crawl  # noqa: E402
import nova_research  # noqa: E402


# ── nova_crawl: the SSRF boundary ────────────────────────────────────────────

@pytest.mark.parametrize("url", [
    "http://192.168.1.2:18792/health", "http://10.0.0.5/", "http://172.16.3.4/", "http://127.0.0.1:5432/",
    "http://localhost/", "http://[::1]/", "http://169.254.169.254/latest/meta-data/", "http://printer.local/",
    "file:///etc/passwd", "ftp://example.com/x", "javascript:alert(1)", "http://user:pw@93.184.216.34/",
    "", "not a url", "http://0.0.0.0/",
])
def test_check_url_refuses_private_and_non_http(url):
    with pytest.raises(nova_crawl.CrawlRefused):
        nova_crawl.check_url(url)


def test_check_url_allows_a_public_address():
    assert nova_crawl.check_url("https://93.184.216.34/page") == "https://93.184.216.34/page"


class _Resp(io.BytesIO):
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_robots_disallow_is_honoured_and_unreachable_means_allowed():
    deny = lambda req, timeout=0: _Resp(b"User-agent: *\nDisallow: /private/\n")
    assert not nova_crawl.robots_allowed("https://example.com/private/x", opener=deny)
    assert nova_crawl.robots_allowed("https://example.com/public/x", opener=deny)
    def down(req, timeout=0): raise OSError("no route")
    assert nova_crawl.robots_allowed("https://example.com/private/x", opener=down)


def test_no_venv_is_unavailable_so_callers_fall_back(monkeypatch, tmp_path):
    monkeypatch.setattr(nova_crawl, "VENV_PY", tmp_path / "nope" / "bin" / "python")
    monkeypatch.setattr(nova_crawl, "robots_allowed", lambda url: True)
    assert not nova_crawl.available()
    with pytest.raises(nova_crawl.CrawlUnavailable):
        nova_crawl.fetch_markdown("https://93.184.216.34/page")


def test_robots_refusal_is_not_a_fallback_case(monkeypatch):
    monkeypatch.setattr(nova_crawl, "robots_allowed", lambda url: False)
    with pytest.raises(nova_crawl.RobotsRefused):
        nova_crawl.fetch_markdown("https://93.184.216.34/page")
    assert issubclass(nova_crawl.RobotsRefused, nova_crawl.CrawlRefused)


def test_private_url_is_refused_before_anything_runs(monkeypatch):
    monkeypatch.setattr(nova_crawl.subprocess, "run", lambda *a, **k: pytest.fail("must not launch a browser"))
    with pytest.raises(nova_crawl.CrawlRefused):
        nova_crawl.fetch_markdown("http://192.168.1.6:37460/status")


# ── nova_research: the privacy gate and the record ───────────────────────────

@pytest.mark.parametrize("q", [
    "what is running at 192.168.1.6 right now", "who owns jane.doe@example.com",
    "find the owner of 555-867-5309 please", "what is the value of 1428 Elm Street",
    "is sk-abcdefghijklmnopqrstuvwx a valid key", "short", "x" * 400,
])
def test_private_looking_questions_are_refused(q):
    assert not nova_research.question_ok(q)[0]


def test_deny_list_terms_are_refused_whole_word_only():
    assert not nova_research.question_ok("where does Zorblat live these days", ["zorblat"])[0]
    assert nova_research.question_ok("how do zorblattian engines work in fiction", ["zorblat"])[0]


def test_ordinary_questions_pass():
    assert nova_research.question_ok("How do robots.txt rules interact with AI crawlers?")[0]
    assert nova_research.question_ok("Compare RFC 9309 with the 1994 robots exclusion draft")[0]


def test_worker_env_carries_no_real_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "real-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "real-secret")
    env = nova_research.worker_env("http://router:1", "http://searx:2")
    assert "real-secret" not in env.values()
    assert env["OPENAI_BASE_URL"] == "http://router:1/v1" and env["RETRIEVER"] == "searx"


def test_record_writes_one_row():
    calls = []
    class Cur:
        def execute(self, sql, params): calls.append((sql, params))
    class Conn:
        def cursor(self): return Cur()
    nova_research.record(Conn(), {"kind": "report", "question": "q?", "backend": "b", "sources": ["https://a"],
                                  "duration_s": 1.5, "path": "/tmp/x.md", "ok": True})
    (sql, params), = calls
    assert "INSERT INTO research_runs" in sql and params[0] == "report" and json.loads(params[3]) == ["https://a"]


def test_source_urls_and_slug():
    md = "See [a](https://a.example/x), then https://b.example/y. Again https://a.example/x"
    assert nova_research.source_urls(md) == ["https://a.example/x", "https://b.example/y"]
    assert nova_research.slug("Dead man's switch (safety)!") == "dead-man-s-switch-safety"


# ── perspective questions (nova_research_paper) ──────────────────────────────

def test_parse_perspectives_is_tolerant():
    try:
        import nova_research_paper as rp
    except Exception as e:                      # needs Nova's own modules/DB: skip elsewhere
        pytest.skip(f"nova_research_paper not importable here: {e}")
    good = 'noise [{"who":"Historian","question":"When?","query":"ARPANET packet switching 1969"},' \
           '{"who":"Critic","question":"Who lost?","query":"why did it fail?"}, "junk", {"query":"x"}] tail'
    rows = rp.parse_perspectives(good)
    assert [r["query"] for r in rows] == ["ARPANET packet switching 1969"]
    assert rp.parse_perspectives("not json at all") == [] and rp.parse_perspectives("") == []
    assert rp.perspective_questions("topic", llm=lambda p: 1 / 0) == []
