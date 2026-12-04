#!/usr/bin/env python3
"""
nova_intent_router.py — RETIRED 2026-12-04. Use nova_llm.py (the one client for the inference-router front door).

Its task -> model table moved to nova_llm.TASK_INTENTS (task -> router intent) and the router's PG config
(service_config nova_inference_router/intents: intent -> model). Its callers (nova_inference_queue, nova_dream_movie,
nova_filter_pipeline) were migrated to nova_llm. This shim keeps old imports working; it calls nothing itself and
never sends num_ctx (the old module sent up to 131072, which spawned second runners = reloads of pinned models).
The original is in git history (and /Volumes/Data/AI/model-eval/routing-backup-20261204/nova_intent_router.py.orig).
"""
import sys
from enum import Enum

import nova_llm
from nova_llm import route  # noqa: F401 — same result dict as the old route()


class Backend(Enum):
    LOCAL = "local"
    CLOUD = "cloud"


INTENT_MAP = {t: (Backend.LOCAL, i, nova_llm.privacy(t)) for t, i in nova_llm.TASK_INTENTS.items()}
INTENT_MAP.update({"image_generation": (Backend.LOCAL, "", "normal"), "generate_image": (Backend.LOCAL, "", "normal")})
CLOUD_INTENTS = frozenset()
PRIVATE_INTENTS = frozenset(nova_llm.PRIVATE_TASKS)
SENSITIVE_INTENTS = frozenset(nova_llm.SENSITIVE_TASKS)
VOICE_INTENTS = frozenset({"conversation", "realtime_chat", "slack_reply", "slack_post", "herd_outreach"})


def query_local(prompt, model_key="mlx_general", intent="", system=None, options=None, **_):
    """Old signature; routed by intent through the front door."""
    return route(intent or model_key, prompt, system=system, options=options)


if __name__ == "__main__":
    print("nova_intent_router.py is retired — use: python3 nova_llm.py --intent <fast|chat|heavy|code|...> 'prompt'",
          file=sys.stderr)
    sys.exit(2)
