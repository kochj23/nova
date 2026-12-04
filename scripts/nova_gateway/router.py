"""
nova_gateway.router — ModelRouter class with multi-backend health-checked failover.

Also includes _build_tools_payload() for converting TOOL_REGISTRY to OpenAI format.

Written by Jordan Koch.
"""

import asyncio
import os
import logging
import re
import sys
import time
from pathlib import Path

from nova_gateway.config import (
    OLLAMA_URL, MLX_URL, LLAMACPP_URL, OPENROUTER, ROUTER_URLS,
    is_private_content,
)
from nova_gateway import overload
from nova_gateway import config as _cfg
from nova_gateway.overload import (
    LIMITER, AttemptGate, BackendSaturated, DeadlineExceeded, RetryBudgetExceeded, attempt_timeout,
)

log = logging.getLogger("nova_gateway_v2")

# 2026-12-04: nova_lb is no longer on the chat path — the inference router (one front door) picks nodes now, and the
# emergency direct-Ollama path follows nova_llm_ping's ranking (_ollama_candidates). Kept as a None hook so
# _resolve_backend stays a no-op (and testable).
nova_lb = None

# Protocols nova_lb actually load-balances across multiple nodes for.
_LB_PROTOCOLS = {"ollama", "mlx"}

_THINK_RE = re.compile(r"^.*?</think>\s*", re.DOTALL)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


def _strip_thinking(text: str) -> str:
    """Remove thinking content — handles both <think>...</think> and bare ...></think> patterns."""
    if "</think>" in text:
        cleaned = _THINK_RE.sub("", text).strip()
        if cleaned:
            return cleaned
    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    if cleaned:
        return cleaned
    return text



# ── 2026-09-26: follow nova_llm_ping's ranking (Jordan: "prioritize the LLMs that are actually
# working with models running"). Best node per kind from service_config, cached 60 s; on any
# failure fall back to the static URL from config.py. ─────────────────────────────────────
_RANK_CACHE = {"ts": 0.0, "val": None}
_MLX_ID_CACHE: dict = {}   # base_url -> (model id, ts)

CHAT_MODEL = os.environ.get("NOVA_CHAT_MODEL", "qwen3:8b")   # the model _call_backend asks ollama for
CHAT_NODE_ORDER = os.environ.get("NOVA_CHAT_NODE_ORDER", "192.168.1.6,192.168.1.77,192.168.1.7,192.168.1.125,192.168.1.5,192.168.1.86,192.168.1.252").split(",")
# 2026-10-08: qwen3 thinking is OFF for chat. Measured on the Studio with the real 7.1k-token prompt: think=True
# 5.7-8.5 s (350-420 hidden tokens, and it invented tool calls for "how are you feeling"), think=False 1.3 s. On the
# slower pool nodes the hidden thinking ran past the 45 s timeout — the empty-message "failed mid-request:" errors
# behind the "Something went wrong on my end" replies on 09-26/09-28/10-03. NOVA_CHAT_THINK=1 turns it back on.
# 2026-12-02: chat model is qwen3.5:9b (NOVA_CHAT_MODEL drop-in on .2). It thinks by DEFAULT, so think:false is sent on
# every /api/chat call (Ollama's native switch; on /v1 the equivalent is reasoning_effort="none" — think:false is ignored there).
CHAT_THINK = os.environ.get("NOVA_CHAT_THINK", "0") == "1"
# How many distinct ollama nodes one turn may try before falling through to MLX/llama.cpp.
OLLAMA_TRIES = max(1, int(os.environ.get("NOVA_OLLAMA_TRIES", "2")))
# Whole-route wall-clock budget (s). Every backend attempt gets min(its timeout, what is left), so a slow first node
# can no longer eat the time the fallbacks need (the 10-03 failure spent 2 x 45 s and never reached llama.cpp).
ROUTE_BUDGET_S = float(os.environ.get("NOVA_ROUTE_BUDGET_S", "75"))
# llama.cpp on the Studio runs with n_ctx 8192; the full chat prompt (~7k system + 3k tool schema + history) is a
# guaranteed 400 "exceed_context_size_error" there, which is why it never rescued a turn. It gets a compact request.
LLAMACPP_CTX = int(os.environ.get("NOVA_LLAMACPP_CTX", "8192"))


def _best_url(kind: str, default: str) -> str:
    try:
        import time as _t
        if _t.time() - _RANK_CACHE["ts"] > 60:
            import psycopg2, json as _j
            conn = psycopg2.connect("dbname=nova_ops user=kochj host=pg-primary.digitalnoise.net", connect_timeout=2)
            cur = conn.cursor()
            cur.execute("SELECT value FROM service_config WHERE service='nova_llm_ping' AND key='ranking'")
            row = cur.fetchone(); conn.close()
            v = row[0] if row else None
            _RANK_CACHE["val"] = (v if isinstance(v, dict) else (_j.loads(v) if v else None)); _RANK_CACHE["ts"] = _t.time()
        rows = (_RANK_CACHE["val"] or {}).get(kind) or []
        up = [r for r in rows if r.get("status") == "up" and (kind != "ollama" or r.get("has_chat_model"))]
        # 2026-10-05: prefer a node that already has the chat model RESIDENT (ranking carries /api/ps), and stay on
        # the node we used last turn while it is still up+warm. Chat TTFT p50 was 31.8 s: each turn went to whichever
        # node pinged fastest, usually one where the model had just expired — a reload, not a switch.
        if kind == "ollama":
            # warm nodes in HARDWARE order, not ping order: nova-core2 (.86, AMD iGPU) pinged fastest but timed out at
            # 45 s on a real prompt (15:42 2026-10-05) while the Studio/M4 mini sat idle. Ping latency is not prefill speed.
            order = {ip: i for i, ip in enumerate(CHAT_NODE_ORDER)}
            def _rank(r): return order.get(r["url"].split("//")[-1].split(":")[0], 99)
            warm = sorted([r for r in up if CHAT_MODEL in (r.get("loaded") or [])], key=_rank)
            last = _RANK_CACHE.get("last_ollama")
            if last and any(r["url"] == last for r in warm):
                return last
            if warm:
                _RANK_CACHE["last_ollama"] = warm[0]["url"]; return warm[0]["url"]
        if up:
            return up[0]["url"]
    except Exception:
        pass
    return default

def _ollama_candidates(default: str) -> list:
    """Ordered ollama base URLs to try for one turn: the sticky/best node first (_best_url), then the other
    nodes that have the chat model RESIDENT (hardware order), then any other up node with the model.
    Capped at OLLAMA_TRIES. Never raises; worst case [default]."""
    first = _best_url("ollama", default)
    out = [first]
    try:
        rows = (_RANK_CACHE.get("val") or {}).get("ollama") or []
        up = [r for r in rows if r.get("status") == "up" and r.get("has_chat_model")]
        order = {ip: i for i, ip in enumerate(CHAT_NODE_ORDER)}
        def _rank(r): return order.get(r["url"].split("//")[-1].split(":")[0], 99)
        warm = sorted([r for r in up if CHAT_MODEL in (r.get("loaded") or [])], key=_rank)
        cold = sorted([r for r in up if r not in warm], key=_rank)
        for r in warm + cold:
            if r["url"] not in out:
                out.append(r["url"])
    except Exception:
        pass
    # 2026-10-21 (#3575): no ranking (PG down / stale) used to leave just [default] — one static node. Fall
    # back across the static list so a single dead node never means "no ollama".
    for u in [default] + list(getattr(_cfg, "OLLAMA_URLS", []) or []):
        if u not in out:
            out.append(u)
    return out[:OLLAMA_TRIES]


def _forget_sticky(url: str) -> None:
    """A node that just failed a real request must not stay the sticky choice for the next turn."""
    if _RANK_CACHE.get("last_ollama") == url:
        _RANK_CACHE.pop("last_ollama", None)


def _err(e: Exception) -> str:
    """httpx timeouts stringify to '' — that is why the 09-26..10-03 logs read 'failed mid-request: ' with
    nothing after it. Always name the exception type."""
    msg = str(e).split("\n")[0].strip()
    return f"{type(e).__name__}: {msg}" if msg else type(e).__name__


def _compact_for_small_ctx(msgs: list, max_tokens: int, n_ctx: int) -> list:
    """Fit a chat request into a small context window (llama.cpp n_ctx 8192): keep the system prompt's head and
    the most recent turns, drop tool-role plumbing. ~2.5 chars/token is conservative (English + markdown runs ~4)."""
    budget_chars = int(max(1024, n_ctx - max_tokens - 512) * 2.5)
    system = [m for m in msgs if m.get("role") == "system"][:1]
    rest = [m for m in msgs if m.get("role") in ("user", "assistant")][-6:]
    rest = [{"role": m["role"], "content": (m.get("content") or "")[-2500:]} for m in rest]
    used = sum(len(m["content"]) for m in rest)
    out = []
    if system:
        room = max(800, budget_chars - used)
        out.append({"role": "system", "content": (system[0].get("content") or "")[:room]})
    return out + rest


class ModelRouter:
    """Routes LLM requests through a priority chain of backends with health checking.

    Priority order:
      1. Ollama (localhost:11434) — fastest, GPU-accelerated
      2. MLX LM (localhost:5050) — hot standby, Apple Silicon native
      3. llama.cpp (localhost:11435) — secondary standby
      4. OpenRouter (cloud) — fallback for non-private queries only

    Health is cached for 30 seconds. Failed mid-request calls automatically
    retry on the next backend in the chain.
    """

    # Backend definitions: (name, base_url, health_path, is_local)
    # 2026-12-04 one front door: 'router' = nova_inference_router intent 'chat' (placement-aware, node failover inside);
    # 'router_mlx' = the same routers' 'mlx' intent (MLX is a router backend now); 'ollama' = DEGRADED emergency path,
    # direct to the nodes, used only when no router answers; OpenRouter last and never for private turns.
    # llama.cpp (.6:11435) is retired from the default chain (its launchd job is stopped); the 'llamacpp' branch in
    # _call_backend stays so a config reload can add it back if llama-server is ever started again.
    BACKENDS = [
        ("router",     ROUTER_URLS[0], "/health",          True),
        ("router_mlx", ROUTER_URLS[0], "/health",          True),
        ("ollama",    OLLAMA_URL,   "/api/tags",           True),
        ("openrouter", OPENROUTER,  "/models",             False),
    ]

    # Health cache TTL in seconds
    HEALTH_TTL = 30.0

    def __init__(self):
        # Backend name -> (is_healthy: bool, last_checked: float)
        self._health_cache: dict[str, tuple[bool, float]] = {}
        # Track which backend is currently active for logging
        self._active_backend: str = "unknown"
        # Track transitions for logging
        self._last_logged_backend: str = ""
        # protocol name -> node name currently resolved for it (nova_lb-backed protocols)
        self._last_picked_node: dict[str, str] = {}

    async def _check_health(self, name: str, base_url: str, health_path: str,
                            ctx=None) -> bool:
        """Check backend health via a lightweight HTTP GET. Cached for HEALTH_TTL seconds."""
        now = time.time()
        cached = self._health_cache.get(name)
        if cached and (now - cached[1]) < self.HEALTH_TTL:
            return cached[0]

        # Remember previous state for transition logging
        was_healthy = cached[0] if cached else None

        healthy = False
        try:
            if name == "openrouter":
                # OpenRouter is always "healthy" if we have an API key — just mark True
                # Actual availability is tested when we make the call
                healthy = True
            else:
                http = ctx.http if ctx else None
                if http is None:
                    healthy = False
                else:
                    resp = await http.get(f"{base_url}{health_path}", timeout=5.0)
                    healthy = resp.status_code == 200
        except Exception:
            healthy = False

        # 2026-12-04: the routers are three instances — healthy if ANY answers /health.
        if not healthy and name in ("router", "router_mlx") and ctx is not None and getattr(ctx, "http", None) is not None:
            for alt in (getattr(_cfg, "ROUTER_URLS", None) or ROUTER_URLS):
                if alt == base_url:
                    continue
                try:
                    r = await ctx.http.get(f"{alt}{health_path}", timeout=3.0)
                    if r.status_code == 200:
                        healthy = True
                        break
                except Exception:
                    continue

        # 2026-10-21 (#3575): ollama is a multi-node pool and the call path already tries other nodes, so the
        # backend is healthy if ANY static fallback node answers — one dead node (the 10-13 .86 reboot) must not
        # mark the whole backend down for HEALTH_TTL and push every turn to MLX/llama.cpp.
        if not healthy and name == "ollama" and ctx is not None and getattr(ctx, "http", None) is not None:
            for alt in getattr(_cfg, "OLLAMA_URLS", []) or []:
                if alt == base_url:
                    continue
                try:
                    r = await ctx.http.get(f"{alt}{health_path}", timeout=3.0)
                    if r.status_code == 200:
                        healthy = True
                        break
                except Exception:
                    continue

        self._health_cache[name] = (healthy, now)

        # Log health transitions
        if was_healthy is not None and was_healthy != healthy:
            status = "UP" if healthy else "DOWN"
            log.warning(f"ModelRouter: backend '{name}' transitioned to {status}")

        return healthy

    def invalidate_health(self, name: str):
        """Force re-check on next request (call after a mid-request failure)."""
        self._health_cache.pop(name, None)

    def _resolve_backend(self, name: str, fallback_url: str) -> tuple[str, str | None]:
        """For load-balanced protocols (ollama/mlx), ask nova_lb for the current
        fastest healthy node instead of a hardcoded single host. Falls back to the
        static config URL if nova_lb has nothing (unreachable, no healthy node,
        or this protocol isn't multi-node). Returns (base_url, picked_node_name).
        """
        if name not in _LB_PROTOCOLS or nova_lb is None:
            return fallback_url, None
        try:
            pick = nova_lb.pick_node_shared(protocol=name)
        except Exception as e:
            log.warning(f"ModelRouter: nova_lb pick failed for '{name}': {e}")
            pick = None
        if not pick:
            return fallback_url, None
        return f"http://{pick['ip']}:{pick['port']}", pick["name"]

    async def route(self, messages: list, system: str = "", max_tokens: int = 1024,
                    private: bool = False, tokens: dict = None,
                    model_override: str = "",
                    tools: list = None, raw_response: bool = False,
                    ctx=None, budget_s: float = None, is_retry: bool = False) -> str | dict:
        """Route a chat completion request through the priority chain.

        Args:
            messages: Conversation messages in OpenAI format [{role, content}, ...]
            system: System prompt (prepended as system message)
            max_tokens: Maximum response tokens
            private: If True, never route to OpenRouter (cloud)
            tokens: Dict with API keys (needs 'openrouter' key)
            model_override: Force a specific model name (for Ollama/OpenRouter)
            tools: Optional list of tool definitions in OpenAI function-calling format.
            raw_response: If True, return the full response JSON dict (for tool_calls inspection).
            ctx: GatewayContext instance for accessing shared state.
            budget_s: wall-clock budget for the whole chain (default ROUTE_BUDGET_S). Each attempt's
                timeout is clipped to what is left; when it is spent the chain stops.
            is_retry: this whole call is itself a retry of a failed request (rescue pass, empty follow-up), so even
                its first send spends retry budget (overload.AttemptGate).

        Returns:
            The assistant's response text (str), or full response dict if raw_response=True.

        Raises:
            RuntimeError: If all backends fail.
        """
        tokens = tokens or {}
        errors = []
        deadline = time.time() + (budget_s if budget_s else ROUTE_BUDGET_S)
        # Overload protection (overload.py): one gate per call caps retries (per call + process-wide ratio).
        gate = AttemptGate(is_retry=is_retry)
        if not is_retry:
            overload.RETRY_BUDGET.record_request()
            overload.STATS["requests"] += 1

        for name, static_base_url, health_path, is_local in self.BACKENDS:
            if deadline - time.time() < overload.MIN_ATTEMPT_S + 1:
                errors.append((name, "route budget exhausted"))
                overload.STATS["deadline_exceeded"] += 1
                break
            # Skip cloud backends for private queries
            if not is_local and private:
                continue

            # F5-style: for ollama/mlx, ask nova_lb for the CURRENT fastest healthy
            # node instead of a hardcoded single host. This is the whole point of
            # not depending on one box — a dead .6 no longer means dead inference.
            base_url, picked_node = self._resolve_backend(name, static_base_url)
            if picked_node and picked_node != self._last_picked_node.get(name):
                log.info(f"ModelRouter: '{name}' now routing to node '{picked_node}' ({base_url})")
                self._last_picked_node[name] = picked_node
                # New node for this protocol — its health hasn't been checked yet,
                # don't trust a cached "healthy" that was measured against the OLD host.
                self.invalidate_health(name)

            # Privacy policy enforcement: hard block OpenRouter for sensitive content
            if name == "openrouter" and is_private_content(messages):
                log.warning("Privacy policy: blocked OpenRouter for private content")
                errors.append((name, "privacy policy blocked"))
                # Log to PG for auditing (fire-and-forget)
                if ctx:
                    from nova_gateway.session import log_privacy_block
                    asyncio.create_task(log_privacy_block(ctx, messages))
                continue

            # Skip OpenRouter if no API key
            if name == "openrouter" and not tokens.get("openrouter"):
                continue

            # Check health before attempting
            healthy = await self._check_health(name, base_url, health_path, ctx=ctx)
            if not healthy:
                errors.append((name, "health check failed"))
                continue

            # Attempt the request
            try:
                import time as _time
                _t0 = _time.time()
                result = await self._call_backend(
                    name, base_url, messages, system, max_tokens, tokens,
                    model_override, tools=tools, raw_response=raw_response,
                    ctx=ctx, deadline=deadline, gate=gate,
                )
                _elapsed_ms = int((_time.time() - _t0) * 1000)

                # Log backend transition
                if name != self._last_logged_backend:
                    if self._last_logged_backend:
                        log.info(
                            f"ModelRouter: routed to '{name}' "
                            f"(was: '{self._last_logged_backend}')"
                        )
                    else:
                        log.info(f"ModelRouter: using backend '{name}'")
                    self._last_logged_backend = name

                self._active_backend = name

                # Log inference to PG (fire-and-forget)
                asyncio.ensure_future(self._log_inference(
                    name, model_override, _elapsed_ms, messages, result, ctx
                ))

                return result

            except DeadlineExceeded:
                errors.append((name, "route budget exhausted"))
                overload.STATS["deadline_exceeded"] += 1
                break
            except RetryBudgetExceeded as e:
                # Don't amplify load on a sick fleet: stop here (the caller has its own canned/rescue reply).
                errors.append((name, str(e)))
                log.warning(f"ModelRouter: retry budget denied before '{name}' — stopping chain")
                break
            except BackendSaturated as e:
                # Shed: busy, not broken — keep its health, fall to the next backend.
                errors.append((name, str(e)))
                log.warning(f"ModelRouter: shed '{name}': {e}")
                continue
            except Exception as e:
                # Mid-request failure — invalidate health and try next
                self.invalidate_health(name)
                errors.append((name, _err(e)))
                log.warning(f"ModelRouter: backend '{name}' failed mid-request: {_err(e)}")
                continue

        # All backends failed
        error_summary = "; ".join(f"{n}: {e}" for n, e in errors)
        log.error(f"ModelRouter: ALL backends failed — {error_summary}")
        raise RuntimeError(f"All LLM backends unavailable: {error_summary}")

    async def _call_backend(self, name: str, base_url: str, messages: list,
                            system: str, max_tokens: int, tokens: dict,
                            model_override: str, tools: list = None,
                            raw_response: bool = False, ctx=None, deadline: float = None,
                            gate: AttemptGate = None) -> str | dict:
        """Call a specific backend. All use OpenAI-compatible format.

        Args:
            tools: Optional tool definitions (OpenAI function-calling format).
            raw_response: If True, return the full JSON response dict.
            ctx: GatewayContext for accessing http client.
        """
        http = ctx.http if ctx else None
        if http is None:
            raise RuntimeError(f"HTTP client not available for backend '{name}'")

        msgs = messages
        if system:
            msgs = [{"role": "system", "content": system}] + messages

        def _t(default: float) -> float:
            """Per-attempt timeout clipped to the route budget (DeadlineExceeded below the floor)."""
            return attempt_timeout(deadline, default)

        def _slot(url: str):
            """Per-node concurrency slot + retry-budget spend for one real send."""
            return LIMITER.slot(f"{name}@{url}", gate)

        if name in ("router", "router_mlx"):
            # 2026-12-04 one front door. The router maps the intent to the model (PG nova_inference_router/intents),
            # picks a node where it is PINNED and resident, fails over between nodes itself, never sends a num_ctx or
            # keep_alive that would reload a pin, and forces thinking off for 'chat'. Here we only fail over between
            # router INSTANCES: one that cannot be reached -> the next; a live router that answers an error -> raise,
            # so the chain moves on (another router would try the same nodes).
            import httpx
            mlx = name == "router_mlx"
            if mlx:
                path = "/v1/chat/completions"
                payload = {"model": "mlx", "messages": msgs, "max_tokens": max_tokens, "temperature": 0.7}
            else:
                path = "/api/chat"
                payload = {"model": model_override or _cfg.ROUTER_CHAT_INTENT, "messages": msgs, "stream": False,
                           "options": {"num_predict": max_tokens + (2048 if CHAT_THINK else 0), "temperature": 0.4},
                           "think": CHAT_THINK}
            if tools:
                payload["tools"] = tools
            data, last_exc = None, None
            for rurl in (getattr(_cfg, "ROUTER_URLS", None) or ROUTER_URLS):
                try:
                    with _slot(rurl):
                        # connect timeout 3 s: a black-holed router instance (firewall DROP) must not eat the turn
                        resp = await http.post(f"{rurl}{path}", json=payload, timeout=httpx.Timeout(_t(60), connect=3.0))
                except (DeadlineExceeded, RetryBudgetExceeded):
                    raise
                except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                    last_exc = e
                    log.warning(f"ModelRouter: router {rurl} unreachable ({_err(e)}) — next router")
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"router {rurl} HTTP {resp.status_code}: {(resp.text or '')[:200]}")
                data = resp.json()
                self._last_picked_node[name] = resp.headers.get("X-Nova-Backend", rurl)
                break
            if data is None:
                raise last_exc or RuntimeError("no router answered")
            if mlx:
                m0 = data["choices"][0]["message"]
                if "</think>" in (m0.get("content") or ""):
                    m0["content"] = _strip_thinking(m0["content"])
                if not (m0.get("content") or "").strip() and not m0.get("tool_calls"):
                    raise RuntimeError("empty reply from router mlx")
                return data if raw_response else (m0.get("content") or "").strip()
            msg = data.get("message") or {}
            content = (msg.get("content") or "").strip()
            if not content and not msg.get("tool_calls"):
                raise RuntimeError(f"empty reply via router (node {resp.headers.get('X-Nova-Backend')}, "
                                   f"done_reason={data.get('done_reason')})")
            if "</think>" in content:
                content = _strip_thinking(content)
            if raw_response:
                oai_msg = {"role": "assistant", "content": content}
                if msg.get("tool_calls"):
                    oai_msg["tool_calls"] = msg["tool_calls"]
                return {"choices": [{"message": oai_msg, "finish_reason": "stop"}]}
            return content

        elif name == "ollama":
            # DEGRADED emergency path (2026-12-04): only reached when no router answered. Native API, thinking off.
            model = model_override or CHAT_MODEL   # 2026-09-18: 30b only on wedged .6 / cold .77; 8b is reliable on the working nodes
            payload = {
                "model":   model,
                "messages": msgs,
                "options": {"num_predict": max_tokens + (2048 if CHAT_THINK else 0), "temperature": 0.4},
                "think":   CHAT_THINK,
                "stream":  False,
            }
            if tools:
                payload["tools"] = tools
            # 2026-10-08: one dead/slow node no longer fails the turn — try the next node holding the chat model
            # before falling through to MLX. The first try keeps most of the budget; later tries get the rest.
            data, last_exc, sent = None, None, 0
            for node_url in _ollama_candidates(base_url):
                try:
                    tmo = _t(40 if sent == 0 else 30)
                    with _slot(node_url):
                        sent += 1
                        resp = await http.post(f"{node_url}/api/chat", json=payload, timeout=tmo)
                    resp.raise_for_status()
                    data = resp.json()
                    _m = data.get("message") or {}
                    if not (_m.get("content") or "").strip() and not _m.get("tool_calls"):
                        # 2026-12-02 (chat -> qwen3.5:9b): an empty reply is a failed attempt, not an answer. With
                        # thinking on, qwen3.5/gemma4 spend num_predict on hidden reasoning and stop with
                        # done_reason=length and no content — try the next node rather than send Jordan nothing.
                        last_exc = RuntimeError(f"empty reply from {node_url} (done_reason={data.get('done_reason')}, "
                                                f"thinking_chars={len(_m.get('thinking') or '')})")
                        log.warning(f"ModelRouter: {last_exc} — trying next node")
                        data = None
                        continue
                    break
                except (DeadlineExceeded, RetryBudgetExceeded):
                    raise
                except BackendSaturated as e:
                    last_exc = e        # busy node: shed, try the next one (nothing was sent)
                    continue
                except Exception as e:
                    last_exc = e
                    _forget_sticky(node_url)
                    log.warning(f"ModelRouter: ollama node {node_url} failed ({_err(e)}) — trying next node")
            if data is None:
                raise last_exc or RuntimeError("no ollama node answered")
            msg = data.get("message", {})
            content = (msg.get("content") or "").strip()
            if "</think>" in content:          # think=False: a stray inline block must not reach Jordan
                content = _strip_thinking(content)
            if raw_response:
                tool_calls = msg.get("tool_calls")
                oai_msg = {"role": "assistant", "content": content}
                if tool_calls:
                    oai_msg["tool_calls"] = tool_calls
                return {"choices": [{"message": oai_msg, "finish_reason": "stop"}]}
            return content

        elif name == "mlx":
            base_url = _best_url("mlx", base_url)
            # MLX LM Server — OpenAI-compatible. 2026-10-04: the 32B both MLX servers are started with has a
            # PATH id that differs per box (Studio /Volumes/Data/..., mini its home dir). Ask the server and match
            # by name; asking for any other id forces an 18 GB model swap on a single-threaded server (that is
            # what wedged MLX for weeks). Cached 60 s per base_url.
            mlx_model = model_override
            if not mlx_model:
                try:
                    _c = _MLX_ID_CACHE.get(base_url)
                    if not _c or time.time() - _c[1] > 60:
                        _r = await http.get(f"{base_url}/v1/models", timeout=5.0)
                        _ids = [m.get("id") for m in _r.json().get("data", [])]
                        _c = (next((i for i in _ids if "qwen2.5-32b-4bit" in (i or "")), _ids[0] if _ids else None), time.time())
                        _MLX_ID_CACHE[base_url] = _c
                    mlx_model = _c[0]
                except Exception:
                    mlx_model = None
            payload = {
                "model":      mlx_model or "/Volumes/Data/mlx-models/qwen2.5-32b-4bit",
                "messages":   msgs,
                "max_tokens": max_tokens,
                "temperature": 0.7,
                # Qwen3 MLX servers: no hidden reasoning in chat (ignored by models without the switch).
                "chat_template_kwargs": {"enable_thinking": False},
            }
            if tools:
                payload["tools"] = tools
            tmo = _t(45)
            with _slot(base_url):
                resp = await http.post(f"{base_url}/v1/chat/completions", json=payload, timeout=tmo)
            resp.raise_for_status()
            data = resp.json()
            try:
                m0 = data["choices"][0]["message"]
                if "</think>" in (m0.get("content") or ""):
                    m0["content"] = _strip_thinking(m0["content"])
            except Exception:
                pass
            if raw_response:
                return data
            msg = data["choices"][0]["message"]
            return (msg.get("content") or msg.get("thinking") or "").strip()

        elif name == "llamacpp":
            # llama.cpp server — OpenAI-compatible, n_ctx 8192. It is the last local rescue, so it gets a
            # request that FITS: no tool schema (~3k tokens), trimmed system prompt, last few turns. A rescued
            # turn answers without tools rather than not at all.
            payload = {
                "messages":   _compact_for_small_ctx(msgs, max_tokens, LLAMACPP_CTX),
                "max_tokens": max_tokens,
                "temperature": 0.7,
            }
            tmo = _t(45)
            with _slot(base_url):
                resp = await http.post(f"{base_url}/v1/chat/completions", json=payload, timeout=tmo)
                if resp.status_code == 400 and "exceed" in (getattr(resp, "text", "") or ""):
                    # token-dense text beat the chars/token estimate — halve the window once and retry
                    payload["messages"] = _compact_for_small_ctx(msgs, max_tokens, LLAMACPP_CTX // 2)
                    resp = await http.post(f"{base_url}/v1/chat/completions", json=payload, timeout=_t(45))
            resp.raise_for_status()
            data = resp.json()
            try:
                m0 = data["choices"][0]["message"]
                m0["content"] = _strip_thinking((m0.get("content") or "").strip())
            except Exception:
                pass
            if raw_response:
                return data
            return data["choices"][0]["message"]["content"].strip()

        elif name == "openrouter":
            api_key = tokens.get("openrouter", "")
            model = model_override or "qwen/qwen3-235b-a22b-2507"
            payload = {
                "model":      model,
                "messages":   msgs,
                "max_tokens": max_tokens,
                "temperature": 0.7,
            }
            if tools:
                payload["tools"] = tools
            tmo = _t(120)
            with _slot(base_url):
                resp = await http.post(
                    f"{base_url}/chat/completions",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "HTTP-Referer": "https://nova.digitalnoise.net",
                    },
                    timeout=tmo,
                )
            resp.raise_for_status()
            data = resp.json()
            if raw_response:
                return data
            return data["choices"][0]["message"]["content"].strip()

        else:
            raise ValueError(f"Unknown backend: {name}")

    # Default model name per backend, mirrors the literals in _call_backend.
    # Lets inference_latency.model carry a real, groupable name for Grafana
    # instead of the placeholder "default".
    _DEFAULT_MODELS = {
        "router":     CHAT_MODEL,
        "router_mlx": "qwen2.5-32b-4bit",
        "ollama":     CHAT_MODEL,
        "mlx":        "qwen2.5-32b-4bit",
        "llamacpp":   "llamacpp",
        "openrouter": "qwen/qwen3-235b-a22b-2507",
    }

    async def _log_inference(self, backend: str, model: str, total_ms: int,
                             messages: list, result, ctx=None):
        """Log inference request to PG inference_latency table (fire-and-forget)."""
        try:
            import psycopg2
            # Resolve the real model name: explicit override > backend default.
            model_name = model or self._DEFAULT_MODELS.get(backend, "default")
            # Prefer exact token usage from a raw API response; else estimate.
            prompt_tokens = completion_tokens = None
            if isinstance(result, dict):
                usage = result.get("usage") or {}
                prompt_tokens = usage.get("prompt_tokens")
                completion_tokens = usage.get("completion_tokens")
            if prompt_tokens is None:
                prompt_tokens = sum(len(m.get("content", "").split()) for m in messages) * 1.3
            if completion_tokens is None:
                completion_tokens = len(str(result).split()) * 1.3 if result else 0
            conn = psycopg2.connect("dbname=nova_ops user=kochj host=pg-primary.digitalnoise.net", connect_timeout=3)
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO inference_latency ("timestamp", backend, model, prompt_tokens, completion_tokens, ttft_ms, total_ms, status)
                VALUES (NOW(), %s, %s, %s, %s, NULL, %s, 'ok')
            """, (backend, model_name, int(prompt_tokens), int(completion_tokens), total_ms))
            conn.close()
        except Exception:
            pass

    @property
    def active_backend(self) -> str:
        return self._active_backend

    async def status(self, ctx=None) -> dict:
        """Return current health status of all backends (for health API)."""
        # 2026-09-24: /health must never block on backend probes. The fleet checker times out
        # at 5s and this used to await up to 4 serial 5s probes on every cache expiry, so the
        # gateway was logged "down" ~25% of the time while answering chat fine. Serve the cache;
        # refresh stale entries in the background (the chat path still probes inline as before).
        result = {}
        for name, base_url, health_path, is_local in self.BACKENDS:
            cached = self._health_cache.get(name)
            if cached and (time.time() - cached[1]) < self.HEALTH_TTL:
                healthy = cached[0]
            else:
                asyncio.ensure_future(self._check_health(name, base_url, health_path, ctx=ctx))
                healthy = cached[0] if cached else False
            cached = self._health_cache.get(name)
            result[name] = {
                "healthy": healthy,
                "is_local": is_local,
                "last_checked": cached[1] if cached else None,
            }
        result["active"] = self._active_backend
        return result


def build_tools_payload(tool_registry: dict) -> list[dict]:
    """Convert TOOL_REGISTRY into OpenAI function-calling format for LLM requests."""
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": defn["description"],
                "parameters": {
                    "type": "object",
                    "properties": defn["parameters"],
                    "required": defn.get("required", []),
                },
            },
        }
        for name, defn in tool_registry.items()
    ]
