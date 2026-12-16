#!/usr/bin/env python3
"""
nova_cinc_daily.py — Daily CINC operations: inventory, updates, drift detection.

Runs daily at 3 AM. For each managed node:
  1. Collect software inventory (brew/apt/snap packages)
  2. Apply OS/package updates (full auto on Linux, brew upgrade on Mac)
  3. Run CINC converge to enforce desired state
  4. Detect drift (configs changed outside CINC)
  5. Report results to PG, Slack, and shared observations

Written by Jordan Koch.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import psycopg2
import psycopg2.extras
import nova_config

import nova_dsn as _nova_dsn  # noqa: E402
DB_DSN = _nova_dsn.pg_dsn("nova_ops")
SSH_OPTS = ["-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=no"]


# Keep /opt/homebrew/bin/python3 on the interpreter that holds Nova's packages.
# ponytail: pinned to 3.14; change NOVA_PY when the packages are installed on a newer one.
NOVA_PY = "/opt/homebrew/opt/python@3.14/bin/python3.14"
PYTHON3_GUARD = (
    f"[ -x {NOVA_PY} ] || exit 0; "
    "/opt/homebrew/bin/python3 -c 'import yaml, psycopg2' 2>/dev/null && exit 0; "
    f"ln -sfn {NOVA_PY} /opt/homebrew/bin/python3 && "
    "echo \"python3 lacked Nova packages after brew upgrade; relinked to python@3.14\""
)

def log(msg):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[cinc-daily {ts}] {msg}", flush=True)


def pg_connect():
    return psycopg2.connect(DB_DSN)


_LOCAL_IPS = None


def is_local_host(host):
    """True when `host` is the machine CINC is running on. Decided from this host's own
    addresses, not a hardcoded .6: cinc_daily was offloaded to scheduler-core on nova-core
    (.2), where the old `host == 192.168.1.6` shortcut ran `launchctl` in a LINUX shell
    (-> nightly bogus "service_missing com.nova.scheduler" on mac-studio) and SSHed nova-core
    into itself (-> "node_unreachable nova-core"). 2026-10-15."""
    global _LOCAL_IPS
    host = str(host).split("/")[0]
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    if _LOCAL_IPS is None:
        ips = set()
        try:
            import socket
            for info in socket.getaddrinfo(socket.gethostname(), None):
                ips.add(info[4][0])
        except Exception:
            pass
        for cmd in (["hostname", "-I"], ["/sbin/ifconfig"]):
            try:
                # Popen, not run(): keeps IP discovery out of the subprocess.run call path
                with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      text=True) as pr:
                    out = pr.communicate(timeout=5)[0] or ""
                for tok in out.replace("addr:", " ").split():
                    if tok.count(".") == 3 and tok.replace(".", "").isdigit():
                        ips.add(tok)
            except Exception:
                pass
        _LOCAL_IPS = ips
    return host in _LOCAL_IPS


def ssh_cmd(host, user, cmd, timeout=60):
    """Run command on remote host via SSH (locally for the host CINC runs on: an ssh session
    into ourselves has no GUI launchd domain, so `launchctl list` reported com.nova.scheduler
    as missing every night — 2026-10-05)."""
    local = is_local_host(host)
    try:
        r = subprocess.run(
            ["bash", "-lc", cmd] if local else ["ssh"] + SSH_OPTS + [f"{user}@{host}", cmd],
            capture_output=True, text=True, timeout=timeout
        )
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except Exception as e:
        return -1, "", str(e)


def get_nodes():
    """Get enabled nodes from PG."""
    conn = pg_connect()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM cinc_node_configs WHERE enabled = TRUE;")
    nodes = cur.fetchall()
    conn.close()
    return nodes


# ── Step 1: Software Inventory ────────────────────────────────────────────────

def collect_inventory(node):
    """Collect package list from a node."""
    name = node["node_name"]
    # node_ip is an inet column, so psycopg2 hands back "192.168.1.2/32". Passing that straight
    # to ssh makes EVERY connection fail, and the checks below read rc!=0 as "service down" —
    # which is why the 2026-07-29 report claimed sshd was down on five hosts that were, at that
    # moment, serving the very SSH sessions used to investigate it.
    host = str(node["node_ip"]).split("/")[0]
    user = node["ssh_user"]
    os_family = node["os_family"]

    packages = []

    if os_family == "macos":
        # Homebrew packages
        # Use local command if this is the local machine
        if is_local_host(host):
            try:
                r = subprocess.run(["/opt/homebrew/bin/brew", "list", "--versions"], capture_output=True, text=True, timeout=30)
                rc, out = r.returncode, r.stdout
            except Exception:
                rc, out = 1, ""
        else:
            rc, out, _ = ssh_cmd(host, user, "/opt/homebrew/bin/brew list --versions 2>/dev/null")
        if rc == 0:
            for line in out.strip().split("\n"):
                if line.strip():
                    parts = line.split()
                    if len(parts) >= 2:
                        packages.append({
                            "name": parts[0],
                            "version": parts[-1],
                            "source": "homebrew",
                        })

    elif os_family == "linux":
        # dpkg packages
        rc, out, _ = ssh_cmd(host, user,
                             "dpkg-query -W -f='${Package}|${Version}|${Architecture}\\n' 2>/dev/null",
                             timeout=30)
        if rc == 0:
            for line in out.strip().split("\n"):
                parts = line.split("|")
                if len(parts) >= 2:
                    packages.append({
                        "name": parts[0],
                        "version": parts[1],
                        "source": "apt",
                        "arch": parts[2] if len(parts) > 2 else None,
                    })

    # Store in PG
    if packages:
        conn = pg_connect()
        cur = conn.cursor()
        for pkg in packages:
            cur.execute("""
                INSERT INTO software_inventory (host_name, package_name, version, source, arch)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING;
            """, (name, pkg["name"], pkg["version"], pkg["source"], pkg.get("arch")))
        conn.commit()
        conn.close()

    log(f"  {name}: {len(packages)} packages inventoried")
    return packages


# ── Step 2: Apply Updates ─────────────────────────────────────────────────────

PINNED_DYLIB_CHECK = r"""
B=/opt/homebrew/bin/brew
for f in $($B list --pinned 2>/dev/null); do
  p=$($B --prefix "$f" 2>/dev/null) || continue
  for b in "$p"/bin/*; do
    file "$b" 2>/dev/null | grep -q Mach-O || continue
    otool -L "$b" 2>/dev/null | awk 'NR>1{print $1}' | grep '^/opt/homebrew' | while read -r l; do
      [ -e "$l" ] || echo "$f: missing $(basename "$l")"
    done
  done
done | sort -u
"""


def check_pinned_dylibs(host, user):
    """Return ['<formula>: missing <lib>', ...] for pinned Homebrew formulae whose binaries
    reference a /opt/homebrew dylib that no longer exists. [] if healthy or the probe failed
    (fail-open: an unreachable host is reported elsewhere, not as a broken pin)."""
    rc, out, _ = ssh_cmd(host, user, PINNED_DYLIB_CHECK, timeout=120)
    if rc != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def apply_updates(node):
    """Apply OS/package updates to a node."""
    name = node["node_name"]
    # node_ip is an inet column, so psycopg2 hands back "192.168.1.2/32". Passing that straight
    # to ssh makes EVERY connection fail, and the checks below read rc!=0 as "service down" —
    # which is why the 2026-07-29 report claimed sshd was down on five hosts that were, at that
    # moment, serving the very SSH sessions used to investigate it.
    host = str(node["node_ip"]).split("/")[0]
    user = node["ssh_user"]
    os_family = node["os_family"]

    updates_applied = []

    if os_family == "linux":
        # Full auto update
        log(f"  {name}: Running apt update + upgrade...")
        rc, out, err = ssh_cmd(host, user,
                               "sudo apt-get update -qq && sudo DEBIAN_FRONTEND=noninteractive apt-get upgrade -y -qq 2>&1 | grep -E 'upgraded|installed|removed'",
                               timeout=300)
        if rc == 0 and out.strip():
            updates_applied.append({"action": "apt-upgrade", "output": out.strip()[:500]})
            log(f"  {name}: {out.strip()}")

        # Also run dist-upgrade for kernel/security patches
        rc, out, _ = ssh_cmd(host, user,
                             "sudo DEBIAN_FRONTEND=noninteractive apt-get dist-upgrade -y -qq 2>&1 | grep -E 'upgraded|installed'",
                             timeout=300)
        if rc == 0 and out.strip():
            updates_applied.append({"action": "dist-upgrade", "output": out.strip()[:500]})

        # Clean up
        ssh_cmd(host, user, "sudo apt-get autoremove -y -qq && sudo apt-get autoclean -qq", timeout=60)

    elif os_family == "macos":
        # Homebrew upgrade. PIN critical infra first so a blanket `brew upgrade`
        # never auto-upgrades the database/broker layer — an unattended brew
        # upgrade of postgresql@17 took Nova down TWICE (swapped binaries under the
        # running server + wiped its launchd wrapper, so it couldn't restart).
        # `brew upgrade` skips pinned formulae; `pin` is idempotent and harmless on
        # hosts that don't have these kegs (hence `;` not `&&`, stderr discarded).
        # node is pinned too: Claude Code runs on Homebrew node, and FDA grants are
        # path-specific — a node upgrade orphans the grant and breaks /Volumes/Data
        # access from the Claude session (the "fixed it, breaks next day" loop). 2026-06-28.
        CRITICAL_PINS = "postgresql@17 pgbouncer mosquitto python@3.12 python@3.14"  # node unpinned 2026-11-16: pin + nightly upgrade of its dylib deps broke it 3x (dyld). Claude Code is native, so node no longer needs a stable path for FDA.
        log(f"  {name}: Pinning critical infra ({CRITICAL_PINS}) + running brew upgrade...")
        rc, out, _ = ssh_cmd(host, user,
                             f"/opt/homebrew/bin/brew pin {CRITICAL_PINS} 2>/dev/null; "
                             "/opt/homebrew/bin/brew update -q 2>/dev/null && /opt/homebrew/bin/brew upgrade 2>&1 | grep -E 'Upgrading|Pouring|==>.*Upgrading'",
                             timeout=300)
        if rc == 0 and out.strip():
            updates_applied.append({"action": "brew-upgrade", "output": out.strip()[:500]})
            log(f"  {name}: {out.strip()[:200]}")
        else:
            log(f"  {name}: All packages up to date")

        # 2026-12-10: this nightly upgrade installed python@3.15 and relinked
        # /opt/homebrew/bin/python3 to it. It has none of Nova's packages, so the Studio
        # scheduler and ~95 LaunchAgents died on their next restart (2 days dark). The weekly
        # brew_autoupdate.sh had this guard; the nightly path did not.
        rc, out, _ = ssh_cmd(host, user, PYTHON3_GUARD, timeout=30)
        if out.strip():
            updates_applied.append({"action": "python3-relink", "output": out.strip()[:200]})
            log(f"  {name}: {out.strip()[:200]}")

        # 2026-11-16: a pinned formula is NOT protected from its dylib deps being upgraded
        # underneath it — node broke 3x this way (dyld "Library not loaded"), llama.cpp once.
        # After every upgrade, verify each pinned formula's Mach-O binaries still resolve their
        # /opt/homebrew deps. Alert only (no auto-repair): python pins exist for FDA path stability.
        broken = check_pinned_dylibs(host, user)
        if broken:
            msg = "; ".join(broken)[:900]
            log(f"  {name}: BROKEN pinned formulae after brew upgrade: {msg}")
            try:
                import nova_notify
                nova_notify.notify(f"CINC: pinned brew formula broken on {name}",
                                   f"{msg}\nFix: brew unpin <f> && brew upgrade <f> && brew pin <f> "
                                   "(check why it is pinned first).",
                                   level="warning", category="cinc", source="nova_cinc_daily")
            except Exception as e:  # never let alerting break the CINC run
                log(f"  {name}: notify failed: {e}")

    # Record updates in PG
    if updates_applied:
        conn = pg_connect()
        cur = conn.cursor()
        for u in updates_applied:
            cur.execute("""
                INSERT INTO package_updates (host_name, package_name, new_version, source, status)
                VALUES (%s, %s, %s, %s, 'applied');
            """, (name, u["action"], u["output"][:200], os_family))
        conn.commit()
        conn.close()

    return updates_applied


# ── Step 3: CINC Converge ─────────────────────────────────────────────────────

def run_converge(node):
    """Run CINC converge on a node (delegates to nova_cinc_orchestrate.py)."""
    name = node["node_name"]
    start = time.time()

    try:
        r = subprocess.run(
            [sys.executable, str(Path(__file__).parent / "nova_cinc_orchestrate.py"),
             "converge", "--node", name],
            capture_output=True, text=True, timeout=300
        )
        duration = time.time() - start
        success = r.returncode == 0

        # Parse resources updated from output
        resources = 0
        for line in r.stdout.split("\n"):
            if "resources updated" in line.lower():
                try:
                    resources = int(line.split(":")[1].strip().split()[0])
                except (IndexError, ValueError):
                    pass

        # Record run
        conn = pg_connect()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO cinc_runs (node_name, status, duration_s, resources_updated, error)
            VALUES (%s, %s, %s, %s, %s);
        """, (name, "success" if success else "failed", duration, resources,
              r.stderr[:500] if not success else None))

        # Update node config
        cur.execute("""
            UPDATE cinc_node_configs SET last_converge = NOW(), last_status = %s, updated_at = NOW()
            WHERE node_name = %s;
        """, ("success" if success else "failed", name))

        conn.commit()
        conn.close()

        log(f"  {name}: converge {'OK' if success else 'FAILED'} ({duration:.1f}s, {resources} resources)")
        return success

    except Exception as e:
        log(f"  {name}: converge exception: {e}")
        return False


# ── Step 4: Drift Detection ───────────────────────────────────────────────────

def detect_drift(node):
    """Check for configuration drift on a node."""
    name = node["node_name"]
    # node_ip is an inet column, so psycopg2 hands back "192.168.1.2/32". Passing that straight
    # to ssh makes EVERY connection fail, and the checks below read rc!=0 as "service down" —
    # which is why the 2026-07-29 report claimed sshd was down on five hosts that were, at that
    # moment, serving the very SSH sessions used to investigate it.
    host = str(node["node_ip"]).split("/")[0]
    user = node["ssh_user"]
    os_family = node["os_family"]

    drift_items = []

    # Reachability first. Without this, an unreachable host does not report as unreachable — it
    # reports as every individual service being down, which is a fabricated diagnosis dressed up
    # as several. One honest "cannot reach" beats three confident wrong answers.
    if is_local_host(host):
        reachable, err_probe = True, ""   # the host CINC runs on — never SSH to ourselves
    else:
        rc_probe, _, err_probe = ssh_cmd(host, user, "true", timeout=20)
        reachable = (rc_probe == 0)
    if not reachable:
        drift_items.append({"type": "node_unreachable",
                            "detail": (err_probe or "ssh failed").strip()[:120]})

    if reachable and os_family == "linux":
        # Check if key services are running
        services = ["wazuh-agent", "sshd"]
        for svc in services:
            rc, _, _ = ssh_cmd(host, user, f"systemctl is-active {svc} 2>/dev/null")
            if rc != 0:
                drift_items.append({"type": "service_down", "service": svc})

        # Check if rkhunter is installed
        rc, _, _ = ssh_cmd(host, user, "which rkhunter 2>/dev/null")
        if rc != 0:
            drift_items.append({"type": "package_missing", "package": "rkhunter"})

    elif reachable and os_family == "macos":
        # Nova services only run on mac-studio (the primary Nova host)
        if name == "mac-studio":
            # nova-memory-server MOVED to .2 in the Wave 3 migration (2026-07-19) and is a
            # systemd unit there now — looking for it in the Studio's launchctl will always
            # "fail". Only the scheduler genuinely still lives here.
            services_to_check = ["com.nova.scheduler"]
        else:
            services_to_check = []
        for svc in services_to_check:
            rc, out, _ = ssh_cmd(host, user, f"launchctl list 2>/dev/null | grep {svc}")
            if rc != 0 or not out.strip():
                drift_items.append({"type": "service_missing", "service": svc})

    if drift_items:
        conn = pg_connect()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO cinc_runs (node_name, status, drift_detected, drift_details)
            VALUES (%s, 'drift', TRUE, %s);
        """, (name, json.dumps(drift_items)))

        # Write as shared observation
        cur.execute("""
            INSERT INTO shared_observations (observer, category, subject, observation, severity, metadata)
            VALUES ('cinc', 'security', %s, %s, 'warning', %s);
        """, (
            f"Configuration drift on {name}",
            f"{len(drift_items)} drift items: {', '.join(d.get('service', d.get('package', '?')) for d in drift_items)}",
            json.dumps({"node": name, "drift": drift_items}),
        ))

        conn.commit()
        conn.close()
        log(f"  {name}: DRIFT DETECTED — {len(drift_items)} items")
    else:
        log(f"  {name}: no drift")

    return drift_items


# ── Reporting ─────────────────────────────────────────────────────────────────

def send_report(results):
    """Post daily CINC summary to Slack."""
    lines = [":gear: *CINC Daily Operations Report*", ""]

    total_pkgs = sum(r.get("inventory_count", 0) for r in results)
    total_updates = sum(len(r.get("updates", [])) for r in results)
    total_drift = sum(len(r.get("drift", [])) for r in results)
    failed_converge = [r["node"] for r in results if not r.get("converge_ok", True)]

    lines.append(f"*Fleet:* {len(results)} nodes converged")
    lines.append(f"*Inventory:* {total_pkgs} packages cataloged")
    lines.append(f"*Updates applied:* {total_updates}")
    lines.append(f"*Drift detected:* {total_drift} items")

    if failed_converge:
        lines.append(f"*:warning: Failed converge:* {', '.join(failed_converge)}")

    if total_drift > 0:
        lines.append("")
        lines.append("*Drift details:*")
        for r in results:
            if r.get("drift"):
                for d in r["drift"]:
                    lines.append(f"  • {r['node']}: {d.get('type', '?')} — {d.get('service', d.get('package', '?'))}")

    if total_updates > 0:
        lines.append("")
        lines.append("*Updates:*")
        for r in results:
            if r.get("updates"):
                for u in r["updates"]:
                    lines.append(f"  • {r['node']}: {u.get('action', '?')}")

    try:
        nova_config.post_both("\n".join(lines))
    except Exception as e:
        log(f"Slack post failed: {e}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    log("=== CINC Daily Operations starting ===")

    nodes = get_nodes()
    log(f"Managing {len(nodes)} nodes")

    results = []

    for node in nodes:
        name = node["node_name"]
        log(f"\n── {name} ({node['node_ip']}, {node['os_family']}) ──")

        result = {"node": name}

        # Inventory
        pkgs = collect_inventory(node)
        result["inventory_count"] = len(pkgs)

        # Updates
        updates = apply_updates(node)
        result["updates"] = updates

        # Converge
        ok = run_converge(node)
        result["converge_ok"] = ok

        # Drift detection
        drift = detect_drift(node)
        result["drift"] = drift

        results.append(result)

    # All-unreachable guard: if EVERY node (including the local host) came back unreachable,
    # that is a broken SSH context where CINC runs (no agent / no key in the scheduler env) —
    # not a simultaneous fleet-wide outage. Reporting 9 "node_unreachable" drifts is a fabricated
    # diagnosis (it even flags the host CINC runs on). Emit one honest diagnostic instead.
    remote = [r for r in results if r["node"].lower() not in ("mac-studio", "itunes")]
    if remote and all(any(d.get("type") == "node_unreachable" for d in (r.get("drift") or []))
                      for r in remote):
        log("ABORT-REPORT: every remote node unreachable — CINC's own SSH context is broken, "
            "not a fleet outage. Reporting a single diagnostic, not per-node drift.")
        results = [{"node": "cinc-runner", "inventory_count": 0, "updates": {}, "converge_ok": False,
                    "drift": [{"type": "cinc_ssh_context_broken",
                               "detail": "every node unreachable from the CINC host — SSH agent/key "
                                         "missing in the scheduler environment; fleet is not down"}]}]

    # Report
    send_report(results)

    log("\n=== CINC Daily Operations complete ===")


if __name__ == "__main__":
    main()
