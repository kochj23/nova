#!/usr/bin/env python3
"""
nova_syslog_server.py — Unified syslog receiver for Nova's network.

Receives syslog (RFC 3164/5424) from all network devices on UDP 1514,
stores in PostgreSQL, detects threats in real-time, and alerts via Slack
and journal security posts.

Services:
  - UDP syslog listener on 0.0.0.0:1514
  - HTTP health/stats API on 0.0.0.0:37462

Sources: UDM Pro, Synology NAS, UniFi switches/APs, Mac Minis, etc.

Written by Jordan Koch.
"""

import nova_dsn as _nova_dsn  # noqa: E402
import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import defaultdict, deque
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    import asyncpg
    from aiohttp import web
except ImportError as e:
    print(f"FATAL: missing dependency: {e}", file=sys.stderr)
    sys.exit(1)

sys.path.insert(0, str(Path(__file__).parent))
import nova_config
from nova_notify import notify

# ── Config ────────────────────────────────────────────────────────────────────

VERSION = "1.0.0"
SYSLOG_PORT = 1514
HTTP_PORT = 37462
BIND_ADDR = "0.0.0.0"
DB_DSN = os.environ.get("NOVA_PG_DSN", _nova_dsn.pg_url("nova_ops"))  # write to PG primary on .6 (#650)
LOG_FILE = Path.home() / ".openclaw/logs/nova_syslog.log"
QUEUE_MAX = 10_000
BATCH_SIZE = 100
BATCH_INTERVAL = 1.0
DEDUP_WINDOW = 300
JOURNAL_DEDUP_WINDOW = 24 * 3600   # one journal article per distinct threat per day, whatever the syslog repeats
RETENTION_DAYS = 90
THREAT_RETENTION_DAYS = 365
BRUTE_THRESHOLD = 5
BRUTE_WINDOW = 300
SCAN_THRESHOLD = 5
SCAN_WINDOW = 60
CRASH_STORM_THRESHOLD = 15  # crashes in 5min before alerting
CRASH_STORM_COOLDOWN = 7200  # 2h between repeat alerts per host (was 30min — re-fired every cycle)
# Require the storm to PERSIST across this many separate detection moments before
# paging — a single transient burst (e.g. one bad CloudKit sync) should not page.
CRASH_STORM_CONFIRM = 2       # consecutive over-threshold detections required
CRASH_STORM_CONFIRM_GAP = 30  # min seconds between counted confirmations (avoid one burst counting twice)

# IoT devices that do normal mDNS/UPnP discovery (not lateral movement)
LATERAL_EXCLUDE_SOURCES = {
    "192.168.1.65",   # Withings Body+ scale
    "192.168.1.34",   # IoT device (mDNS prober)
    "192.168.1.45",   # TP-Link Kasa smart plug
    "192.168.1.68",   # TP-Link Kasa smart plug
    "192.168.1.64",   # TP-Link Kasa smart plug
    "192.168.1.89",   # Silicondust HDHomeRun
    "192.168.1.9",    # UniFi Protect NVR — client fingerprinting probes (2026-10-03 false "lateral movement" vs .138)
}

# Nova's own fleet nodes. Traffic BETWEEN two of these (intra-fleet) is the cluster's
# normal plumbing — BIND zone transfers, active/active inference router, mesh heartbeats,
# scheduler, service-registry probes, liveness checks — which trivially hits 5+ ports in
# 60s and used to trip the lateral-movement heuristic (2026-07-25: a benign .86->.138
# health chatter got auto-published as a "BREAKING lateral movement" article). Excluded
# only when BOTH ends are fleet nodes, so a fleet node scanning an EXTERNAL host, or an
# unknown host scanning the fleet, STILL alerts.
FLEET_NODES = {
    "192.168.1.2", "192.168.1.138",   # nova-core (wired / wifi)
    "192.168.1.6",                    # mac-studio
    "192.168.1.7",                    # tv-movies-mini
    "192.168.1.10",                   # nuk / nova-core5
    "192.168.1.86",                   # nova-core2
    "192.168.1.5", "192.168.1.88",    # nova-core3 (wired / wifi)
    "192.168.1.250",                  # nova-core4
    "192.168.1.92", "192.168.1.190",  # mac-mini (prior leases)
    "192.168.1.77", "192.168.1.251",  # mac-mini / nova-core10 (wired / wifi, 2026-10-03)
    "192.168.1.150",                  # nova-core7
    "192.168.1.252",                  # nova-core6
}

# Source ports that indicate normal service responses, not scan probes
LATERAL_EXCLUDE_SPORT = {1900, 8888, 5004, 65001}

# RST packets are connection resets, not scan probes
LATERAL_RST_RE = re.compile(r"\bRST\b")

FACILITY_NAMES = {
    0: "kern", 1: "user", 2: "mail", 3: "daemon", 4: "auth", 5: "syslog",
    6: "lpr", 7: "news", 8: "uucp", 9: "cron", 10: "authpriv", 11: "ftp",
    16: "local0", 17: "local1", 18: "local2", 19: "local3",
    20: "local4", 21: "local5", 22: "local6", 23: "local7",
}

SEVERITY_NAMES = {
    0: "emerg", 1: "alert", 2: "crit", 3: "err",
    4: "warning", 5: "notice", 6: "info", 7: "debug",
}

# ── Threat Detection Rules ────────────────────────────────────────────────────

# Signature families at WORD boundaries: 'ET DNS' used to match 'fleET DNS' in
# 'Nova fleet DNS sync' (594 fake IPS blocks in 3 days, 2026-10-05).
IPS_RULES = [
    (re.compile(r"(?<![A-Za-z])ET WORM(?![A-Za-z])", re.IGNORECASE), "worm", "critical"),
    (re.compile(r"(?<![A-Za-z])ET TROJAN(?![A-Za-z])", re.IGNORECASE), "trojan", "critical"),
    (re.compile(r"(?<![A-Za-z])ET EXPLOIT(?![A-Za-z])", re.IGNORECASE), "exploit", "critical"),
    (re.compile(r"(?<![A-Za-z])ET MALWARE(?![A-Za-z])", re.IGNORECASE), "malware", "critical"),
    (re.compile(r"(?<![A-Za-z])ET ATTACK_RESPONSE(?![A-Za-z])", re.IGNORECASE), "attack_response", "critical"),
    (re.compile(r"(?<![A-Za-z])GPL EXPLOIT(?![A-Za-z])", re.IGNORECASE), "exploit", "critical"),
    (re.compile(r"(?<![A-Za-z])ET SCAN(?![A-Za-z])", re.IGNORECASE), "scan", "warning"),
    (re.compile(r"(?<![A-Za-z])ET DNS(?![A-Za-z])", re.IGNORECASE), "dns_anomaly", "warning"),
    (re.compile(r"(?<![A-Za-z])ET POLICY(?![A-Za-z])", re.IGNORECASE), "policy", "info"),
    (re.compile(r"(?<![A-Za-z])ET INFO(?![A-Za-z])", re.IGNORECASE), "info", "info"),
]

FIREWALL_RE = re.compile(
    r"\[FW[-_]?(DROP|BLOCK|REJECT)\].*SRC=(\S+).*DST=(\S+)", re.IGNORECASE)
UNIFI_IPS_RE = re.compile(
    r"Intrusion Prevention.*Action:\s*(Block|Drop).*Signature:\s*(.+?)(?:\s*$|\s*Signature ID)", re.IGNORECASE)

AUTH_PATTERNS = [
    re.compile(r"Failed password for .+ from (\S+)"),
    re.compile(r"authentication failure.*rhost=(\S+)"),
    re.compile(r"Invalid user .+ from (\S+)"),
    re.compile(r"FAILED LOGIN .+ FROM (\S+)", re.IGNORECASE),
]

# iptables writes SRC=/DST=, UniFi CEF writes src=/dst= (2026-10-16: the uppercase-only pattern made every UDM IPS
# event "Source Unknown", which skipped the inbound-external filter and fired 44 breaking articles).
IP_RE = re.compile(r"\bSRC=(\d+\.\d+\.\d+\.\d+).*?\bDST=(\d+\.\d+\.\d+\.\d+)", re.IGNORECASE)
PORT_RE = re.compile(r"\bSPT=(\d+).*?\bDPT=(\d+)", re.IGNORECASE)
CEF_KV_RE = re.compile(r"(\w+)=(.*?)(?=\s\w+=|$)")
UNIFI_RISK = {"critical": "critical", "high": "critical", "medium": "warning", "low": "info"}
SYSLOG_PREFIX_RE = re.compile(r"^\w{3}\s+\d+\s+[\d:]+\s+\S+\s+")
# The UDM logs its own Suricata rule-load failures ("E: detect: error parsing signature \"... ET EXPLOIT ...\"").
# That is a config error on the gateway, not traffic: 12 nightly "exploit" breaking articles until 2026-10-16.
RULE_LOAD_ERROR_RE = re.compile(r"error parsing signature|detect: error", re.IGNORECASE)

# ── Anomaly Detection Rules ───────────────────────────────────────────────────

C2_PORTS = {4444, 5555, 6666, 1337, 31337, 8443, 9001, 4443, 3333, 7777, 6667, 6697}

SUSPICIOUS_TLDS = {".tk", ".top", ".xyz", ".cc", ".pw", ".gq", ".ml", ".cf", ".ga", ".buzz", ".work"}
# BIND "query: name IN A", dnsmasq/pi-hole "query[A] name from ...", unbound "info: ... name. A IN"
DNS_QUERY_RE = re.compile(r"query(?:\[[A-Z0-9]+\])?:?\s+([a-z0-9][a-z0-9.-]*\.[a-z]{2,})\.?\b", re.IGNORECASE)

CRASH_EXCLUDE_RE = re.compile(
    r"SIMCRASH|DFSFileProvider|FileProvider.*simulated"
    # ReportCrash's own XPC/lifecycle chatter is not a crash (2026-10-03: 140 such lines after a
    # TV-Movies-3 reboot paged a bogus "Crash Storm")
    r"|ReportCrash\[\d+:\w+\] (\[com\.apple\.xpc:connection\]|ReportCrash \(unified\) launched|post-exception thread qos|Re-initialization successful)",
    re.IGNORECASE)

SENSITIVE_PATHS_RE = re.compile(
    r"/etc/shadow|/etc/passwd|\.ssh/|id_rsa|keychain|Keychain|"
    r"SecKeychainItem|/var/db/dslocal|/private/etc/sudoers|"
    r"com\.apple\.keychainaccess", re.IGNORECASE)

# Benign macOS noise that the substring match above catches but which is NOT an
# access attempt: Apple's own keychain/security daemons logging (esp. sandbox
# denials from keychainsharingmessagingd), and kernel Sandbox lines. These fired
# sensitive_access 26x on TV-Movies-3 and 13x on the mac-mini over ~8 days, all
# false (2026-09-14). Real threats — an unexpected process reading id_rsa/.ssh or
# dumping a *.keychain-db — do not match this and still alert.
#
# 2026-09-17: the 09-14 filter missed the actual daily offender on TV-Movies-3 —
# Apple Intelligence's on-device analytics daemon `inputanalyticsd` logging
#   [com.apple.GenerativeModels:externalPartnerCredentials]
#   ExternalPartnerCredentialStorageXPCClient:readData: Your process must have
#   "true" for the "...ExternalPartnerCredentialStorage" entitlement. Falling
#   back on checking legacy direct access to keychain.
# The trailing "...access to keychain" tripped SENSITIVE_PATHS_RE. It is a signed
# Apple system daemon reporting a missing-entitlement fallback (no secret is
# read), fired ~1x/day, and drove a chronic sensitive_access escalation storm.
# Added below. A hostile keychain dump is not inputanalyticsd/GenerativeModels.
SENSITIVE_BENIGN_RE = re.compile(
    r"keychainsharingmessagingd|Sandbox:\s*(\S+\s+)?(deny|allow)|"   # "Sandbox: oahd(123) deny(1) ..."
    r"\b(secd|securityd|trustd|apsd|cloudd|akd|CommCenter|inputanalyticsd)\b|"
    r"ExternalPartnerCredentialStorage|"
    r"com\.apple\.(security|keychain|logind|defaults|cfprefs|"
    r"generativeexperiences|GenerativeModels)", re.IGNORECASE)

SUDO_RE = re.compile(r"sudo.*COMMAND=(.+)", re.IGNORECASE)
SANDBOX_DENY_RE = re.compile(r"\(Sandbox\).*deny\(1\)\s+(.+)")
CRASH_RE = re.compile(r"crash|ReportCrash|EXC_BAD_ACCESS|SIGABRT|SIGSEGV", re.IGNORECASE)
CRASH_PROCESS_RE = re.compile(r"(?:Process|path):\s*(/\S+/)?(\S+?)(?:\[|$)|(\w+)\[\d+\].*(?:crash|EXC_|SIG)", re.IGNORECASE)
LATERAL_RE = re.compile(r"SRC=(192\.168\.1\.\d+).*DST=(192\.168\.1\.\d+).*DPT=(\d+)")

BASELINE_WINDOW = 3600
BASELINE_LEARNING_DAYS = 7

# ── Globals ───────────────────────────────────────────────────────────────────

_start_time = time.time()
_msg_count = 0
_threat_count = 0
_recent_alerts: dict[str, float] = {}
_auth_failures: dict[str, deque] = defaultdict(lambda: deque(maxlen=20))
_scan_events: dict[str, deque] = defaultdict(lambda: deque(maxlen=20))
_shutdown = False

# Anomaly tracking
_device_event_counts: dict[str, deque] = defaultdict(lambda: deque(maxlen=168))  # hourly counts, 7 days
_device_hour_count: dict[str, int] = defaultdict(int)
_last_hour_reset: float = time.time()
_crash_events: dict[str, list] = defaultdict(list)  # [(timestamp, process_name), ...]
_crash_storm_last_alert: dict[str, float] = {}  # hostname -> last alert timestamp
# Confirmation tracking so a one-off burst doesn't page: [count, last_confirm_ts]
_crash_storm_confirm: dict[str, list] = defaultdict(lambda: [0, 0.0])
_lateral_scans: dict[str, deque] = defaultdict(lambda: deque(maxlen=50))
_sensitive_access: dict[str, deque] = defaultdict(lambda: deque(maxlen=10))


# ── Logging ───────────────────────────────────────────────────────────────────

def log(msg, level="INFO"):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[nova_syslog {ts}] [{level}] {msg}"
    print(line, flush=True)


# ── Syslog Parser ─────────────────────────────────────────────────────────────

_RFC3164_RE = re.compile(
    r"<(\d{1,3})>"
    r"(\w{3}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\s+"
    r"(\S+)\s+"
    r"(\S+?)(?:\[(\d+)\])?:\s*(.*)",
    re.DOTALL
)

_RFC5424_RE = re.compile(
    r"<(\d{1,3})>(\d)\s+"
    r"(\S+)\s+"
    r"(\S+)\s+"
    r"(\S+)\s+"
    r"(\S+)\s+"
    r"(\S+)\s+"
    r"(?:\[.*?\]\s*)?(.*)",
    re.DOTALL
)


def parse_syslog(data: bytes, addr: tuple) -> dict:
    """Parse a syslog message (RFC 3164 or 5424)."""
    try:
        text = data.decode("utf-8", errors="replace").strip()
    except Exception:
        return None

    if not text:
        return None

    result = {
        "source_ip": addr[0],
        "message": text,
        "hostname": None,
        "facility": None,
        "severity": None,
        "app_name": None,
        "proc_id": None,
        "msg_id": None,
        "timestamp": None,
    }

    # Try RFC 5424 first (version digit after PRI)
    m = _RFC5424_RE.match(text)
    if m:
        pri = int(m.group(1))
        result["facility"] = pri >> 3
        result["severity"] = pri & 0x07
        ts_str = m.group(3)
        result["hostname"] = m.group(4) if m.group(4) != "-" else None
        result["app_name"] = m.group(5) if m.group(5) != "-" else None
        result["proc_id"] = m.group(6) if m.group(6) != "-" else None
        result["msg_id"] = m.group(7) if m.group(7) != "-" else None
        result["message"] = m.group(8)
        if ts_str != "-":
            try:
                result["timestamp"] = datetime.fromisoformat(ts_str)
            except (ValueError, TypeError):
                pass
        return result

    # Try RFC 3164
    m = _RFC3164_RE.match(text)
    if m:
        pri = int(m.group(1))
        result["facility"] = pri >> 3
        result["severity"] = pri & 0x07
        result["hostname"] = m.group(3)
        result["app_name"] = m.group(4)
        result["proc_id"] = m.group(5)
        result["message"] = m.group(6)
        ts_str = m.group(2)
        try:
            now = datetime.now()
            parsed = datetime.strptime(ts_str, "%b %d %H:%M:%S")
            result["timestamp"] = parsed.replace(year=now.year, tzinfo=timezone.utc)
        except (ValueError, TypeError):
            pass
        return result

    # Fallback: just extract PRI if present
    pri_match = re.match(r"<(\d{1,3})>(.*)", text, re.DOTALL)
    if pri_match:
        pri = int(pri_match.group(1))
        result["facility"] = pri >> 3
        result["severity"] = pri & 0x07
        result["message"] = pri_match.group(2).strip()

    return result


# ── Threat Detection ──────────────────────────────────────────────────────────

def parse_unifi_cef(msg: str) -> dict | None:
    """UniFi 'CEF:0|Ubiquiti|...' threat line -> threat dict from its own fields (signature id, risk, src/dst,
    direction, action, destination domain). None for any other line. Pure."""
    if "|Ubiquiti|" not in msg or "UNIFIipsSignature" not in msg:   # parse_syslog may split "CEF:" off as app_name
        return None
    kv = dict(CEF_KV_RE.findall(msg.split("|")[-1]))
    sig, sid = kv.get("UNIFIipsSignature", "").strip(), kv.get("UNIFIipsSignatureId", "").strip()
    act = kv.get("act", "").strip().lower() or "unknown"
    risk = kv.get("UNIFIrisk", "").strip().lower()

    def _int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    return {
        "threat_type": "ips",
        "signature": f"{sid} {sig}".strip() + (f" ({kv['UNIFIdstDomain'].strip()})" if kv.get("UNIFIdstDomain") else ""),
        "action": act,
        "direction": "inbound" if kv.get("UNIFIdirection", "").strip() == "incoming" else "outbound",
        "src_addr": kv.get("src", "").strip() or None,
        "dst_addr": kv.get("dst", "").strip() or None,
        "src_port": _int(kv.get("spt")),
        "dst_port": _int(kv.get("dpt")),
        "severity_level": UNIFI_RISK.get(risk, "warning"),
    }


def threat_key(threat: dict, event: dict) -> tuple:
    """Dedup identity of a threat: signature with timestamps/counters removed, plus source. Pure."""
    sig = SYSLOG_PREFIX_RE.sub("", threat.get("signature") or "")
    sig = re.sub(r"\d{1,2}:\d{2}(:\d{2})?|\b\d+\b", "N", sig)[:120]
    return (sig, threat.get("src_addr") or event.get("source_ip"))


def detect_threat(event: dict) -> dict | None:
    """Check if a syslog event contains a security threat. Returns threat metadata or None."""
    msg = event["message"]

    if RULE_LOAD_ERROR_RE.search(msg):
        return None
    cef = parse_unifi_cef(msg)
    if cef:
        return cef

    # IPS/IDS signature match
    for pattern, threat_name, severity in IPS_RULES:
        if pattern.search(msg):
            ip_m = IP_RE.search(msg)
            port_m = PORT_RE.search(msg)
            return {
                "threat_type": "ips",
                "signature": threat_name + ": " + SYSLOG_PREFIX_RE.sub("", msg)[:200],
                "action": "blocked",
                "direction": "inbound",
                "src_addr": ip_m.group(1) if ip_m else None,
                "dst_addr": ip_m.group(2) if ip_m else None,
                "src_port": int(port_m.group(1)) if port_m else None,
                "dst_port": int(port_m.group(2)) if port_m else None,
                "severity_level": severity,
            }

    # UniFi IPS format
    m = UNIFI_IPS_RE.search(msg)
    if m:
        ip_m = IP_RE.search(msg)
        return {
            "threat_type": "ips",
            "signature": m.group(2).strip(),
            "action": m.group(1).lower(),
            "direction": "inbound",
            "src_addr": ip_m.group(1) if ip_m else None,
            "dst_addr": ip_m.group(2) if ip_m else None,
            "src_port": None,
            "dst_port": None,
            "severity_level": "critical",
        }

    # Firewall block from internal host
    m = FIREWALL_RE.search(msg)
    if m:
        src = m.group(2)
        dst = m.group(3)
        port_m = PORT_RE.search(msg)
        is_internal = src.startswith("192.168.1.")
        return {
            "threat_type": "firewall",
            "signature": f"FW {m.group(1)} {'internal' if is_internal else 'external'}",
            "action": m.group(1).lower(),
            "direction": "internal" if is_internal else "inbound",
            "src_addr": src,
            "dst_addr": dst,
            "src_port": int(port_m.group(1)) if port_m else None,
            "dst_port": int(port_m.group(2)) if port_m else None,
            "severity_level": "critical" if is_internal else "info",
        }

    # Auth failures
    for pattern in AUTH_PATTERNS:
        m = pattern.search(msg)
        if m:
            src_ip = m.group(1)
            now = time.time()
            _auth_failures[src_ip].append(now)
            recent = [t for t in _auth_failures[src_ip] if now - t < BRUTE_WINDOW]
            if len(recent) >= BRUTE_THRESHOLD:
                return {
                    "threat_type": "auth_failure",
                    "signature": f"Brute force: {len(recent)} failures from {src_ip} in {BRUTE_WINDOW}s",
                    "action": "detected",
                    "direction": "inbound",
                    "src_addr": src_ip,
                    "dst_addr": event.get("source_ip"),
                    "src_port": None,
                    "dst_port": None,
                    "severity_level": "warning",
                }
            return None

    return None


def detect_anomaly(event: dict) -> dict | None:
    """Detect behavioral anomalies beyond signature-based rules."""
    msg = event.get("message", "")
    hostname = event.get("hostname") or event.get("source_ip") or "unknown"
    now = time.time()

    # Track per-device volume for baseline
    global _last_hour_reset
    if now - _last_hour_reset >= 3600:
        for device, count in _device_hour_count.items():
            _device_event_counts[device].append(count)
        _device_hour_count.clear()
        _last_hour_reset = now
    _device_hour_count[hostname] += 1

    # 1. C2 port detection — internal device connecting to suspicious ports
    port_m = PORT_RE.search(msg)
    if port_m:
        dst_port = int(port_m.group(2))
        if dst_port in C2_PORTS:
            ip_m = IP_RE.search(msg)
            src = ip_m.group(1) if ip_m else None
            if src and src.startswith("192.168.1."):
                return {
                    "threat_type": "c2_suspect",
                    "signature": f"Internal host {src} connecting to C2-associated port {dst_port}",
                    "action": "detected",
                    "direction": "outbound",
                    "src_addr": src,
                    "dst_addr": ip_m.group(2) if ip_m else None,
                    "src_port": int(port_m.group(1)),
                    "dst_port": dst_port,
                    "severity_level": "critical",
                }

    # 2. Lateral movement — one LAN host hitting multiple ports on another
    #    Excludes: RST packets (responses not probes), known IoT source ports,
    #    and whitelisted device IPs (Kasa plugs, HDHomeRun, etc.)
    lat_m = LATERAL_RE.search(msg)
    if lat_m:
        src, dst, port = lat_m.group(1), lat_m.group(2), lat_m.group(3)
        port_m2 = PORT_RE.search(msg)
        src_port = int(port_m2.group(1)) if port_m2 else 0
        if (src != dst
                and src not in LATERAL_EXCLUDE_SOURCES
                and not (src in FLEET_NODES and dst in FLEET_NODES)   # intra-fleet plumbing, not an attack
                and not LATERAL_RST_RE.search(msg)
                and src_port not in LATERAL_EXCLUDE_SPORT):
            key = f"{src}->{dst}"
            _lateral_scans[key].append((now, int(port)))
            recent_ports = set(p for t, p in _lateral_scans[key] if now - t < 60)
            if len(recent_ports) >= 5:
                return {
                    "threat_type": "lateral_movement",
                    "signature": f"Lateral scan: {src} hit {len(recent_ports)} ports on {dst} in 60s",
                    "action": "detected",
                    "direction": "internal",
                    "src_addr": src,
                    "dst_addr": dst,
                    "src_port": None,
                    "dst_port": None,
                    "severity_level": "critical",
                }

    # 3. Sensitive path access — process probing SSH keys, keychains, shadow files
    sens_m = SENSITIVE_PATHS_RE.search(msg)
    if sens_m and not SENSITIVE_BENIGN_RE.search(msg):
        _sensitive_access[hostname].append(now)
        recent = [t for t in _sensitive_access[hostname] if now - t < 300]
        if len(recent) >= 3:
            return {
                "threat_type": "sensitive_access",
                "signature": f"Repeated sensitive path access on {hostname}: {sens_m.group(0)[:80]}",
                "action": "detected",
                "direction": "local",
                "src_addr": event.get("source_ip"),
                "dst_addr": None,
                "src_port": None,
                "dst_port": None,
                "severity_level": "warning",
            }

    # 4. Process crash storm — same host crashing 5+ times in 5 minutes (alert once per window)
    if CRASH_RE.search(msg) and not CRASH_EXCLUDE_RE.search(msg):
        proc_match = CRASH_PROCESS_RE.search(msg)
        proc_name = (proc_match.group(2) or proc_match.group(3)) if proc_match else None
        if not proc_name:
            # Fall back to a meaningful crash signature instead of the useless
            # "unknown" — surface the syslog tag and the crash signal so the
            # breakdown reads e.g. "SIGABRT" / "EXC_BAD_ACCESS" not "unknown(15)".
            sig_m = re.search(r"EXC_BAD_ACCESS|SIGABRT|SIGSEGV|SIGKILL|SIGILL|SIGBUS", msg, re.IGNORECASE)
            tag = event.get("app_name")
            proc_name = (str(tag).strip() if tag and tag != "-" else None) or \
                        (sig_m.group(0).upper() if sig_m else "unparsed-crash")
        _crash_events[hostname].append((now, proc_name))
        _crash_events[hostname] = [(t, p) for t, p in _crash_events[hostname] if now - t < 300]
        recent = _crash_events[hostname]
        last_alert = _crash_storm_last_alert.get(hostname, 0)
        over_threshold = len(recent) >= CRASH_STORM_THRESHOLD
        # Confirmation gate: require the storm to persist across CRASH_STORM_CONFIRM
        # separate detection moments (>= CRASH_STORM_CONFIRM_GAP apart) before paging.
        confirm = _crash_storm_confirm[hostname]
        if over_threshold:
            if now - confirm[1] >= CRASH_STORM_CONFIRM_GAP:
                confirm[0] += 1
                confirm[1] = now
        else:
            confirm[0] = 0  # storm subsided — reset, demand fresh confirmation next time
        confirmed = over_threshold and confirm[0] >= CRASH_STORM_CONFIRM
        if confirmed and (now - last_alert) > CRASH_STORM_COOLDOWN:
            _crash_storm_last_alert[hostname] = now
            confirm[0] = 0  # consume confirmation; next storm must re-confirm
            from collections import Counter
            proc_counts = Counter(p for _, p in recent)
            breakdown = ", ".join(f"{p}({c})" for p, c in proc_counts.most_common(5))
            top_proc = proc_counts.most_common(1)[0][0]
            hint = ""
            if top_proc in ("bird", "nsurlsessiond", "cloudd"):
                hint = " — likely CloudKit/iCloud sync issue, usually transient"
            elif top_proc in ("mds", "mds_stores", "mdworker"):
                hint = " — Spotlight indexing crash, usually self-resolves"
            elif top_proc in ("kernel", "WindowServer"):
                hint = " — system-level crash, may need restart"
            return {
                "threat_type": "crash_storm",
                "signature": f"{len(recent)} crashes in 5min on {hostname}: {breakdown}{hint}",
                "action": "detected",
                "direction": "local",
                "src_addr": event.get("source_ip"),
                "dst_addr": None,
                "src_port": None,
                "dst_port": None,
                "severity_level": "warning",
            }

    # 5. Suspicious DNS — queries to known-bad TLDs. The queried NAME must end in the TLD:
    # a bare substring test paged 3,900 times in 14 days on ".ga" in attester.gateway.icloud.com,
    # ".cc" in ccgateway.net, ".ml" in mlcdn.com and on postgres STATEMENT logs quoting '%.ga%'
    # (incident #3675, 2026-10-05). The resolver on nova-core logs the LAN's queries, so the
    # "source" host is the resolver, not the client — the client is in the message.
    qm = DNS_QUERY_RE.search(msg)
    if qm:
        qname = qm.group(1).lower().rstrip(".")
        tld = "." + qname.rsplit(".", 1)[-1]
        if tld in SUSPICIOUS_TLDS:
            return {
                "threat_type": "suspicious_dns",
                "signature": f"DNS query to suspicious TLD ({tld}) from {hostname}: {qname}",
                "action": "detected",
                "direction": "outbound",
                "src_addr": event.get("source_ip"),
                "dst_addr": None,
                "src_port": None,
                "dst_port": 53,
                "severity_level": "warning",
            }

    # 6. Time-of-day anomaly — auth events between 1am-5am local
    local_hour = datetime.now().hour
    if 1 <= local_hour <= 5:
        if any(p.search(msg) for p in AUTH_PATTERNS) or SUDO_RE.search(msg):
            return {
                "threat_type": "off_hours_auth",
                "signature": f"Auth activity at {local_hour}:xx from {hostname}",
                "action": "detected",
                "direction": "local",
                "src_addr": event.get("source_ip"),
                "dst_addr": None,
                "src_port": None,
                "dst_port": None,
                "severity_level": "warning",
            }

    # 7. Volume spike — device sending 10x its baseline hourly rate
    if len(_device_event_counts[hostname]) >= 24:
        baseline = sum(_device_event_counts[hostname]) / len(_device_event_counts[hostname])
        current = _device_hour_count[hostname]
        if baseline > 10 and current > baseline * 10:
            spike_key = f"volume_spike:{hostname}"
            if spike_key not in _recent_alerts or now - _recent_alerts.get(spike_key, 0) > 3600:
                _recent_alerts[spike_key] = now
                return {
                    "threat_type": "volume_spike",
                    "signature": f"Volume spike on {hostname}: {current}/hr vs baseline {baseline:.0f}/hr (10x)",
                    "action": "detected",
                    "direction": "local",
                    "src_addr": event.get("source_ip"),
                    "dst_addr": None,
                    "src_port": None,
                    "dst_port": None,
                    "severity_level": "warning",
                }

    return None


def should_alert(threat: dict, event: dict) -> bool:
    """Check dedup window — only alert once per (signature_prefix, src) per DEDUP_WINDOW."""
    # threat_key drops timestamps and counters: the raw [:60] prefix began with the syslog timestamp, so no two
    # repeats ever matched (and "hit 5 ports" / "hit 9 ports" now normalise together too)
    sig_key = threat_key(threat, event)
    now = time.time()
    last = _recent_alerts.get(sig_key)
    if last and now - last < DEDUP_WINDOW:
        return False
    _recent_alerts[sig_key] = now
    return True


def should_alert_scan(threat: dict, event: dict) -> bool:
    """Rate-limit scan alerts — only fire if 5+ scans from same source in 60s."""
    src = threat.get("src_addr") or event.get("source_ip") or "unknown"
    now = time.time()
    _scan_events[src].append(now)
    recent = [t for t in _scan_events[src] if now - t < SCAN_WINDOW]
    return len(recent) >= SCAN_THRESHOLD


def format_alert(threat: dict, event: dict) -> str:
    """Format a Slack alert message with full device context."""
    type_labels = {
        "ips": "IPS Alert",
        "firewall": "Firewall Block",
        "auth_failure": "Brute Force Detected",
        "c2_suspect": "C2 Connection Suspect",
        "lateral_movement": "Lateral Movement",
        "sensitive_access": "Sensitive Path Access",
        "crash_storm": "Crash Storm",
        "suspicious_dns": "Suspicious DNS",
        "off_hours_auth": "Off-Hours Auth Activity",
        "volume_spike": "Traffic Volume Spike",
    }
    label = type_labels.get(threat["threat_type"], "Security Event")
    sig = threat["signature"][:150]
    hostname = event.get("hostname") or "unknown"
    source_ip = event.get("source_ip") or "unknown"
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    msg_excerpt = event.get("message", "")[:200]

    # Host prominent in the TITLE line itself (not just the body) so the Slack
    # alert is identifiable at a glance: e.g. "Crash Storm — Office-M4-2 (192.168.1.6)".
    host_tag = f"{hostname} ({source_ip})" if source_ip != "unknown" else hostname
    lines = [f":rotating_light: *{label} — {host_tag}*"]
    lines.append(f"  Host: {hostname} ({source_ip})")
    lines.append(f"  Detail: {sig}")
    if threat.get("action"):
        lines.append(f"  Action: {threat['action'].title()}")
    if threat.get("src_addr"):
        src_str = threat['src_addr']
        if threat.get("src_port"):
            src_str += f":{threat['src_port']}"
        lines.append(f"  Source: {src_str}")
    if threat.get("dst_addr"):
        dst_str = threat['dst_addr']
        if threat.get("dst_port"):
            dst_str += f":{threat['dst_port']}"
        lines.append(f"  Target: {dst_str}")
    if threat.get("direction"):
        lines.append(f"  Direction: {threat['direction'].title()}")
    lines.append(f"  Time: {ts}")
    if msg_excerpt and threat["threat_type"] in ("ips", "firewall", "c2_suspect"):
        lines.append(f"  Raw: `{msg_excerpt}`")
    return "\n".join(lines)


# ── UDP Protocol ──────────────────────────────────────────────────────────────

class SyslogProtocol(asyncio.DatagramProtocol):
    def __init__(self, queue: asyncio.Queue):
        self._queue = queue

    def datagram_received(self, data: bytes, addr: tuple):
        global _msg_count
        _msg_count += 1
        event = parse_syslog(data, addr)
        if event:
            try:
                self._queue.put_nowait(event)
            except asyncio.QueueFull:
                pass  # drop under pressure


# ── DB Writer Task ────────────────────────────────────────────────────────────

async def db_writer(queue: asyncio.Queue, pool: asyncpg.Pool):
    """Batch-insert syslog events into PostgreSQL."""
    batch = []
    last_flush = time.time()

    while not _shutdown or not queue.empty():
        try:
            event = await asyncio.wait_for(queue.get(), timeout=BATCH_INTERVAL)
            batch.append(event)
        except asyncio.TimeoutError:
            pass

        if len(batch) >= BATCH_SIZE or (batch and time.time() - last_flush >= BATCH_INTERVAL):
            if batch:
                await _flush_batch(batch, pool)
                batch = []
                last_flush = time.time()

    if batch:
        await _flush_batch(batch, pool)


async def _flush_batch(batch: list, pool: asyncpg.Pool):
    """INSERT a batch of events."""
    try:
        async with pool.acquire() as conn:
            await conn.executemany(
                """INSERT INTO syslog_events
                   (timestamp, hostname, facility, severity, app_name, proc_id, msg_id,
                    message, source_ip, threat_type, signature, action, direction,
                    src_addr, dst_addr, src_port, dst_port, alert_fired)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::inet,$10,$11,$12,$13,$14::inet,$15::inet,$16,$17,$18)""",
                [(
                    e.get("timestamp"),
                    e.get("hostname"),
                    e.get("facility"),
                    e.get("severity"),
                    e.get("app_name"),
                    e.get("proc_id"),
                    e.get("msg_id"),
                    e.get("message", ""),
                    e.get("source_ip"),
                    e.get("_threat", {}).get("threat_type") if e.get("_threat") else None,
                    e.get("_threat", {}).get("signature") if e.get("_threat") else None,
                    e.get("_threat", {}).get("action") if e.get("_threat") else None,
                    e.get("_threat", {}).get("direction") if e.get("_threat") else None,
                    e.get("_threat", {}).get("src_addr") if e.get("_threat") else None,
                    e.get("_threat", {}).get("dst_addr") if e.get("_threat") else None,
                    e.get("_threat", {}).get("src_port") if e.get("_threat") else None,
                    e.get("_threat", {}).get("dst_port") if e.get("_threat") else None,
                    e.get("_alert_fired", False),
                ) for e in batch]
            )
    except Exception as exc:
        log(f"DB write error: {exc}", "ERROR")


# ── Threat Detector Task ──────────────────────────────────────────────────────

async def threat_detector(queue: asyncio.Queue, db_queue: asyncio.Queue):
    """Check each event for threats and fire alerts."""
    global _threat_count

    while not _shutdown or not queue.empty():
        try:
            event = await asyncio.wait_for(queue.get(), timeout=1.0)
        except asyncio.TimeoutError:
            continue

        threat = detect_threat(event) or detect_anomaly(event)
        if threat:
            _threat_count += 1
            event["_threat"] = threat
            severity = threat.get("severity_level", "info")

            fire_alert = False

            # Suppress alerts for inbound blocks from external IPs — internet noise
            is_inbound_external = (
                threat.get("direction") == "inbound"
                and threat.get("action") in ("blocked", "block", "drop", "dropped")
                and threat.get("src_addr")
                and not threat["src_addr"].startswith("192.168.")
            )

            if is_inbound_external:
                pass  # store in DB silently, no alert
            elif severity == "critical":
                fire_alert = should_alert(threat, event)
            elif severity == "warning" and threat["threat_type"] == "scan":
                fire_alert = should_alert_scan(threat, event)
            elif severity == "warning":
                fire_alert = should_alert(threat, event)

            if fire_alert:
                event["_alert_fired"] = True
                alert_text = format_alert(threat, event)
                alert_lines = alert_text.split("\n")
                alert_title = re.sub(r"[:*]|rotating_light", "", alert_lines[0]).strip()
                notify(
                    alert_title or "Security Event",
                    body="\n".join(alert_lines[1:]),
                    level="critical" if severity == "critical" else "warning",
                    category=threat.get("threat_type") or "security",
                    dedup_key=f"syslog-threat-{threat.get('threat_type')}-"
                              f"{threat.get('src_addr') or event.get('source_ip')}",
                    meta={"host": event.get("hostname") or event.get("source_ip"),
                          "threat_type": threat.get("threat_type")},
                )

                if severity == "critical" and should_journal(threat, event):
                    _fire_journal_alert(threat, event)

        # Forward to DB writer
        try:
            db_queue.put_nowait(event)
        except asyncio.QueueFull:
            pass


_journaled: dict = {}


def should_journal(threat: dict, event: dict) -> bool:
    """A breaking journal article at most once per distinct threat per JOURNAL_DEDUP_WINDOW."""
    key, now = threat_key(threat, event), time.time()
    if now - _journaled.get(key, 0) < JOURNAL_DEDUP_WINDOW:
        return False
    _journaled[key] = now
    return True


def _fire_journal_alert(threat: dict, event: dict):
    """Trigger a breaking journal security article."""
    try:
        trigger = f"IPS: {threat.get('signature', 'Unknown')[:80]}"
        hostname = event.get("hostname") or event.get("source_ip") or "unknown"
        details = (
            f"Threat detected on {hostname}. "
            f"Type: {threat.get('threat_type')}. "
            f"Action: {threat.get('action')}. "
            f"Source: {threat.get('src_addr') or 'unknown'}. "
            f"Direction: {threat.get('direction') or 'unknown'}."
        )
        subprocess.Popen([
            sys.executable,
            str(Path.home() / ".openclaw/scripts/nova_journal_security.py"),
            "breaking", trigger, details,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        log(f"Journal alert error: {exc}", "ERROR")


# ── Retention Purge ───────────────────────────────────────────────────────────

async def retention_purge(pool: asyncpg.Pool):
    """Daily purge of old syslog events."""
    while not _shutdown:
        await asyncio.sleep(3600)
        try:
            async with pool.acquire() as conn:
                deleted_normal = await conn.execute(
                    "DELETE FROM syslog_events WHERE received_at < now() - interval '%s days' AND threat_type IS NULL" % RETENTION_DAYS
                )
                deleted_threat = await conn.execute(
                    "DELETE FROM syslog_events WHERE received_at < now() - interval '%s days' AND threat_type IS NOT NULL" % THREAT_RETENTION_DAYS
                )
                log(f"Retention purge: {deleted_normal}, {deleted_threat}")
        except Exception as exc:
            log(f"Purge error: {exc}", "ERROR")


# ── HTTP Health/Stats API ─────────────────────────────────────────────────────

async def handle_health(request):
    queue_size = request.app.get("_queue_stats", {}).get("size", 0)
    status = 200 if queue_size < 5000 else 503
    return web.json_response({
        "status": "ok" if status == 200 else "degraded",
        "version": VERSION,
        "uptime_s": int(time.time() - _start_time),
        "pid": os.getpid(),
        "queue_size": queue_size,
    }, status=status)


async def handle_stats(request):
    pool = request.app["pool"]
    try:
        async with pool.acquire() as conn:
            total = await conn.fetchval("SELECT count(*) FROM syslog_events")
            last_hour = await conn.fetchval(
                "SELECT count(*) FROM syslog_events WHERE received_at > now() - interval '1 hour'")
            threats_24h = await conn.fetchval(
                "SELECT count(*) FROM syslog_events WHERE threat_type IS NOT NULL AND received_at > now() - interval '24 hours'")
            top_sources = await conn.fetch(
                "SELECT hostname, count(*) as cnt FROM syslog_events "
                "WHERE received_at > now() - interval '24 hours' AND hostname IS NOT NULL "
                "GROUP BY hostname ORDER BY cnt DESC LIMIT 10")
            recent_threats = await conn.fetch(
                "SELECT received_at, hostname, signature, src_addr, action "
                "FROM syslog_events WHERE threat_type IS NOT NULL "
                "ORDER BY received_at DESC LIMIT 10")
    except Exception:
        total = last_hour = threats_24h = 0
        top_sources = recent_threats = []

    return web.json_response({
        "messages_total": total,
        "messages_last_hour": last_hour,
        "threats_last_24h": threats_24h,
        "threats_total_session": _threat_count,
        "messages_total_session": _msg_count,
        "top_sources": [{"hostname": r["hostname"], "count": r["cnt"]} for r in top_sources],
        "recent_threats": [
            {"ts": r["received_at"].isoformat(), "hostname": r["hostname"],
             "signature": r["signature"], "src": str(r["src_addr"]) if r["src_addr"] else None,
             "action": r["action"]}
            for r in recent_threats
        ],
    })


# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    global _shutdown

    log(f"Nova Syslog Server v{VERSION} starting...")
    log(f"  UDP: {BIND_ADDR}:{SYSLOG_PORT}")
    log(f"  HTTP: {BIND_ADDR}:{HTTP_PORT}")
    log(f"  DB: {DB_DSN}")

    pool = await asyncpg.create_pool(DB_DSN, min_size=2, max_size=5)
    log("PostgreSQL pool ready")

    # Queues
    ingest_queue = asyncio.Queue(maxsize=QUEUE_MAX)
    db_queue = asyncio.Queue(maxsize=QUEUE_MAX)

    # UDP listener
    loop = asyncio.get_event_loop()
    transport, protocol = await loop.create_datagram_endpoint(
        lambda: SyslogProtocol(ingest_queue),
        local_addr=(BIND_ADDR, SYSLOG_PORT),
    )
    log(f"UDP syslog listener active on :{SYSLOG_PORT}")

    # HTTP API
    app = web.Application()
    app["pool"] = pool
    app.router.add_get("/health", handle_health)
    app.router.add_get("/stats", handle_stats)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, BIND_ADDR, HTTP_PORT)
    await site.start()
    log(f"HTTP API active on :{HTTP_PORT}")

    # Shutdown handler
    def _signal_handler():
        global _shutdown
        _shutdown = True
        log("Shutdown signal received")

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _signal_handler)

    # Background tasks
    tasks = [
        asyncio.create_task(threat_detector(ingest_queue, db_queue)),
        asyncio.create_task(db_writer(db_queue, pool)),
        asyncio.create_task(retention_purge(pool)),
    ]

    # Queue size reporter for health endpoint
    _queue_stats = {"size": 0}
    app["_queue_stats"] = _queue_stats

    async def _update_queue_size():
        while not _shutdown:
            _queue_stats["size"] = ingest_queue.qsize() + db_queue.qsize()
            await asyncio.sleep(1)

    tasks.append(asyncio.create_task(_update_queue_size()))

    log("All systems go. Waiting for syslog messages...")

    async def _notify_startup():
        try:
            await asyncio.to_thread(
                notify,
                "Nova Syslog Server online",
                f"UDP :{SYSLOG_PORT} | HTTP :{HTTP_PORT}\nThreat detection active",
                "info",
                "syslog",
            )
        except Exception as exc:
            log(f"Startup notification failed (non-fatal): {exc}", "WARN")

    tasks.append(asyncio.create_task(_notify_startup()))

    # Run until shutdown
    while not _shutdown:
        await asyncio.sleep(1)

    # Graceful shutdown
    log("Shutting down...")
    transport.close()
    await runner.cleanup()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await pool.close()
    log("Shutdown complete.")


if __name__ == "__main__":
    asyncio.run(main())
