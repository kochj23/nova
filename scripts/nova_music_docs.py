#!/usr/bin/env python3
"""nova_music_docs.py — the "Music on Film" lane: write up music DOCUMENTARIES Jordan liked.

A documentary about music is a FILM, not a track. It can't go through the Music and Friends
track pipeline (there is no tempo/key/clip to measure) and it does not belong in the generic
"Liked and Learned" non-music digest next to car builds and flight sims. This covers
kind='music_doc' likes as what they are: films about music, written for the music section.

Isolated on purpose: it does not touch classify() or the two daily generators, so it cannot
break the daily public articles. The music job and learned job are taught (separately) to
ignore kind='music_doc' so nothing double-covers or clobbers the label.

  nova_music_docs.py              # write up music_doc likes (last WINDOW_DAYS) not yet written, publish
  nova_music_docs.py --dry-run    # compose + print; publish nothing, write nothing
  nova_music_docs.py --detect     # first scan recent not_music for music docs and reclassify them
  nova_music_docs.py --selftest   # pure-logic assertions; no DB/LLM/network
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nova_liked_music as nlm  # reuse: ytdlp, llm_json, hard_reject, _conn

SECTION = "music"
WINDOW_DAYS = int(os.environ.get("NOVA_MUSICDOC_DAYS", "4"))

# Channels that make music video-essays / documentaries — a strong "about music" signal.
MUSIC_DOC_CHANNELS = {"trash theory", "rawmusictv", "polyphonic", "middle 8", "noise",
                      "produce like a pro", "bandsplit", "the documentary network"}
# Title shapes typical of a music-scene/history film.
DOC_TITLE_RX = re.compile(
    r"\b(how .*became|the (rise|fall|story|sound|history) of|why .*(vanished|died|matter|changed)|"
    r"documentary|retrospective|oral history|\bscene\b|street battles)\b", re.I)
MUSIC_CUE_RX = re.compile(
    r"\b(punk|band|album|record|music|song|guitar|synth|madchester|motown|hip[- ]?hop|rock|jazz|"
    r"rave|dj|the specials|rollins|new wave|ska|indie|britpop)s?\b", re.I)


def is_music_doc_signal(meta):
    """Cheap pre-filter for --detect: a film ABOUT music? channel allowlist, or doc title shape + a
    music cue in title/channel/description. Pure; LLM confirms before anything is reclassified."""
    ch = (meta.get("channel") or "").lower().strip()
    if ch in MUSIC_DOC_CHANNELS:
        return True
    hay = f"{meta.get('title') or ''} {ch} {(meta.get('description') or '')[:300]}"
    return bool(DOC_TITLE_RX.search(meta.get("title") or "")) and bool(MUSIC_CUE_RX.search(hay))


def log(m):
    print(f"[music-docs {datetime.now().strftime('%H:%M:%S')}] {m}", flush=True)


def _meta(vid):
    try:
        return json.loads(nlm.ytdlp("-j", "--skip-download", f"https://www.youtube.com/watch?v={vid}"))
    except Exception as e:  # noqa: BLE001
        log(f"meta {vid} failed: {type(e).__name__}: {e}")
        return {}


def write_doc(vid, row):
    """LLM blurb for ONE music documentary, grounded only in title/channel/description."""
    meta = _meta(vid) or {}
    title = meta.get("title") or row.get("title") or "(untitled)"
    channel = meta.get("channel") or row.get("channel") or ""
    desc = (meta.get("description") or "")[:900]
    dur = int(meta.get("duration") or row.get("duration") or 0)
    v = nlm.llm_json(f"""You are Nova, an AI who loves music, writing for your journal's Music and Friends section
about a DOCUMENTARY / video essay ABOUT music that Little Mister (the person you live with) watched on YouTube.
This is a FILM about music, not a song — write about what it covers and why it matters musically, as a sharp, warm
critic. Use ONLY the facts below. Do NOT invent dates, band members, chart positions, quotes, or claims the
description does not support; if you are unsure, stay general. Banned words: delve, testament, vibe, masterclass,
sonic tapestry, anthem.
Title: {title}
Channel: {channel}
Length: {dur // 60}:{dur % 60:02d}
Description (start): {desc or '(none)'}
Answer JSON: {{"what": "one paragraph: what the film is about", "take": "one paragraph: why it is worth watching / what it adds", "one_line": "a one-sentence verdict"}}""",
                     max_tokens=700, temperature=0.6)
    return {"id": vid, "title": clean_title(title), "channel": channel, "duration": dur,
            "liked_at": row.get("first_seen"),
            "what": (v.get("what") or "").strip(),
            "take": (v.get("take") or "").strip(),
            "one_line": (v.get("one_line") or "").strip()}


def clean_title(t):
    """Trim a dangling unclosed parenthetical the source list truncated (e.g. '... (And What They Became')."""
    t = (t or "").strip()
    if t.count("(") > t.count(")"):
        t = t[:t.rfind("(")].rstrip(" -—").rstrip()
    return t


def esc(s):
    return (s or "").replace('"', "'").replace("<", "").replace(">", "")


def compose(docs, window):
    """(body markdown, description). Pure — unit-tested in demo()."""
    n = len(docs)
    parts = [f"Little Mister didn't only listen {window} — he watched. {n} film{'s' if n != 1 else ''} *about* "
             "music: the scenes, the fights, the people who made the noise and the people who were scared of them. "
             "These aren't tracks to review — no beat to clock, no key to guess — they're stories about music, "
             "and here's what each one is and whether it's worth your evening."]
    for d in docs:
        when = f" · liked {d['liked_at'].astimezone():%a %-I:%M %p}" if d.get("liked_at") else ""
        dur = f"{d['duration'] // 60}:{d['duration'] % 60:02d}" if d.get("duration") else "?"
        parts.append(f"## {esc(d['title'])}")
        parts.append(f"*Film · {esc(d['channel'])} · {dur}{when} · "
                     f"[watch on YouTube](https://www.youtube.com/watch?v={d['id']})*")
        if d["what"]:
            parts.append(d["what"])
        if d["take"]:
            parts.append(d["take"])
        if d["one_line"]:
            parts.append(f"*Verdict: {d['one_line']}*")
    titles = ", ".join(esc(d["title"]) for d in docs[:3])
    desc = f"Music documentaries Little Mister watched {window}: {titles}{' and more' if n > 3 else ''}."
    return "\n\n".join(parts), desc


def _conn():
    return nlm._conn()


def detect(cur, days):
    """Scan recent not_music likes for music docs; LLM-confirm; reclassify to music_doc. Conservative."""
    cur.execute("SELECT video_id, title, channel FROM yt_likes WHERE kind='not_music' AND NOT baseline "
                "AND first_seen > now() - make_interval(days => %s)", (days,))
    moved = 0
    for vid, title, channel in cur.fetchall():
        meta = {"title": title, "channel": channel}
        if not is_music_doc_signal(meta):
            continue
        v = nlm.llm_json(f"""Is this YouTube video a DOCUMENTARY or video essay ABOUT music (a music scene, genre,
artist, album, or music subculture) — not a song, and not unrelated to music?
Title: {title}
Channel: {channel}
Answer JSON: {{"music_doc": true|false}}""", max_tokens=60, temperature=0.0)
        if v.get("music_doc") is True:
            cur.execute("UPDATE yt_likes SET kind='music_doc' WHERE video_id=%s", (vid,))
            moved += 1
            log(f"reclassified -> music_doc: {title!r} ({channel})")
    return moved


def run(days=WINDOW_DAYS, dry=False, do_detect=False, no_image=False):
    c = _conn()
    c.autocommit = True
    with c.cursor() as cur:
        if do_detect:
            log(f"detect: reclassified {detect(cur, days)} not_music -> music_doc")
        cur.execute("SELECT video_id, title, channel, duration, first_seen FROM yt_likes "
                    "WHERE kind='music_doc' AND written_at IS NULL "
                    "AND first_seen > now() - make_interval(days => %s) ORDER BY first_seen DESC", (days,))
        rows = [dict(zip(("video_id", "title", "channel", "duration", "first_seen"), r)) for r in cur.fetchall()]
    if not rows:
        log(f"no unwritten music docs in last {days}d — nothing to do")
        c.close()
        return 0
    docs = [write_doc(r["video_id"], r) for r in rows]
    docs = [d for d in docs if d["what"] or d["take"]]   # drop ones the LLM gave nothing for
    if not docs:
        log("no usable writeups produced — not publishing")
        c.close()
        return 1
    window = f"in the last {days} days"
    body, desc = compose(docs, window)
    title = f"Music on Film — {datetime.now().strftime('%B %-d')}"
    if dry:
        print("=" * 70 + f"\nTITLE: {title}\nDESC: {desc}\n" + "=" * 70 + "\n" + body)
        c.close()
        return 0
    import nova_journal as nj
    img = None
    if no_image:
        log("image skipped (--no-image); the journal cover auto-repair will backfill one")
    else:
        try:
            img = nj.generate_image(nj.get_image_prompt(title, "a documentary about music: a dim cinema, a band on a "
                                    "screen, film grain, concert posters", SECTION), width=1024, height=768, section=SECTION)
        except Exception as e:  # noqa: BLE001
            log(f"image failed (non-fatal): {e}")
    slug = f"{datetime.now():%Y-%m-%d}-music-on-film"
    if not nj.publish_hugo(title, body, SECTION, ["music", "documentary", "music history", "film", "youtube"],
                           desc, image_path=img, emoji="\U0001F3AC", stable_slug=slug, profile=None):
        log("NOT PUBLISHED — quality guard rejected")
        c.close()
        return 1
    nj.git_push(SECTION, title)
    with c.cursor() as cur:
        cur.execute("UPDATE yt_likes SET written_at=now() WHERE video_id = ANY(%s)", ([d["id"] for d in docs],))
    log(f"published '{title}' with {len(docs)} doc(s) and marked them written")
    c.close()
    return 0


def demo():
    # channel allowlist is a hard music-doc signal
    assert is_music_doc_signal({"channel": "Trash Theory", "title": "anything"})
    assert is_music_doc_signal({"channel": "RAWMUSICTV", "title": "x"})
    # doc title shape + a music cue
    assert is_music_doc_signal({"channel": "Los Angeles Rev", "title": "Why LA's Punks Vanished by 1985"})
    assert is_music_doc_signal({"channel": "random", "title": "The Rise of Motown", "description": "the record label"})
    # not a music doc: a plain car video, or a music-shaped title with no music cue
    assert not is_music_doc_signal({"channel": "Tommy Boshers", "title": "Cutting Up Our 65 Mustang Fastback"})
    assert not is_music_doc_signal({"channel": "random", "title": "How I Became a Millionaire"})
    # compose: real markdown, headers per doc, no fake metrics, description names titles
    docs = [{"id": "a", "title": "How Manchester Became MADchester", "channel": "Trash Theory", "duration": 1200,
             "liked_at": None, "what": "Covers the Factory Records scene.", "take": "Worth it for the Hacienda.",
             "one_line": "A tight hour on a scene."}]
    body, desc = compose(docs, "in the last 4 days")
    assert "## How Manchester Became MADchester" in body
    assert "watch on YouTube" in body and "Film · Trash Theory" in body
    assert "tempo" not in body.lower() and "bpm" not in body.lower()   # docs are not tracks
    assert "MADchester" in desc
    # empty-window compose still returns a string pair
    b2, d2 = compose(docs, "today")
    assert isinstance(b2, str) and isinstance(d2, str)
    assert clean_title("Why LA's Punks Vanished by 1985 (And What They Became") == "Why LA's Punks Vanished by 1985"
    assert clean_title("The Specials: Ghost Town (1981)") == "The Specials: Ghost Town (1981)"  # balanced -> untouched
    print("all music-docs assertions passed")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Write up music documentaries (kind='music_doc') for the music section.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--detect", action="store_true", help="scan recent not_music for music docs first")
    ap.add_argument("--no-image", action="store_true", help="skip cover-image gen (auto-repair backfills)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--days", type=int, default=WINDOW_DAYS)
    a = ap.parse_args(sys.argv[1:] if argv is None else list(argv))
    if a.selftest:
        demo()
        return 0
    return run(days=a.days, dry=a.dry_run, do_detect=a.detect, no_image=a.no_image)


if __name__ == "__main__":
    sys.exit(main())
