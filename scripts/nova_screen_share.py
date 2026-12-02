#!/usr/bin/env python3
"""Is someone using this Mac over Screen Sharing right now?

Window recorders (nova_app_demo, nova_game_webrec, gamevids rec_bg.py) launch apps and bring them to
the front, which yanks the screen away from a remote viewer. They call wait_until_free() before a take
starts, never during one.
"""
import subprocess, sys, time

def active(netstat_out=None):
    """True if a Screen Sharing session is live: screensharingd running (launchd starts it per connection
    and it exits when the viewer disconnects), or an ESTABLISHED :5900 connection. Homebrew Python gets an
    empty netstat (Local Network privacy), so the process check is the one that works from scheduled jobs."""
    if netstat_out is None:
        if subprocess.run(["/usr/bin/pgrep", "-x", "screensharingd"], capture_output=True).returncode == 0:
            return True
        netstat_out = subprocess.run(["netstat", "-an", "-p", "tcp"], capture_output=True, text=True).stdout
    for line in netstat_out.splitlines():
        f = line.split()
        if len(f) >= 6 and f[5] == "ESTABLISHED" and f[3].endswith(".5900"):
            return True
    return False

def wait_until_free(poll=300, log=lambda m: print(f"[screen-share] {m}", file=sys.stderr, flush=True)):
    """Block until nobody is screen sharing; checks every `poll` seconds."""
    while active():
        log(f"Screen Sharing in use; retrying in {poll} s")
        time.sleep(poll)

if __name__ == "__main__":
    sys.exit(1 if active() else 0)   # exit 1 = in use
