#!/usr/bin/env python3
"""nova_ssh_mesh.py — every Nova cluster node can ssh to every other node.

Each node gets its OWN login key ~/.ssh/id_nova_mesh (ed25519, no passphrase, so daemons and
agents on any node can use it without a GUI agent). Each node's authorized_keys carries a managed
block (# BEGIN nova-mesh ... # END nova-mesh) with every node's mesh key, restricted to the house
LAN with from="192.168.1.0/24". Each node's ~/.ssh/config gets a managed block AT THE TOP naming
every node (short name, FQDN and IP -> right user + mesh key), and ~/.ssh/known_hosts_nova holds
every node's ed25519 host key, read over an authenticated ssh session (so it is verified, never
TOFU, and never StrictHostKeyChecking=no).

Why per-node keys rather than the one "house key": the house key is passphrase-locked (unusable
by daemons, and the passphrase is not to hand), and a per-node key can be revoked by deleting one
line from the block without touching any other node.

State: PG nova_ops.nova_ssh_mesh (one row per node: address, user, mesh pubkey, host key,
secret-store readiness, last result, and the node's outbound reachability matrix).
Nodes that are down (nightly power schedule) are skipped and enrolled on the next pass: run hourly
from the scheduler on the Studio (task ssh_mesh). Idempotent; only public keys move.

Usage: nova_ssh_mesh.py [--no-verify]      selftest: nova_ssh_mesh.py selftest
Revoke a node: UPDATE nova_ssh_mesh SET enabled=false WHERE node='x'; next pass drops its key
everywhere (its own files are left alone). Retire any other key the same way: a disabled row whose
mesh_pub holds it (e.g. 'retired:office-old-key'); it is grep -vF'd out of every authorized_keys.
"""
from __future__ import annotations
import json, os, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor

LAN = "192.168.1.0/24"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5"]
PG = ["psql", "-h", os.environ.get("NOVA_PG_HOST", "localhost"), "-U", "kochj", "-d", "nova_ops", "-qtA", "-v", "ON_ERROR_STOP=1"]

ENROLL = r"""
set -e
umask 077; mkdir -p ~/.ssh; chmod 700 ~/.ssh
[ -f ~/.ssh/id_nova_mesh ] || ssh-keygen -q -t ed25519 -N '' -C "nova-mesh $(hostname -s) $(date +%F)" -f ~/.ssh/id_nova_mesh
echo "PUB $(cat ~/.ssh/id_nova_mesh.pub)"
echo "HOSTKEY $(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)"
s=""
if [ "$(uname -s)" = Darwin ]; then
  for k in nova-secret-key nova-op-token; do security find-generic-password -s $k >/dev/null 2>&1 && s="$s $k"; done
else
  for k in nova-secret-key op-token; do [ -f /etc/nova/$k.cred ] || [ -f /etc/nova/$k.env ] && s="$s $k"; done
fi
[ -f ~/.pgpass ] && s="$s pgpass"
echo "SECRETS$s"
"""

# Replace (or add) a marked block in a file. Block content arrives base64'd as $1; $3=top puts it first.
APPLY_FN = r"""
apply() { f=$2; touch "$f"; chmod 600 "$f"; [ -f "$f.bak-nova-mesh" ] || cp -p "$f" "$f.bak-nova-mesh"
  awk '/^# BEGIN nova-mesh/{s=1;next} /^# END nova-mesh/{s=0;next} !s' "$f" > "$f.tmp"
  b=$(printf '%s' "$1" | base64 -d 2>/dev/null || printf '%s' "$1" | base64 -D)
  if [ "$3" = top ]; then { printf '%s\n' "$b"; cat "$f.tmp"; } > "$f.new"; else { cat "$f.tmp"; printf '%s\n' "$b"; } > "$f.new"; fi
  chmod 600 "$f.new"; mv "$f.new" "$f"; rm -f "$f.tmp"; }
"""


def b64(s: str) -> str:
    import base64
    return base64.b64encode(s.encode()).decode()


def pg(sql: str, *args) -> str:
    vs = []
    for i, a in enumerate(args):
        vs += ["-v", f"a{i}={a}"]
    return subprocess.run(PG + vs, input=sql, capture_output=True, text=True, check=True).stdout


def target(n: dict) -> str:
    return f"{n['ssh_user']}@{n['addr']}"


def ssh(n: dict, script: str, timeout=40) -> subprocess.CompletedProcess:
    return subprocess.run(SSH + [target(n), "bash -s"], input=script, capture_output=True, text=True, timeout=timeout)


# ── pure core (selftested) ───────────────────────────────────────────────────
def blocks(nodes: list[dict]) -> tuple[str, str, str]:
    """-> (authorized_keys block, ssh config block, known_hosts_nova file) from enrolled nodes."""
    # Sorted: the table has no row order, and an unsorted block rewrote authorized_keys with the
    # same keys in a new order most hours, which the file-integrity monitor reported every time.
    live = sorted((n for n in nodes if n.get("enabled", True) and n.get("mesh_pub")), key=lambda n: n["node"])
    ak = ["# BEGIN nova-mesh (managed by nova_ssh_mesh.py, edits are overwritten)"]
    ak += [f'from="{LAN}" {n["mesh_pub"]}' for n in live]
    ak.append("# END nova-mesh")
    cf = ["# BEGIN nova-mesh (managed by nova_ssh_mesh.py, edits are overwritten)"]
    for n in sorted(nodes, key=lambda n: n["node"]):
        if not n.get("enabled", True):
            continue
        cf += [f"Host {n['node']} {n['node']}.digitalnoise.net {n['addr']}",
               f"    HostName {n['addr']}", f"    User {n['ssh_user']}",
               "    IdentityFile ~/.ssh/id_nova_mesh",
               "    UserKnownHostsFile ~/.ssh/known_hosts_nova ~/.ssh/known_hosts"]
    cf.append("# END nova-mesh")
    kh = [f"{n['node']},{n['node']}.digitalnoise.net,{n['addr']} {n['host_key']}" for n in live if n.get("host_key")]
    return "\n".join(ak), "\n".join(cf), "\n".join(kh) + "\n"


def revoked(nodes: list[dict]) -> list[str]:
    """Key blobs (field 2) of disabled rows: stripped from authorized_keys everywhere, in or out of the block."""
    return [n["mesh_pub"].split()[1] for n in nodes if not n.get("enabled", True) and n.get("mesh_pub")]


def strip_script(revoke, f="~/.ssh/authorized_keys") -> str:
    return "".join(f"touch {f}; grep -vF {r} {f} > {f}.strip; chmod 600 {f}.strip; mv {f}.strip {f}\n" for r in revoke)


def push_script(ak: str, cf: str, kh: str, revoke=()) -> str:
    return (APPLY_FN + strip_script(revoke) + f"apply {b64(ak)} ~/.ssh/authorized_keys bottom\n"
            f"apply {b64(cf)} ~/.ssh/config top\n"
            f"umask 077; printf '%s' {b64(kh)} | (base64 -d 2>/dev/null || base64 -D) > ~/.ssh/known_hosts_nova.new "
            "&& mv ~/.ssh/known_hosts_nova.new ~/.ssh/known_hosts_nova\necho PUSHED\n")


def verify_script(names: list[str]) -> str:
    return ("for h in " + " ".join(names) + "; do "
            "if ssh -o BatchMode=yes -o ConnectTimeout=5 -o IdentitiesOnly=yes -i ~/.ssh/id_nova_mesh $h true </dev/null >/dev/null 2>&1; "
            "then echo \"OK $h\"; else echo \"FAIL $h\"; fi & done; wait\n")


# ── run ──────────────────────────────────────────────────────────────────────
def load() -> list[dict]:
    out = pg("SELECT coalesce(json_agg(t),'[]') FROM nova_ssh_mesh t")
    return json.loads(out or "[]")


def enroll(n: dict) -> dict:
    try:
        r = ssh(n, ENROLL)
    except subprocess.TimeoutExpired:
        return {"node": n["node"], "up": False, "err": "timeout"}
    if r.returncode != 0:
        return {"node": n["node"], "up": False, "err": (r.stderr.strip().splitlines() or ["rc %d" % r.returncode])[-1][:200]}
    res = {"node": n["node"], "up": True}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        if k == "PUB":
            res["mesh_pub"] = v.strip()
        elif k == "HOSTKEY":
            res["host_key"] = v.strip()
        elif k == "SECRETS":
            res["secrets"] = v.split()
    return res


def main() -> int:
    if sys.argv[1:] == ["selftest"]:
        return selftest()
    nodes = [n for n in load() if n["enabled"]]
    with ThreadPoolExecutor(12) as ex:
        res = {r["node"]: r for r in ex.map(enroll, nodes)}
    for r in res.values():
        if r["up"]:
            pg("UPDATE nova_ssh_mesh SET mesh_pub=:'a1', host_key=:'a2', secrets=:'a3'::jsonb, last_seen=now(), "
               "enrolled_at=coalesce(enrolled_at, now()), last_error=NULL WHERE node=:'a0'",
               r["node"], r.get("mesh_pub", ""), r.get("host_key", ""), json.dumps(r.get("secrets", [])))
        else:
            pg("UPDATE nova_ssh_mesh SET last_error=:'a1' WHERE node=:'a0'", r["node"], r["err"])
    nodes = load()
    ak, cf, kh = blocks(nodes)
    up = [n for n in nodes if n["enabled"] and res.get(n["node"], {}).get("up")]
    script = push_script(ak, cf, kh, revoked(nodes))
    with ThreadPoolExecutor(12) as ex:
        pushed = dict(zip([n["node"] for n in up], ex.map(lambda n: "PUSHED" in ssh(n, script).stdout, up)))
    matrix = {}
    if "--no-verify" not in sys.argv:
        names = [n["node"] for n in up]
        with ThreadPoolExecutor(12) as ex:
            outs = ex.map(lambda n: ssh(n, verify_script([x for x in names if x != n["node"]]), timeout=60).stdout, up)
            for n, out in zip(up, outs):
                matrix[n["node"]] = {l.split()[1]: l.split()[0] == "OK" for l in out.splitlines() if l.startswith(("OK ", "FAIL "))}
                pg("UPDATE nova_ssh_mesh SET matrix=:'a1'::jsonb, verified_at=now() WHERE node=:'a0'", n["node"], json.dumps(matrix[n["node"]]))
    down = sorted(set(res) - {n["node"] for n in up})
    fails = sorted(f"{s}->{d}" for s, m in matrix.items() for d, ok in m.items() if not ok)
    print(json.dumps({"up": len(up), "down": down, "pushed_failed": [k for k, v in pushed.items() if not v],
                      "pairs_ok": sum(v for m in matrix.values() for v in m.values()), "pairs_failed": fails}))
    return 1 if fails or not all(pushed.values()) else 0


def selftest() -> int:
    ns = [{"node": "a", "addr": "192.168.1.1", "ssh_user": "u", "mesh_pub": "ssh-ed25519 AAA a", "host_key": "ssh-ed25519 HHH", "enabled": True},
          {"node": "b", "addr": "192.168.1.2", "ssh_user": "v", "mesh_pub": "ssh-ed25519 BBB b", "host_key": "ssh-ed25519 III", "enabled": False},
          {"node": "c", "addr": "192.168.1.3", "ssh_user": "w", "mesh_pub": None, "host_key": None, "enabled": True}]
    ak, cf, kh = blocks(ns)
    assert 'from="192.168.1.0/24" ssh-ed25519 AAA a' in ak and "BBB" not in ak, ak
    assert "Host c c.digitalnoise.net 192.168.1.3" in cf and "Host b " not in cf, cf
    assert kh == "a,a.digitalnoise.net,192.168.1.1 ssh-ed25519 HHH\n", kh
    zs = [dict(ns[0], node=x, mesh_pub=f"ssh-ed25519 K{x} {x}") for x in "zay"]
    assert blocks(zs)[0] == blocks(zs[::-1])[0] and blocks(zs)[0].index("Ka") < blocks(zs)[0].index("Kz")   # row order never reorders keys
    # the shell apply() must replace an old block, keep foreign lines, and put the config block on top
    import tempfile
    d = tempfile.mkdtemp()
    f = os.path.join(d, "cfg")
    open(f, "w").write("Host x\n# BEGIN nova-mesh\nold\n# END nova-mesh\nHost y\n")
    subprocess.run(["bash", "-c", APPLY_FN + f"apply {b64(cf)} {f} top"], check=True)
    got = open(f).read()
    assert got.startswith("# BEGIN nova-mesh") and "old" not in got and "Host x\nHost y" in got, got
    subprocess.run(["bash", "-c", APPLY_FN + f"apply {b64(ak)} {f} bottom"], check=True)
    assert open(f).read().count("# BEGIN nova-mesh") == 1
    assert revoked(ns) == ["BBB"]
    open(f, "w").write("ssh-ed25519 BBB old\nssh-ed25519 KEEP x\n")
    subprocess.run(["bash", "-c", strip_script(["BBB"], f)], check=True)
    assert open(f).read() == "ssh-ed25519 KEEP x\n", open(f).read()
    print("selftest ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
