#!/usr/bin/env python3
"""
mlx_server_guard.py — run mlx_lm.server, but EXIT when one of its worker threads dies.

Why (nova-core10 outage, 2026-11-12 .. 2026-12-17): mlx_lm.server generates on ONE background thread
(`_generate`). A Metal out-of-memory error escaped that thread and killed it; the HTTP side kept listening and
kept answering GET /v1/models with 200, so launchd's KeepAlive saw a healthy process. Every chat completion after
that waited forever on the dead generator, each holding a socket and a handler thread, until the process ran out
of file descriptors nine days later and /v1/models failed too. Nothing restarted it for five weeks.

With this wrapper an uncaught exception on any thread prints its traceback and ends the process with
EXIT_THREAD_DIED, so launchd (KeepAlive) starts a fresh server within ThrottleInterval. Per-request errors are
not affected: socketserver catches those inside the handler thread and they never reach threading.excepthook.

Usage (same arguments as mlx_lm.server — it must run under the Python that has mlx_lm installed):
    python3 mlx_server_guard.py --model <path> --host 0.0.0.0 --port 5050

Written by Jordan Koch (via Claude).
"""
import os
import sys
import threading
import traceback

EXIT_THREAD_DIED = 70   # EX_SOFTWARE: non-zero, so a KeepAlive job is relaunched


def thread_died(args, _exit=os._exit):
    """threading.excepthook replacement: log the traceback, then end the whole process."""
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread is not None else "?"
    traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback, file=sys.stderr)
    print(f"[mlx_server_guard] FATAL: thread {name!r} died ({args.exc_type.__name__}); "
          f"exiting {EXIT_THREAD_DIED} so launchd restarts the server", file=sys.stderr, flush=True)
    _exit(EXIT_THREAD_DIED)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--guard-selftest"]:
        return selftest()
    threading.excepthook = thread_died
    from mlx_lm.server import main as serve   # imported late: the selftest and the tests need no mlx
    sys.argv = ["mlx_lm.server"] + argv
    return serve()


def selftest():
    """A thread that raises must reach thread_died with that exception; SystemExit must be ignored."""
    seen = []
    saved = threading.excepthook
    threading.excepthook = lambda a: thread_died(a, _exit=seen.append)
    try:
        for exc in (RuntimeError("selftest: simulated Metal OOM"), SystemExit(0)):
            t = threading.Thread(target=lambda e=exc: (_ for _ in ()).throw(e), name="selftest")
            t.start(); t.join()
    finally:
        threading.excepthook = saved
    ok = seen == [EXIT_THREAD_DIED]
    print("mlx_server_guard selftest:", "ok" if ok else f"FAILED {seen}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
