#!/usr/bin/env python3
"""
nova_llm.py — the one client for Nova's LLM front door (nova_inference_router, :37475).

Every script asks for an INTENT, never a model on a node:

    import nova_llm
    text = nova_llm.chat("Summarise this ...", system="You are Nova.", intent="background", max_tokens=300)

Intents (the router maps them to models from PG service_config nova_inference_router/intents, and to nodes from
nova_model_warm/placement — a model swap is a config edit, not a code change):

    fast        gemma4:e4b, thinking off          — labels, yes/no, short classification
    chat        qwen3.5:9b, thinking off          — Nova's gateway chat
    background  qwen3.5:9b, thinking off          — organs / reflection jobs (kept on non-chat nodes first)
    heavy       glm-4.7-flash, thinking off       — quality general text
    code        qwen3-coder:30b                   — code review / generation
    voice       nova:latest                       — Nova's persona voice
    reason      deepseek-r1:8b                    — chain-of-thought (thinking allowed)
    vision      qwen3-vl:4b                       — images
    embed       nomic-embed-text                  — embeddings
    big         gpt-oss:120b                      — the largest local model
    mlx         MLX qwen2.5-32b (OpenAI /v1 only)

A concrete model name still works ("qwen2.5vl:3b"): the router sends it only to a node where it is pinned.

Failover: the router runs on .2, .86 and .10. chat() tries them in order (NOVA_ROUTERS overrides) and returns the first
non-empty reply, or "" when every router failed — the same contract the organs' old per-node loops had. Nothing here
talks to Ollama directly; the gateway keeps its own emergency direct-Ollama path for when every router is down.

Also folded in from the retired nova_intent_router.py: TASK_INTENTS (fine-grained task names -> router intent +
privacy level) and route(), a drop-in for nova_intent_router.route()'s result dict. Every intent is local; nothing
here can reach a cloud model.

Written by Jordan Koch.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROUTERS = [u.strip().rstrip("/") for u in os.environ.get(
    "NOVA_ROUTERS", "http://192.168.1.2:37475,http://192.168.1.86:37475,http://192.168.1.10:37475").split(",") if u.strip()]

INTENTS = ("fast", "chat", "background", "heavy", "code", "voice", "reason", "vision", "embed", "big", "mlx")

# ── Task name -> (router intent, privacy) — folded from nova_intent_router.INTENT_MAP (2026-12-02) ──────────────────
# privacy: "private" (personal data; local-only, hard-fail), "sensitive" (local-only, soft-fail), "normal".
# Every router intent is local, so privacy only changes the error wording — nothing can fall back to a cloud model.
_T = {
    # conversation-class tasks were the old 'conversation' pool (qwen3:30b-a3b) -> heavy (glm-4.7-flash since 2026-12-02)
    "heavy":  "conversation realtime_chat slack_reply slack_post herd_outreach document_query rag_lookup "
              "document_summary research_topic long_document long_analysis research personal_query",
    # mlx_general tasks stay on the MLX 32B (the router translates /api/chat to MLX's /v1 for them)
    "mlx":    "memory_write memory_consolidation email_recall email_memory email_reply summarize_email_thread "
              "health_summary health_ingest imessage_read imessage_compose homekit_summary slack_summary log_analysis "
              "relationship_tracker dream_journal creative_writing haiku_generate nightly_report_gen morning_brief_gen "
              "weekly_review deep_analysis text_summary summarize_text summarize_news_batch news_summary github_digest "
              "git_summary data_extraction metrics_summary software_inventory alert_generate supply_chain_report",
    "reason": "memory_recall memory_query memory_search personal_memory health_query health_trend health_alert "
              "architecture security_analysis threat_analysis logic_check reasoning",
    "vision": "face_recognition face_identify camera_analysis vision_analysis image_describe",
    "fast":   "classify tag_content yes_no quick_lookup format_output quick greeting acknowledgement command time_query "
              "system_status",
    "code":   "code_review code_generation debug swift_code swift_review coding",
}
TASK_INTENTS = {task: intent for intent, tasks in _T.items() for task in tasks.split()}
PRIVATE_TASKS = frozenset(("memory_recall memory_query memory_search personal_memory memory_write memory_consolidation "
                           "email_recall email_memory email_reply summarize_email_thread health_query health_summary "
                           "health_trend health_alert health_ingest face_recognition face_identify imessage_read "
                           "imessage_compose").split())
SENSITIVE_TASKS = frozenset(("homekit_summary camera_analysis vision_analysis slack_summary log_analysis "
                             "relationship_tracker").split())

_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)
_DOWN = {}          # router url -> monotonic time until which it is tried LAST (it just failed to connect / timed out)
DOWN_S = 60


def _order(routers):
    """Routers in configured order, except ones that just failed go last (a long-lived caller stops paying the
    timeout of a dead or black-holed instance on every call)."""
    now = time.monotonic()
    return sorted(routers, key=lambda u: _DOWN.get(u, 0) > now)


def _mark_down(base, exc):
    if not isinstance(exc, urllib.error.HTTPError):
        _DOWN[base] = time.monotonic() + DOWN_S


def router_intent(name: str) -> str:
    """Router intent for an intent OR a task name ('code_review' -> 'code'). Unknown names -> 'heavy' (local)."""
    name = (name or "").strip()
    if name in INTENTS:
        return name
    return TASK_INTENTS.get(name, "heavy")


def privacy(task: str) -> str:
    return "private" if task in PRIVATE_TASKS else "sensitive" if task in SENSITIVE_TASKS else "normal"


def _strip(text: str) -> str:
    text = text or ""
    if "</think>" in text:
        text = _THINK_RE.sub("", text)
        if "</think>" in text:                    # bare "...</think>" (template opened the block)
            text = text.split("</think>", 1)[1]
    return text.strip()


def post(path: str, payload: dict, timeout: float = 120, routers=None):
    """POST to the first router that answers 2xx. Returns (json, router_url, backend) or raises the last error.
    4xx from a router is final (bad request / unknown intent); connection errors and 5xx try the next router."""
    last = None
    for base in _order(routers or ROUTERS):
        try:
            req = urllib.request.Request(base + path, method="POST", data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                backend = getattr(r, "headers", {}).get("X-Nova-Backend", "") if hasattr(r, "headers") else ""
                return json.load(r), base, backend
        except urllib.error.HTTPError as e:
            last = e
            if 400 <= e.code < 500:
                raise
        except Exception as e:  # noqa: BLE001 — any transport failure: next router
            last = e
            _mark_down(base, e)
    raise last or RuntimeError("no router configured")


def chat(prompt: str = "", system: str = None, *, intent: str = "chat", model: str = None, messages: list = None,
         max_tokens: int = 512, temperature: float = 0.4, timeout: float = 120, think: bool = False,
         fmt=None, routers=None) -> str:
    """One chat completion through the front door. First non-empty reply across the routers, else ''."""
    msgs = list(messages or [])
    if not msgs:
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
    body = {"model": model or router_intent(intent), "stream": False, "messages": msgs,
            "options": {"temperature": temperature, "num_predict": max_tokens}}
    if not think:
        body["think"] = False
    if fmt is not None:
        body["format"] = fmt
    for base in _order(routers or ROUTERS):
        try:
            req = urllib.request.Request(base + "/api/chat", method="POST", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = _strip((json.load(r).get("message") or {}).get("content", ""))
            if out:
                return out
        except Exception as e:  # noqa: BLE001 — next router
            _mark_down(base, e)
            continue
    return ""


def embed(text: str, *, intent: str = "embed", timeout: float = 60, routers=None) -> list:
    """Embedding vector through the router ([] on failure)."""
    try:
        data, _, _ = post("/api/embeddings", {"model": router_intent(intent), "prompt": text}, timeout, routers)
        return data.get("embedding") or []
    except Exception:  # noqa: BLE001
        return []


def route(intent: str, prompt: str, system: str = None, session_id: str = None, model: str = None,
          options: dict = None, **_ignored) -> dict:
    """Drop-in for the retired nova_intent_router.route(): same result keys, served by the inference router."""
    rint = router_intent(intent)
    priv = privacy(intent)
    if intent in ("image_generation", "generate_image"):
        return {"success": True, "response": "(image generation routed to SwarmUI — not an LLM task)",
                "backend": "swarmui", "model": "sdxl/juggernaut", "source": "local", "intent": intent, "privacy": priv}
    opts = dict(options or {})
    opts.pop("num_ctx", None)                      # server default only (a different num_ctx spawns a new runner)
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    body = {"model": model or rint, "stream": False, "messages": msgs, "options": opts}
    if rint != "reason":
        body["think"] = False
    try:
        data, base, backend = post("/api/chat", body, timeout=600)
        text = _strip((data.get("message") or {}).get("content", ""))
        ok = bool(text)
        res = {"success": ok, "response": text, "backend": f"router:{backend or base}", "model": data.get("model", rint),
               "source": "local", "intent": intent, "privacy": priv}
        if not ok:
            res["error"] = "empty reply"
        return res
    except Exception as e:  # noqa: BLE001
        msg = f"Local LLM unavailable for intent '{intent}' ({type(e).__name__}: {e})."
        if priv == "private":
            msg += " This intent contains personal data and will NEVER be sent to cloud."
        return {"success": False, "response": "", "error": msg, "backend": "router", "model": rint,
                "source": "local", "intent": intent, "privacy": priv}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Ask Nova's inference router by intent.")
    ap.add_argument("--intent", default="fast")
    ap.add_argument("prompt", nargs="*", default=["Say hello in five words."])
    a = ap.parse_args()
    out = chat(" ".join(a.prompt), intent=a.intent, max_tokens=200)
    print(out or "(no reply)")
    sys.exit(0 if out else 1)
