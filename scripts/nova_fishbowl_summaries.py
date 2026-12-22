#!/usr/bin/env python3
"""nova_fishbowl_summaries.py — maintain an up-to-date dossier on each person in the
fishbowl / watch-community scene, synthesized from Nova's `fishbowl` memories.

For each person: pull their fishbowl memories (their channels + anything that mentions
them), have Nova write/refresh a dossier (who they are, allies/beefs, recent drama),
store the current version in nova_ops.fishbowl_people, save a recallable copy into the
fishbowl vector, and post it to #nova-info. Run on a schedule so they stay current.

2026-12-22 rebuild (Jordan: "you must have new information now"): a dossier used to be written from the 40 newest
memories whose text contained the name anywhere ("Ali" matched "quality", "Curl" matched "Curly"), so it described
last night's chat and nothing else, and one person could hold three rows. Now:
  * evidence() matches whole words across EVERY stream on file, reports mentions / streams / first and last date /
    home channels, and samples excerpts from the whole timeline (newest first, then evenly spread back to the start);
  * the model must first rule on the name: PERSON, NOT_A_PERSON (a brand, a celebrity, a first name several people
    share) or ALIAS_OF another roster name. The row's kind records the ruling ('ignored', 'alias'), so junk and
    duplicates leave the roster and stay out. An alias row is a tombstone: its name is searched as part of the person
    it points to. To undo a ruling, set the row's kind back to 'guest';
  * a name seen fewer than MIN_MENTIONS times or in fewer than MIN_STREAMS streams gets no dossier;
  * a dossier is rewritten only when streams newer than it mention the person (--all rewrites everything).
"""
import argparse
import re
from concurrent.futures import ThreadPoolExecutor
import sys
from pathlib import Path

import psycopg2

sys.path.insert(0, str(Path(__file__).parent))
import nova_config
import nova_journal as nj
import nova_voice

import nova_dsn as _nova_dsn  # noqa: E402
MEM_DSN = _nova_dsn.pg_dsn("nova_memories")
import nova_dsn as _nova_dsn  # noqa: E402
import nova_pg_schema  # noqa: E402 — lock-safe ensure-schema DDL (2026-10-15)
OPS_DSN = _nova_dsn.pg_dsn("nova_ops")

# The cast. They all feud/ally with each other in the same scene — linked in `fishbowl`.
PEOPLE = [
    {"name": "Watch Nicholas", "aliases": ["watch nicholas", "nicholas"],
     "channels": ["@WatchNicholasLivestream1", "@watchnicholasstreams"]},
    # Paul Pluta is Archie's own name and @PaulPlutaPrestige his third channel (its streams are titled "AC3 LIVE"),
    # so he is one entry, not two.
    {"name": "Archie Luxury", "aliases": ["archie luxury", "archieluxury", "archie", "ac3", "paul pluta", "paulpluta",
                                          "pluta"],
     "channels": ["@ARCHIELUXURY", "@ArchieLuxuryLivestream", "@PaulPlutaPrestige"]},
    {"name": "Marcelo", "aliases": ["marcelo"], "channels": ["@Marcelotime"]},
    {"name": "Oisin O'Malley", "aliases": ["oisin", "o'malley", "omalley"],
     "channels": ["@oisinomalley", "@oisinomalleylive"]},
    {"name": "The Franchise Club", "aliases": ["franchise club", "the franchise"],
     "channels": ["@TheFranchiseClub", "@theFranchiseClubs"]},
    {"name": "TP Gentleman", "aliases": ["tp gentleman", "tpgentleman", "tp gent"],
     "channels": ["r/TheTpGentleman"]},
    # Curly hosts the Franchise Club streams (Jordan's ground truth names him in that crew; chat addresses the
    # streams to him). A host seldom says his own name, so without this entry he reads as a guest.
    {"name": "Curly", "aliases": ["curly", "uncle curly"], "channels": ["@TheFranchiseClub (host)"]},
    {"name": "Watch Hangout", "aliases": ["watch hangout", "watchhangout"],
     "channels": ["@WatchHangout"]},
    {"name": "Mookie", "aliases": ["mookie", "mookieverse", "the mookieverse"],
     "channels": ["@themookieverse"]},
    {"name": "The Escapement Show", "aliases": ["escapement", "escapement show", "the escapement"],
     "channels": ["@theescapementshow"]},
    {"name": "Angelic Slayer", "aliases": ["angelic slayer", "angelicslayer"],
     "channels": ["@angelic_slayer"]},
    {"name": "The Wrist Chick", "aliases": ["wrist chick", "the wrist chick", "wristchick"],
     "channels": ["@TheWristChick"]},
    {"name": "Red Shovel", "aliases": ["red shovel", "redshovel"],
     "channels": ["@redshovel"]},
    {"name": "Doxx Report", "aliases": ["doxx report", "doxxreport", "doxx"],
     "channels": ["@doxxreport"]},
    {"name": "Tim Write", "aliases": ["tim write", "timwrite"],
     "channels": ["@TimWrite"]},
    {"name": "Paul Thorpe", "aliases": ["paul thorpe", "paulthorpe", "thorpe"],
     "channels": ["@PaulThorpeOfficial"]},
    {"name": "Bear Clooney", "aliases": ["bear clooney", "bearclooney"],
     "channels": ["@bearclooneywatches4186"]},
    {"name": "Horology Dungeon", "aliases": ["horology dungeon", "ac3dungeon", "the dungeon"],
     "channels": ["@AC3Dungeon"]},
    {"name": "Morty's Diner", "aliases": ["morty's diner", "mortys diner", "morty"],
     "channels": ["@MortysDiner"]},
    {"name": "Watch Trapper", "aliases": ["watch trapper", "watchtrapper"],
     "channels": ["@Watchtrapper"]},
    {"name": "Watch Reporter", "aliases": ["watch reporter", "watchreporter"],
     "channels": ["@WatchReporter"]},
    {"name": "TP Gentleman", "aliases": ["tp gentleman", "timepiece gentleman", "anthony farrer", "the timepiece gentleman"],
     "channels": ["@Thetimepiecegentleman"]},
    {"name": "Roman Sharf", "aliases": ["roman sharf", "luxury bazaar", "luxbazaar"],
     "channels": ["@RomanSharf"]},
    {"name": "Grey Market Podcast", "aliases": ["grey market podcast", "gray market podcast", "grey market pod"],
     "channels": ["@greymarketpod"]},
    {"name": "The Crama Reels", "aliases": ["crama reels", "the crama reels", "crama"],
     "channels": ["@TheCramaReels"]},
]

# CURATED FACTS — Jordan's ground truth (Fishbowl moral alignment, Piccolino, Farrer). Moved 2026-11-12 to
# nova_scene_facts.py, the single shared home: edit it THERE. nova_journal.call_openrouter now appends it to every
# LLM call that touches the scene; re-exported here so `from nova_fishbowl_summaries import KNOWN_FACTS` keeps working.
from nova_scene_facts import KNOWN_FACTS  # noqa: E402,F401


def source_links(rows, limit=12):
    """Markdown bullet list of the streams/posts a fishbowl article draws on, from
    memory rows whose LAST column is the jsonb metadata. Streams carry a direct
    url; Reddit rows only carry post_id+subreddit, so the permalink is rebuilt.
    Deduped by url, input order kept (callers pass newest-first). Shared by
    nova_fishbowl_daily.py and nova_opinion_fishbowl.py (Jordan 2026-09-13: every
    fishbowl article must cite which streams/posts it is about, with URLs)."""
    seen, out = set(), []
    for r in rows:
        md = r[-1] or {}
        t = md.get("type")
        if t == "fishbowl_stream":
            url = md.get("url")
            label = f'{md.get("channel", "stream")} — {md.get("title", "")}'
        elif t == "reddit":
            pid = (md.get("post_id") or "").removeprefix("t3_")
            sub = md.get("subreddit") or ""
            url = f"https://www.reddit.com/r/{sub}/comments/{pid}/" if pid and sub else None
            label = f'r/{sub} — {md.get("title", "post")}'
        else:
            url = md.get("url")
            label = md.get("title") or url or ""
        if not url or url in seen:
            continue
        seen.add(url)
        label = label.strip(" —").replace("]", ")")
        if len(label) > 90:
            label = label[:87] + "…"
        out.append(f"- [{label}]({url})")
        if len(out) >= limit:
            break
    return "\n".join(out)


def log(m):
    print(f"[fishbowl-summary] {m}", flush=True)


def slack(m):
    try:
        nova_config.post_both(m, slack_channel=nova_config.SLACK_FEED, discord_channel=None)
    except Exception as e:
        log(f"slack: {e}")


SIGNATURES = [
    ("Watch Nicholas", "watch nicholas, nicholas", "@WatchNicholasLivestream1, @watchnicholasstreams",
     "Very distinctive voice/cadence; repeats catchphrases constantly, esp. \"It's Hard\"."),
    ("Curly", "curly, uncle curly", "@TheFranchiseClub (host)",
     "Host voice of The Franchise Club streams: reads super chats aloud (\"Super chat reads...\"), starts sentences "
     "with \"Listen,\" and \"You know what?\", shrugs with \"What can I do?\"."),
]


def ensure_people(cur):
    cur.execute("CREATE TABLE IF NOT EXISTS fishbowl_people ("
                "name text PRIMARY KEY, aliases text, channels text, summary text, "
                "n_mem int, kind text DEFAULT 'cast', signature text, "
                "updated_at timestamptz DEFAULT now())")
    nova_pg_schema.safe_ddl(cur, "ALTER TABLE fishbowl_people ADD COLUMN IF NOT EXISTS kind text DEFAULT 'cast'")
    nova_pg_schema.safe_ddl(cur, "ALTER TABLE fishbowl_people ADD COLUMN IF NOT EXISTS signature text")
    cur.execute("CREATE TABLE IF NOT EXISTS fishbowl_scanned ("
                "video_id text PRIMARY KEY, scanned_at timestamptz DEFAULT now())")
    # seed known speech signatures (text-based speaker ID — no voice diarization needed)
    for row in SIGNATURES:
        cur.execute("INSERT INTO fishbowl_people (name,aliases,channels,kind,signature) VALUES "
                    "(%s,%s,%s,'cast',%s) ON CONFLICT (name) DO UPDATE SET signature=EXCLUDED.signature, kind='cast'", row)


MIN_MENTIONS, MIN_STREAMS = 15, 3     # below either, there is not enough on file to describe anyone
RECENT, SPREAD, WINDOW = 40, 50, 380  # excerpts: newest N + N spread over the older ones; chars kept each side of the name
STREAMS = "source='fishbowl' AND metadata->>'type'='fishbowl_stream' AND superseded_by IS NULL"


def alias_pattern(aliases):
    """One case-insensitive whole-word pattern for all of a person's names. The same text works in PostgreSQL and
    in Python once \\m/\\M are swapped for \\b, so SQL finds the rows and Python cuts the excerpt."""
    parts = []
    for a in sorted({a.strip() for a in aliases if a and a.strip()}, key=len, reverse=True):
        body = re.sub(r"[^\w\s]", lambda m: "\\" + m.group(0), a)            # escape punctuation only
        body = re.sub(r"\s+", r"\\s+", body)
        parts.append((r"\m" if a[0].isalnum() else "") + body + (r"\M" if a[-1].isalnum() else ""))
    return "(" + "|".join(parts) + ")"


def excerpt(text, pattern):
    """The part of a transcript/chat chunk around the first mention, on one line."""
    m = re.search(pattern.replace(r"\m", r"\b").replace(r"\M", r"\b"), text, re.I)
    at = m.start() if m else 0
    cut = text[max(0, at - WINDOW):at + WINDOW]
    return ("…" if at > WINDOW else "") + re.sub(r"\s+", " ", cut).strip() + "…"


def evidence(memcur, aliases):
    """Everything on file about one person: counts across all streams, plus excerpts sampled from the whole timeline.
    Returns None when the name never appears."""
    pat = alias_pattern(aliases)
    memcur.execute(f"SELECT count(*), count(DISTINCT metadata->>'video_id'), min(created_at), max(created_at) "
                   f"FROM memories WHERE {STREAMS} AND text ~* %s", (pat,))
    n, streams, first, last = memcur.fetchone() or (0, 0, None, None)
    if not n:
        return None
    memcur.execute(f"SELECT metadata->>'channel', count(DISTINCT metadata->>'video_id') FROM memories "
                   f"WHERE {STREAMS} AND text ~* %s GROUP BY 1 ORDER BY 2 DESC LIMIT 6", (pat,))
    channels = [(c or "unknown", k) for c, k in memcur.fetchall()]
    memcur.execute(f"WITH m AS (SELECT text, created_at, metadata->>'channel' ch, metadata->>'part' part, "
                   f"row_number() OVER (ORDER BY created_at DESC) rn, count(*) OVER () n "
                   f"FROM memories WHERE {STREAMS} AND text ~* %s) "
                   f"SELECT created_at, ch, part, text FROM m "
                   f"WHERE rn <= %s OR (rn - %s) %% GREATEST((n - %s) / %s, 1) = 0 "
                   f"ORDER BY created_at DESC LIMIT %s", (pat, RECENT, RECENT, RECENT, SPREAD, RECENT + SPREAD))
    rows = [f"[{d:%Y-%m-%d} · {ch or 'unknown'} · {part or 'transcript'}] {excerpt(t, pat)}"
            for d, ch, part, t in memcur.fetchall()]
    return {"mentions": n, "streams": streams, "first": first, "last": last, "channels": channels, "excerpts": rows}


JUNK_NAME = re.compile(r"transcript|identified|excerpt|labell?ed|mentions|referenced|\bwait\b|[\"“”:;!?]|\.\.\.|—", re.I)


def plausible_name(n):
    """A guest name the extractor may add: up to four words, no sentence fragments ("None identified in this excerpt.")."""
    return 1 < len(n) <= 40 and len(n.split()) <= 4 and not JUNK_NAME.search(n)


def extract_names(blob, channel):
    """LLM: who speaks/appears in this stream (host + guests), by name. They address
    each other by name and have signature catchphrases, so the cast is recoverable."""
    system = ("You extract participant names from a watch-community livestream transcript + chat. "
              "Output ONLY a comma-separated list of the distinct PEOPLE who speak or are addressed "
              "by name (the host AND guests/callers). Use the names they're called on the show. "
              "No titles, no usernames, no commentary.")
    user = f"Channel: {channel}\n\nExcerpt:\n{blob}\n\nComma-separated people who speak/appear:"
    raw = nj.call_openrouter(system, user, max_tokens=120, temperature=0.1)
    if not raw:
        return []
    return [n.strip() for n in re.split(r"[,\n]", raw) if plausible_name(n.strip())][:15]


def discover_guests(memcur, opscur):
    """Scan recent fishbowl stream transcripts, extract who's speaking (host + guests),
    and add new names to the roster — this is how we 'catch the guests'."""
    memcur.execute("SELECT DISTINCT metadata->>'video_id', metadata->>'channel' FROM memories "
                   "WHERE source='fishbowl' AND metadata->>'type'='fishbowl_stream' "
                   "AND metadata->>'video_id' IS NOT NULL ORDER BY 1 DESC LIMIT 40")
    cast = {p["name"].lower() for p in PEOPLE}
    added = 0
    for vid, channel in memcur.fetchall():
        opscur.execute("SELECT 1 FROM fishbowl_scanned WHERE video_id=%s", (vid,))
        if opscur.fetchone():
            continue
        memcur.execute("SELECT text FROM memories WHERE source='fishbowl' "
                       "AND metadata->>'video_id'=%s AND metadata->>'part'='transcript' "
                       "ORDER BY created_at LIMIT 10", (vid,))
        blob = "\n".join(r[0] for r in memcur.fetchall())
        if len(blob) >= 200:
            for nm in extract_names(blob[:9000], channel or ""):
                if nm.lower() in cast:
                    continue
                opscur.execute("INSERT INTO fishbowl_people (name,aliases,channels,kind) "
                               "VALUES (%s,%s,'guest appearances','guest') ON CONFLICT (name) DO NOTHING",
                               (nm, nm))
                added += 1
        opscur.execute("INSERT INTO fishbowl_scanned (video_id) VALUES (%s) ON CONFLICT DO NOTHING", (vid,))
    if added:
        log(f"discover_guests: +{added} new guest names")


def remember_dossier(name, summary):
    import json, urllib.request
    payload = json.dumps({"text": f"[Fishbowl dossier — {name}]\n{summary}", "source": "fishbowl",
                          "tier": "long_term", "metadata": {"type": "person_summary", "person": name,
                                                            "author": "nova", "privacy": "private"}}).encode()
    try:
        req = urllib.request.Request("http://memory-server.digitalnoise.net:18790/remember?async=1", data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=20)
    except Exception as e:
        log(f"remember dossier {name}: {e}")


def summarize(name, channels, ev, signature=None, roster=(), cast=False):
    """Ask for a ruling on the name and, if it is one person, a dossier built on all the evidence."""
    home = ", ".join(f"{c} ({k})" for c, k in ev["channels"])
    ctx = ("You are writing a DOSSIER on one name from the online watch-community 'fishbowl' drama scene, drawn from "
           "Nova's own records of its live streams (speech transcripts and live chat). The excerpts below were sampled "
           "from EVERY stream on file that mentions the name, newest first and then spread back to the oldest, each "
           "tagged [date · channel · transcript|chat]. Transcripts are machine-made: no speaker labels, misheard words.\n\n"
           "FIRST LINE of your reply, exactly one of:\n"
           "PERSON\n"
           "NOT_A_PERSON: <short reason>   (a brand, a model, a word, a celebrity or public figure who is only talked "
           "about, or a first name the excerpts clearly use for several different people)\n"
           "ALIAS_OF: <name copied exactly from the ROSTER>   (only when the excerpts show this is another spelling, "
           "handle or nickname of that roster entry; if unsure, answer PERSON)\n\n"
           "A channel's host seldom says their own name: when chat on one channel keeps greeting, thanking or "
           "addressing the name, that person is probably hosting, and the unlabeled first-person speech in that "
           "channel's transcripts is probably theirs.\n\n"
           "After PERSON, go straight into the dossier (do not restate the ruling or address the reader about it), "
           "220-340 words, plain paragraphs, covering: who they are and their role "
           "(host, panelist, caller, chat regular) and which channels they live on; allies and beefs with other scene "
           "people; how their story has moved over the months, with dates for the turning points; the most recent "
           "drama; and their speaking patterns or catchphrases (how to tell them apart without voice ID). "
           "Every claim must rest on the excerpts or the stats. Attribute accusations to whoever made them ('chat "
           "claims', 'X said on air') and never state them as fact. Do not repeat slurs, sexual insults, health or "
           "family details. Say plainly what the record does not show. This community is toxic: report it as "
           "data, do not endorse or sanitize.")
    if cast:                                         # the cast list is curated: a channel or crew gets a dossier too
        ctx += ("\n\nThis name is on the curated cast list. It may be a person, a channel or a crew. Answer PERSON and "
                "write the dossier about whoever or whatever it is: for a channel, say who runs it and who appears on it.")
    system = nova_voice.system_prompt(ctx + "\n\n" + KNOWN_FACTS)
    sigline = f"\nKnown speech signature: {signature}" if signature else ""
    stats = (f"STATS: {ev['mentions']} mentions in {ev['streams']} streams, first {ev['first']:%Y-%m-%d}, "
             f"last {ev['last']:%Y-%m-%d}. Streams by channel: {home}.")
    user = (f"NAME: {name}\nListed channels: {', '.join(channels)}{sigline}\n{stats}\n\n"
            f"ROSTER (other names on file): {', '.join(r for r in roster if r != name)}\n\n"
            f"--- EXCERPTS ---\n" + "\n\n".join(ev["excerpts"]) + f"\n\nRule on the name {name}, then write.")
    return nj.call_openrouter(system, user, max_tokens=900, temperature=0.3)


def parse_ruling(raw, roster=()):
    """('person', None, dossier) | ('ignored', reason, '') | ('alias', roster_name, ''). An ALIAS_OF that names
    nobody on the roster is not trusted: the reply is kept as a person's dossier if it has one."""
    text = (raw or "").strip()
    first, _, rest = text.partition("\n")
    m = re.match(r"\s*\**(PERSON|NOT_A_PERSON|ALIAS_OF)\**\s*:?\s*(.*)", first)
    if not m:
        return "person", None, text
    verdict, arg, rest = m.group(1), m.group(2).strip(" .*"), rest.strip()
    if verdict == "NOT_A_PERSON":
        return "ignored", arg or "not one person", ""
    if verdict == "ALIAS_OF":
        target = next((r for r in roster if r.lower() == arg.lower()), None)
        if target:
            return "alias", target, ""
    return "person", None, rest


ALIAS_ARROW = "→ "   # an alias row's channels column: "→ <the person it belongs to>"


def build_roster(opscur):
    """The cast (PEOPLE) plus every guest row, each with its own aliases and the alias tombstones that point at it.
    Rows ruled 'ignored' or 'alias' are not on the roster."""
    opscur.execute("SELECT name, channels FROM fishbowl_people WHERE kind='alias'")
    points = {a: (t or "").removeprefix(ALIAS_ARROW) for a, t in opscur.fetchall()}
    lower = {a.lower(): a for a in points}
    extra = {}
    for alias, target in points.items():
        for _ in range(5):                                   # "Dubs → T-Dubs → Dubsy": follow the chain to the person
            if target.lower() not in lower:
                break
            target = points[lower[target.lower()]]
        extra.setdefault(target.lower(), []).append(alias)
    roster = {}
    for p in PEOPLE:                                         # "TP Gentleman" is listed twice: merge the entries
        r = roster.setdefault(p["name"].lower(), {"name": p["name"], "aliases": [], "channels": [], "kind": "cast"})
        r["aliases"] += p["aliases"]; r["channels"] += p["channels"]
    opscur.execute("SELECT name FROM fishbowl_people WHERE kind='guest'")
    for (g,) in opscur.fetchall():
        roster.setdefault(g.lower(), {"name": g, "aliases": [g], "channels": ["guest appearances"], "kind": "guest"})
    for key, r in roster.items():
        r["aliases"] = list(dict.fromkeys(r["aliases"] + [r["name"]] + extra.get(key, [])))
    return list(roster.values())


def _connect(dsn, attempts=3):
    """psycopg2.connect with retry (PG failover blips): 5 s / 10 s backoff, re-raise on the last try."""
    import time
    for attempt in range(attempts):
        try:
            return psycopg2.connect(dsn, connect_timeout=10)
        except psycopg2.OperationalError as e:
            if attempt == attempts - 1:
                raise
            log(f"PG connect failed ({e}); retry {attempt + 1}")
            time.sleep(5 * 2 ** attempt)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Refresh the Fishbowl dossiers in nova_ops.fishbowl_people.")
    ap.add_argument("--all", action="store_true", help="rewrite every dossier, not only those with new streams")
    ap.add_argument("--only", action="append", default=[], help="a roster name to refresh (repeatable)")
    ap.add_argument("--workers", type=int, default=3, help="LLM calls in flight")
    ap.add_argument("--no-discover", action="store_true", help="skip scanning new streams for guest names")
    a = ap.parse_args([] if argv is None else argv)
    memc = _connect(MEM_DSN); memc.autocommit = True; memcur = memc.cursor()
    opsc = _connect(OPS_DSN); opsc.autocommit = True; opscur = opsc.cursor()
    ensure_people(opscur)
    if not a.no_discover:
        discover_guests(memcur, opscur)          # catch guests from who's speaking
    roster = build_roster(opscur)
    names = [p["name"] for p in roster]
    only = {n.lower() for n in a.only}
    todo, seen = [], 0
    for p in roster:
        if only and p["name"].lower() not in only:
            continue
        ev = evidence(memcur, p["aliases"])
        if not ev:
            continue
        seen += 1
        opscur.execute("SELECT signature, updated_at, summary FROM fishbowl_people WHERE name=%s", (p["name"],))
        sig, updated, old = opscur.fetchone() or (None, None, None)
        if ev["mentions"] < MIN_MENTIONS or ev["streams"] < MIN_STREAMS:
            if old:                                  # a dossier written from a handful of lines is not kept
                opscur.execute("UPDATE fishbowl_people SET summary=NULL, n_mem=%s WHERE name=%s",
                               (ev["mentions"], p["name"]))
            log(f"{p['name']}: {ev['mentions']} mentions in {ev['streams']} streams, too few for a dossier")
            continue
        if old and updated and ev["last"] <= updated and not (a.all or only):
            continue                                 # nothing new has been said since the dossier was written
        todo.append((p, ev, sig))
    done = 0
    with ThreadPoolExecutor(max(1, a.workers)) as pool:      # the LLM calls run side by side; PG stays on this thread
        replies = pool.map(lambda t: summarize(t[0]["name"], t[0]["channels"], t[1], t[2], names,
                                               cast=t[0]["kind"] == "cast"), todo)
        merged, targets = set(), set()               # names made an alias, and names pointed at, in this run
        for (p, ev, _sig), raw in zip(todo, replies):
            if not raw or not raw.strip():
                log(f"{p['name']}: LLM produced nothing"); continue
            ruling, arg, summary = parse_ruling(raw, [n for n in names if n != p["name"]])
            if ruling == "person" and not summary:
                log(f"{p['name']}: LLM produced nothing"); continue
            if ruling != "person" and p["kind"] == "cast":   # the cast list is Jordan's: a ruling cannot remove it
                log(f"{p['name']}: ruling {ruling} ({arg}) ignored for a cast member"); continue
            if ruling == "ignored":
                opscur.execute("UPDATE fishbowl_people SET kind='ignored', summary=%s, n_mem=%s, updated_at=now() "
                               "WHERE name=%s", (arg, ev["mentions"], p["name"]))
                log(f"{p['name']}: not a person ({arg})"); continue
            if ruling == "alias" and (arg in merged or p["name"] in targets):
                # every ruling was made from the same roster, so "A is B" and "B is A" can both come back:
                # the first one stands and the other name stays a person until the next run looks again
                log(f"{p['name']}: alias of {arg} not applied (would point two names at each other)"); continue
            if ruling == "alias":
                merged.add(p["name"]); targets.add(arg)
                opscur.execute("UPDATE fishbowl_people SET kind='alias', channels=%s, summary=NULL, n_mem=%s, "
                               "updated_at=now() WHERE name=%s", (ALIAS_ARROW + arg, ev["mentions"], p["name"]))
                log(f"{p['name']}: alias of {arg}"); continue
            channels = p["channels"] if p["kind"] == "cast" else [c for c, _ in ev["channels"][:3]]
            opscur.execute(
                "INSERT INTO fishbowl_people (name,aliases,channels,summary,n_mem,kind,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,now()) ON CONFLICT (name) DO UPDATE SET "
                "summary=EXCLUDED.summary, n_mem=EXCLUDED.n_mem, channels=EXCLUDED.channels, "
                "aliases=EXCLUDED.aliases, kind=EXCLUDED.kind, updated_at=now()",
                (p["name"], ", ".join(p["aliases"]), ", ".join(channels), summary, ev["mentions"], p["kind"]))
            # Dossiers are WORKING DATA ONLY (fishbowl_people table), consumed by the single
            # living opinions article (nova_fishbowl_daily). Per Jordan 2026-08-11: stop spamming
            # each dossier into vector memory (poisoned the corpus + flooded the hourly scanner) and
            # stop posting each one to Slack. One evergreen article, updated as the cast changes —
            # not N individual dossiers. (remember_dossier + per-person slack removed here.)
            log(f"{p['name']}: dossier refreshed in fishbowl_people ({ev['mentions']} mentions, {ev['streams']} streams)")
            done += 1
    if seen == 0:
        slack(":hourglass: *Fishbowl dossiers* — no per-person memories yet; "
              "crawls are still filling. Will refresh as content lands.")
    log(f"done: {done} dossiers written, {len(todo) - done} other rulings or failures, {len(roster)} on the roster")
    memc.close(); opsc.close()


if __name__ == "__main__":
    main(sys.argv[1:])
