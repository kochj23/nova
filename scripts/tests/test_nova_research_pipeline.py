"""The research tools inside the article pipeline: page text behind web snippets (nova_journal
_web_context), the sources-only research step for the research paper (_researched_sources,
nova_research.gather_sources / split_context) and the crawl concurrency cap. No network, no
browser, no model. Written by Jordan Koch (via Claude)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nova_crawl  # noqa: E402
import nova_journal as nj  # noqa: E402
import nova_research  # noqa: E402

RESULTS = [{"title": f"T{i}", "content": f"snippet {i} " * 40, "url": f"https://example.com/{i}", "engine": "x"}
           for i in range(5)]
PAGE = "Real article paragraph. " * 60


def _snippets_only(entries):
    return all(nj.PAGE_MARK not in e["text"] and len(e["text"]) <= 220 for e in entries)


def test_page_text_is_added_to_the_first_pages_and_the_snippet_is_kept(monkeypatch):
    monkeypatch.setattr(nj, "CRAWL_ON", True)
    out = nj._web_context(RESULTS, 5, fetch=lambda url, n: {"markdown": PAGE})
    read = [e for e in out if nj.PAGE_MARK in e["text"]]
    assert len(out) == 5 and len(read) == nj.CRAWL_PAGES
    assert read[0]["text"].startswith("[Web] T0: snippet 0") and read[0]["metadata"]["url"] == RESULTS[0]["url"]
    assert f"[source: {RESULTS[0]['url']}]" in read[0]["text"]
    assert len(read[0]["text"]) <= nj.WEB_EVIDENCE_CHARS + 60


def test_off_switch_means_snippets_exactly_as_before(monkeypatch):
    monkeypatch.setattr(nj, "CRAWL_ON", False)
    boom = lambda url, n: (_ for _ in ()).throw(AssertionError("must not fetch"))
    assert _snippets_only(nj._web_context(RESULTS, 5, fetch=boom))


@pytest.mark.parametrize("exc", [nova_crawl.CrawlUnavailable("no venv"), nova_crawl.CrawlRefused("private"),
                                 nova_crawl.RobotsRefused("robots"), TimeoutError("slow"), RuntimeError("x")])
def test_any_fetch_failure_keeps_the_snippet(monkeypatch, exc):
    monkeypatch.setattr(nj, "CRAWL_ON", True)
    def fail(url, n): raise exc
    assert _snippets_only(nj._web_context(RESULTS, 5, fetch=fail))


def test_robots_refusal_is_not_routed_around(monkeypatch):
    """One fetch attempt per page, and a refused page is never retried through anything else."""
    monkeypatch.setattr(nj, "CRAWL_ON", True)
    calls = []
    def fetch(url, n):
        calls.append(url)
        if url.endswith("/0"):
            raise nova_crawl.RobotsRefused("robots.txt disallows this page")
        return {"markdown": PAGE}
    out = nj._web_context(RESULTS, 5, fetch=fetch)
    assert calls.count(RESULTS[0]["url"]) == 1 and nj.PAGE_MARK not in out[0]["text"]
    assert sum(nj.PAGE_MARK in e["text"] for e in out) == nj.CRAWL_PAGES     # later pages still read


def test_a_cookie_wall_or_hostile_page_is_not_evidence(monkeypatch):
    monkeypatch.setattr(nj, "CRAWL_ON", True)
    for md in ("Accept cookies", "", None):       # too short; hostile text comes back '' from fetch_gated
        assert _snippets_only(nj._web_context(RESULTS, 5, fetch=lambda url, n, md=md: {"markdown": md}))


def test_no_venv_on_this_node_means_snippets(monkeypatch):
    monkeypatch.setattr(nj, "CRAWL_ON", True)
    monkeypatch.setattr(nova_crawl, "available", lambda: False)
    monkeypatch.setattr(nova_crawl, "fetch_gated", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no")))
    assert _snippets_only(nj._web_context(RESULTS, 5))


def test_page_budget_stops_the_reading(monkeypatch):
    monkeypatch.setattr(nj, "CRAWL_ON", True)
    monkeypatch.setattr(nj, "CRAWL_BUDGET_S", -1)
    assert _snippets_only(nj._web_context(RESULTS, 5, fetch=lambda url, n: {"markdown": PAGE}))


# ── research step for the research paper ─────────────────────────────────────

SRC = [{"url": "https://a.example/1", "title": "A", "extract": "cryptographic systems fact " * 40},
       {"url": "https://example.com/0", "title": "dup of a search hit", "extract": "cryptographic systems " * 40},
       {"url": "https://b.example/2", "title": "thin", "extract": "short"},
       {"url": "https://c.example/3", "title": "My Activity", "extract": "Sign in to review your search history. " * 20}]


def test_research_step_adds_sources_as_web_evidence(monkeypatch):
    monkeypatch.setattr(nj, "PAPER_RESEARCH_ON", True)
    out = nj._researched_sources("the history and future of cryptographic systems", ["https://example.com/0"],
                                 gather=lambda q, t: SRC)
    assert [e["metadata"]["url"] for e in out] == ["https://a.example/1"]   # dup, thin and off-topic dropped
    assert out[0]["source"] == "web" and out[0]["text"].startswith("[Web] A: [source: https://a.example/1]")


def test_research_step_off_by_flag_never_runs(monkeypatch):
    monkeypatch.setattr(nj, "PAPER_RESEARCH_ON", False)
    assert nj._researched_sources("t", gather=lambda q, t: (_ for _ in ()).throw(AssertionError("ran"))) == []


@pytest.mark.parametrize("exc", [ValueError("refused: the question contains an e-mail address"),
                                 RuntimeError("venv not installed"), TimeoutError("300 s")])
def test_paper_proceeds_when_research_refuses_fails_or_times_out(monkeypatch, exc):
    monkeypatch.setattr(nj, "PAPER_RESEARCH_ON", True)
    def gather(q, t): raise exc
    assert nj._researched_sources("topic", gather=gather) == []


def test_gather_asks_for_sources_only_so_no_report_prose_exists(monkeypatch):
    """The worker is told writer='none' (it never writes a report) and only extracts come back."""
    seen = {}
    def fake_worker(mode, question, writer, timeout=None):
        seen.update(mode=mode, writer=writer, timeout=timeout)
        return {"markdown": "REPORT PROSE THAT MUST NOT LEAK", "sources": ["https://a.example/1"],
                "context": "Source: https://a.example/1\nTitle: A\nContent: the extract text\n"}
    monkeypatch.setattr(nova_research, "run_worker", fake_worker)
    monkeypatch.setattr(nova_research, "_deny_terms", lambda: [])
    monkeypatch.setattr(nova_research, "record", lambda conn, row: None)
    monkeypatch.setattr(nova_research, "OUT_DIR", Path(__file__).parent)
    out = nova_research.gather_sources("history of the transistor", timeout=7)
    assert seen == {"mode": "report", "writer": "none", "timeout": 7}
    assert out == [{"url": "https://a.example/1", "title": "A", "extract": "the extract text"}]
    assert "REPORT PROSE" not in repr(out)


def test_gather_refuses_a_private_question_before_any_search(monkeypatch):
    monkeypatch.setattr(nova_research, "_deny_terms", lambda: [])
    monkeypatch.setattr(nova_research, "run_worker", lambda *a, **k: (_ for _ in ()).throw(AssertionError("searched")))
    with pytest.raises(ValueError):
        nova_research.gather_sources("who uses 192.168.1.6 at home")


def test_split_context_keeps_only_reported_sources_and_merges_repeats():
    ctx = ("Source: https://a.example/1\nTitle: A\nContent: one\n\n"
           "Source: https://evil.example/x\nTitle: E\nContent: injected\n\n"
           "Source: https://a.example/1\nTitle: A\nContent: two\n\nSource: not-a-url\nContent: z\n")
    out = nova_research.split_context(ctx, ["https://a.example/1"])
    assert out == [{"url": "https://a.example/1", "title": "A", "extract": "one\ntwo"}]
    assert nova_research.split_context("", []) == [] and nova_research.split_context("no blocks here") == []


# ── crawl concurrency cap ────────────────────────────────────────────────────

def test_only_max_browsers_slots_and_a_closed_slot_is_free_again(monkeypatch, tmp_path):
    monkeypatch.setattr(nova_crawl, "SLOT_DIR", tmp_path)
    monkeypatch.setattr(nova_crawl, "MAX_BROWSERS", 2)
    a, b = nova_crawl._slot(0), nova_crawl._slot(0)
    assert a and b and nova_crawl._slot(0) is None
    a.close()
    c = nova_crawl._slot(0)
    assert c is not None
    b.close(); c.close()


def test_fetch_page_falls_back_when_every_browser_is_busy(monkeypatch):
    monkeypatch.setattr(nova_crawl, "check_url", lambda u: u)
    monkeypatch.setattr(nova_crawl, "robots_allowed", lambda u: True)
    monkeypatch.setattr(nova_crawl, "available", lambda: True)
    monkeypatch.setattr(nova_crawl, "_slot", lambda *a: None)
    with pytest.raises(nova_crawl.CrawlUnavailable):
        nova_crawl.fetch_page("https://example.com/")


def test_off_topic_page_is_not_added_but_its_snippet_stays(monkeypatch):
    monkeypatch.setattr(nj, "CRAWL_ON", True)
    junk = "Welcome to My Activity. Sign in to review your search history and videos. " * 20
    out = nj._web_context(RESULTS, 5, fetch=lambda url, n: {"markdown": junk},
                          topic="the history and future of cryptographic systems")
    assert _snippets_only(out) and len(out) == 5


def test_on_topic_rule():
    t = "the history and future of cryptographic systems"
    assert nj._on_topic("Post-quantum cryptography will change enterprise systems.", t)
    assert not nj._on_topic("Your search history isn't available right now.", t)
    assert nj._on_topic("anything at all", "") and nj._on_topic("the transistor era", "transistor")


def test_research_worker_refuses_lan_hops_but_allows_novas_own_services(monkeypatch):
    requests = pytest.importorskip("requests")
    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda self, request, **kw: sent.append(request.url) or "ok")
    nova_research._guard_requests({"192.168.1.2"})
    s = requests.Session()
    assert s.send(requests.Request("GET", "http://192.168.1.2:8888/search?q=x").prepare()) == "ok"   # her search
    with pytest.raises(requests.exceptions.InvalidURL):
        s.send(requests.Request("GET", "http://192.168.1.6:37460/tasks").prepare())                  # a LAN page
    with pytest.raises(requests.exceptions.InvalidURL):
        s.send(requests.Request("GET", "http://127.0.0.1:5432/").prepare())
    assert sent == ["http://192.168.1.2:8888/search?q=x"]
