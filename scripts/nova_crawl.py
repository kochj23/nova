#!/usr/bin/env python3
"""nova_crawl.py — clean markdown from ONE public web page, via Crawl4AI.

    fetch_markdown(url) -> str        # article text as markdown, boilerplate pruned
    nova_crawl.py <url> [--max-chars N] [--json]

Why: nova_browser_service returns the page's inner text (menus, cookie bars and all). Crawl4AI
renders the page in headless Chromium and prunes navigation/boilerplate into markdown a model
can read. Crawl4AI lives in its own venv (~/research-venv, scripts/install_research_tools.sh);
this module is stdlib and runs under any Python, handing the render to that venv in a
subprocess. No venv on this node -> CrawlUnavailable, and callers fall back to what they had.

Boundaries (this takes URLs that came from the web or from a model, so it is an SSRF boundary):
  * http/https only, no credentials in the URL, public addresses only. The check resolves DNS
    (nova_browser_service.validate_url, the same rule the browser service uses) and is applied
    to the URL asked for, to every request the page makes (redirects, frames, scripts) and to
    the final URL.
  * robots.txt is honoured (a site that cannot be asked is treated as allowing).
  * 45 s wall clock, output capped (default 60k chars, hard cap 400k), GET only, fresh browser
    context, no cookies kept, images/media/fonts skipped.
  * Page text is untrusted: fetch_gated() passes it through nova_untrusted like every other
    web text that reaches a model.

Written by Jordan Koch.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
import urllib.robotparser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

VENV_PY = Path(os.environ.get("NOVA_RESEARCH_VENV", str(Path.home() / "research-venv"))) / "bin" / "python"
USER_AGENT = "NovaCrawl/1.0 (+https://nova.digitalnoise.net/)"
TIMEOUT_S = 45
PAGE_TIMEOUT_MS = 20_000            # one page load; up to four selector passes share TIMEOUT_S
MIN_ARTICLE_CHARS = 400            # an <article>/<main> shorter than this is not the article
DEFAULT_CHARS = 60_000
MAX_CHARS_CAP = 400_000
MAX_BROWSERS = int(os.environ.get("NOVA_CRAWL_MAX", "2"))   # headless browsers at once on this node
SLOT_WAIT_S = 30                    # wait this long for a free one, then the caller falls back
SLOT_DIR = Path(os.environ.get("NOVA_CRAWL_SLOT_DIR", "/tmp"))


class CrawlRefused(ValueError):
    """The URL is not one we fetch (scheme, private address, robots.txt)."""


class RobotsRefused(CrawlRefused):
    """robots.txt asks us not to fetch this page. Do not route around it with another fetcher."""


class CrawlUnavailable(RuntimeError):
    """Crawl4AI cannot run here (no venv on this node) or the fetch failed. Fall back."""


def check_url(url: str) -> str:
    """Return the URL if it is a public http(s) page; raise CrawlRefused otherwise."""
    from nova_browser_service import validate_url      # one rule for every fetcher
    ok, why = validate_url(url)
    if not ok:
        raise CrawlRefused(why)
    return url


def robots_allowed(url: str, opener=None) -> bool:
    """robots.txt for our user agent. Unreachable or missing robots.txt = allowed (the convention)."""
    u = urllib.parse.urlsplit(url)
    rp = urllib.robotparser.RobotFileParser()
    try:
        req = urllib.request.Request(f"{u.scheme}://{u.netloc}/robots.txt", headers={"User-Agent": USER_AGENT})
        with (opener or urllib.request.urlopen)(req, timeout=8) as r:
            if getattr(r, "status", 200) >= 400:
                return True
            rp.parse(r.read(500_000).decode("utf-8", "replace").splitlines())
    except Exception:
        return True
    return rp.can_fetch(USER_AGENT, url)


def available() -> bool:
    return VENV_PY.exists()


def _slot(wait_s: float = SLOT_WAIT_S):
    """An open, locked slot file (hold it for the crawl; closing releases it), or None when all
    MAX_BROWSERS are busy for wait_s. flock, so a killed crawl frees its slot by dying.
    ponytail: per-node file locks; a catch-up of many articles queues here and the late ones
    fall back to what they had before."""
    import fcntl
    import time
    deadline = time.time() + wait_s
    while True:
        for i in range(MAX_BROWSERS):
            f = open(SLOT_DIR / f"nova-crawl-slot-{i}.lock", "w")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return f
            except OSError:
                f.close()
        if time.time() >= deadline:
            return None
        time.sleep(0.5)


def fetch_markdown(url: str, max_chars: int = DEFAULT_CHARS) -> str:
    """Markdown of one public page. CrawlRefused = do not fetch this at all;
    CrawlUnavailable = could not, use another fetcher."""
    return fetch_page(url, max_chars)["markdown"]


def fetch_page(url: str, max_chars: int = DEFAULT_CHARS) -> dict:
    """{"url", "title", "markdown", "links": [{"text", "href"}]} for one public page."""
    check_url(url)
    if not robots_allowed(url):
        raise RobotsRefused("robots.txt disallows this page")
    if not available():
        raise CrawlUnavailable(f"no research venv at {VENV_PY.parent.parent}")
    max_chars = max(500, min(int(max_chars), MAX_CHARS_CAP))
    slot = _slot()
    if slot is None:
        raise CrawlUnavailable(f"{MAX_BROWSERS} crawls already running on this node")
    try:
        r = subprocess.run([str(VENV_PY), str(Path(__file__).resolve()), "--worker", url],
                           capture_output=True, text=True, timeout=TIMEOUT_S + 15,
                           cwd=str(Path(__file__).parent))
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:
        raise CrawlUnavailable(f"crawl failed: {str(e)[:160]}") from e
    finally:
        slot.close()
    if not out.get("ok"):
        if out.get("refused"):
            raise CrawlRefused(out.get("error", "refused"))
        raise CrawlUnavailable(out.get("error", "crawl failed"))
    out["markdown"] = out["markdown"][:max_chars]
    return out


def fetch_gated(url: str, max_chars: int = DEFAULT_CHARS) -> dict:
    """fetch_page() with the text passed through nova_untrusted, for anything that reaches a
    model. Adds "verdict"; hostile -> markdown is ''."""
    page = fetch_page(url, max_chars)
    import nova_untrusted
    text, page["verdict"] = nova_untrusted.gate(page["markdown"], "web page")
    page["markdown"] = text or ""
    return page


# ── Worker: runs INSIDE the research venv ────────────────────────────────────

def _worker(url: str) -> dict:
    import asyncio
    from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
    from crawl4ai.content_filter_strategy import PruningContentFilterLXML
    from crawl4ai.markdown_generation_strategy import DefaultMarkdownGenerator
    from nova_browser_service import validate_url

    blocked: list[str] = []

    async def guard(page, context=None, **kw):
        # Every request the page makes is held to the same rule as the first URL: a public page
        # that redirects or frames a LAN address gets that request aborted, not followed.
        async def on_route(route):
            req = route.request
            if req.resource_type in ("image", "media", "font"):
                return await route.abort()
            if not req.url.startswith(("http://", "https://")):
                return await route.continue_()            # data:, blob:, about:
            if not validate_url(req.url)[0]:
                blocked.append(req.url[:120])
                return await route.abort()
            # Playwright does not re-route a redirect hop, so the browser would follow a public
            # page's 302 straight to a LAN address. Fetch without following, check where it
            # points, and only then hand the response to the page (which re-requests the target
            # through this same guard).
            try:
                resp = await route.fetch(max_redirects=0)
            except Exception:
                return await route.abort()
            loc = resp.headers.get("location")
            if 300 <= resp.status < 400 and loc:
                target = urllib.parse.urljoin(req.url, loc)
                if target.startswith(("http://", "https://")) and not validate_url(target)[0]:
                    blocked.append(target[:120])
                    return await route.abort()
            await route.fulfill(response=resp)
        await page.route("**/*", on_route)
        return page

    async def go():
        # Same trick as nova_browser_service: the article lives in <article>/<main> when a site
        # has one, so try those first and fall back to the whole page. Then prune what is left.
        gen = DefaultMarkdownGenerator(
            content_filter=PruningContentFilterLXML(threshold=0.48, threshold_type="dynamic",
                                                    min_word_threshold=8),
            options={"ignore_links": True, "ignore_images": True})
        async with AsyncWebCrawler(config=BrowserConfig(headless=True, verbose=False,
                                                        user_agent=USER_AGENT)) as crawler:
            crawler.crawler_strategy.set_hook("on_page_context_created", guard)
            res = None
            for sel in ("article", "main", "[role=main]", None):
                cfg = CrawlerRunConfig(
                    cache_mode=CacheMode.BYPASS, verbose=False, css_selector=sel,
                    page_timeout=PAGE_TIMEOUT_MS,
                    excluded_tags=["nav", "footer", "aside", "form", "header"],
                    markdown_generator=gen)
                res = await crawler.arun(url=url, config=cfg)
                md = getattr(res, "markdown", None)
                if not getattr(res, "success", False) or len(getattr(md, "fit_markdown", "") or "") >= MIN_ARTICLE_CHARS:
                    break
            return res

    try:
        res = asyncio.run(asyncio.wait_for(go(), timeout=TIMEOUT_S))
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"timed out after {TIMEOUT_S}s"}
    final = getattr(res, "redirected_url", None) or getattr(res, "url", url)
    if not validate_url(final)[0]:
        return {"ok": False, "refused": True, "error": "page redirected to a non-public address",
                "blocked_requests": blocked[:10]}
    if not getattr(res, "success", False):
        if blocked:                          # the navigation itself was aimed at a non-public address
            return {"ok": False, "refused": True, "error": "page redirected to a non-public address"}
        return {"ok": False, "error": (getattr(res, "error_message", "") or "crawl failed")[:200]}
    md = res.markdown
    text = (getattr(md, "fit_markdown", None) or getattr(md, "raw_markdown", None) or str(md or "")).strip()
    if len(text) < 200:                      # the pruner ate a short page: raw is the honest answer
        text = (getattr(md, "raw_markdown", None) or text).strip()
    links = []
    for group in ("internal", "external"):
        for l in (getattr(res, "links", None) or {}).get(group, []):
            href, label = l.get("href", ""), " ".join((l.get("text") or "").split())[:80]
            if href.startswith(("http://", "https://")) and label:
                links.append({"text": label, "href": href})
    title = ((getattr(res, "metadata", None) or {}).get("title") or "")[:200]
    return {"ok": True, "url": final, "title": title, "markdown": text[:MAX_CHARS_CAP],
            "links": links[:40], "blocked_requests": blocked[:10]}


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        try:
            out = _worker(sys.argv[2])
        except Exception as e:               # the parent reads one JSON line, never a traceback
            out = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        print("\n" + json.dumps(out))
        return 0
    import argparse
    ap = argparse.ArgumentParser(description="Clean markdown from one public web page (Crawl4AI).")
    ap.add_argument("url")
    ap.add_argument("--max-chars", type=int, default=DEFAULT_CHARS)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        md = fetch_markdown(a.url, a.max_chars)
    except (CrawlRefused, CrawlUnavailable) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 2
    print(json.dumps({"url": a.url, "chars": len(md), "markdown": md}) if a.json else md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
