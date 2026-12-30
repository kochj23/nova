#!/bin/bash
# install_research_tools.sh — reproducible install of Nova's on-demand research tools.
#
#   ~/research-venv        Crawl4AI (clean markdown from public pages) + GPT Researcher (cited reports)
#   ~/research-venv-storm  Stanford STORM (knowledge-storm). Separate venv: it pins dspy_ai==2.4.9 and an
#                          old litellm, which fight GPT Researcher's dependency tree.
#
# Versions are pinned (vetted 2026-12-30). Nothing here needs sudo: Playwright downloads its own
# Chromium into ~/.cache/ms-playwright. If Chromium then fails to start for a missing system
# library, `playwright install-deps chromium` (sudo) is the fix; that is a deliberate manual step.
#
# Usage: install_research_tools.sh [crawl|storm|all]      Written by Jordan Koch.
set -euo pipefail

CRAWL4AI=0.9.7           # Apache-2.0, released 2026-12-24
GPT_RESEARCHER=0.17.0    # MIT/Apache-2.0, released 2026-11-09
KNOWLEDGE_STORM=1.1.1    # MIT, released 2025-09-29 (upstream quiet since: watch for rot)

PY="${NOVA_RESEARCH_PYTHON:-python3}"
what="${1:-all}"

if [ "$what" = crawl ] || [ "$what" = all ]; then
    V="$HOME/research-venv"
    [ -d "$V" ] || "$PY" -m venv "$V"
    "$V/bin/pip" install -q --upgrade pip
    "$V/bin/pip" install -q "crawl4ai==$CRAWL4AI" "gpt-researcher==$GPT_RESEARCHER" pytest   # pytest: scripts/tests/test_nova_research_tools.py
    "$V/bin/python" -m playwright install chromium
    "$V/bin/pip" freeze > "$V/requirements.lock"
    echo "research-venv ready: $("$V/bin/pip" list 2>/dev/null | grep -iE '^(crawl4ai|gpt-researcher|playwright) ' | tr -s ' ' | tr '\n' ';')"
fi

if [ "$what" = storm ] || [ "$what" = all ]; then
    V="$HOME/research-venv-storm"
    [ -d "$V" ] || "$PY" -m venv "$V"
    "$V/bin/pip" install -q --upgrade pip
    "$V/bin/pip" install -q "knowledge-storm==$KNOWLEDGE_STORM"
    "$V/bin/pip" freeze > "$V/requirements.lock"
    echo "research-venv-storm ready: $("$V/bin/pip" list 2>/dev/null | grep -iE '^(knowledge-storm|dspy-ai|litellm) ' | tr -s ' ' | tr '\n' ';')"
fi
