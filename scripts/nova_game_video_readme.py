#!/usr/bin/env python3
"""nova_game_video_readme.py — put a "Watch it play itself" section near the top of a repo README, with linked
YouTube thumbnails for the AI vs AI videos in nova_ops.game_marketing_videos (nova_game_video.py).

  nova_game_video_readme.py --readme /path/README.md --after-line-regex '^\\| .*At a glance' --slugs gtnwchess
  GTNW Games: --slugs gtnwgames-intro gtnwchess gtnwgames-checkers gtnwgames-poker ...  (intro, chess pair, then a
  grid of the board/card game highlight cuts)
Idempotent: the section sits between <!-- watch-it-play:start --> and <!-- watch-it-play:end --> markers and is
replaced on re-runs. Default position: after the first blank line that follows the title/badge block.
Written by Jordan Koch (via Claude).
"""
import argparse, re, sys
from pathlib import Path
import psycopg2

START, END = "<!-- watch-it-play:start -->", "<!-- watch-it-play:end -->"


GAME_NAMES = {"checkers": "Checkers", "reversi": "Reversi", "connectFour": "Connect Four",
              "chineseCheckers": "Chinese Checkers", "gomoku": "Gomoku", "hex": "Hex", "dotsAndBoxes": "Dots & Boxes",
              "nineMensMorris": "Nine Men's Morris", "mancala": "Mancala", "backgammon": "Backgammon", "go": "Go",
              "battleship": "Battleship", "conquest": "Global Conquest", "ticTacToe": "Tic-Tac-Toe",
              "blackjack": "Blackjack", "poker": "Poker", "hearts": "Hearts", "ginRummy": "Gin Rummy", "bridge": "Bridge"}
COLS = 3


def _thumb(vid, t, width=360):
    return (f'<a href="https://www.youtube.com/watch?v={vid}"><img src="https://img.youtube.com/vi/{vid}/hqdefault.jpg" '
            f'width="{width}" alt="{t.replace(chr(34), "")}"></a>')


def section(slugs, intro_text=None, heading="Watch it play itself"):
    """Per slug: an `intro` video -> one big thumbnail; highlights/full pairs (the LLM games) -> a two-column row as
    before; `gtnwgames-<game>` highlight cuts (GTNW Games board/card games) -> one grid, COLS per row, game name first."""
    c = psycopg2.connect("host=localhost dbname=nova_ops user=kochj"); cur = c.cursor()
    lines = [START, f"## {heading}", "",
             intro_text or "AI versus AI, narrated by Nova (an AI voice). Two local models play each other; the narration "
             "is written from the game's own record of what happened.", ""]
    grid = []
    for slug in slugs:
        cur.execute("SELECT kind, title, youtube_id FROM game_marketing_videos WHERE slug=%s AND youtube_id IS NOT NULL "
                    "ORDER BY kind DESC", (slug,))       # highlights, then full
        rows = cur.fetchall()
        if not rows:
            sys.exit(f"no uploaded videos for {slug}")
        if rows[0][0] in ("intro", "app-demo"):   # one big thumbnail (nova_app_demo.py: "See it in action")
            _, t, vid = rows[0]
            lines += [f"**[{t}](https://www.youtube.com/watch?v={vid})**", "", _thumb(vid, t, 640), ""]
            continue
        if slug.startswith("gtnwgames-"):
            k = slug.split("-", 1)[1]
            grid += [(GAME_NAMES.get(k, k), t, vid) for kind, t, vid in rows if kind == "highlights"]
            continue
        cells = [_thumb(vid, t) for _, t, vid in rows]
        kn = {"highlights": "Highlights", "full": "Full game"}
        caps = [f"**{kn.get(k, k)}:** [{t}](https://www.youtube.com/watch?v={vid})" for k, t, vid in rows]
        lines += ["| " + " | ".join(caps) + " |", "|" + "---|" * len(rows), "| " + " | ".join(cells) + " |", ""]
    if grid:
        lines += ["### Board and card games (highlights)", "",
                  "Every seat is the game's own engine (the WOPR, Medium); Nova narrates what happened.", ""]
        for i in range(0, len(grid), COLS):
            row = grid[i:i + COLS]
            cap = [f"**{g}:** [{t.removeprefix(g + ': ')}](https://www.youtube.com/watch?v={vid})" for g, t, vid in row]   # no "Gin Rummy: Gin Rummy:"
            if i == 0:
                lines += ["| " + " | ".join(cap) + " |", "|" + "---|" * len(row)]
            else:
                lines += ["| " + " | ".join(cap) + " |"]
            lines += ["| " + " | ".join(_thumb(vid, t, 260) for _, t, vid in row) + " |"]
        lines += [""]
    return "\n".join(lines + [END, ""])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--readme", required=True); ap.add_argument("--slugs", nargs="+", required=True)
    ap.add_argument("--intro-text", help="the paragraph under the heading")
    ap.add_argument("--heading", default="Watch it play itself")
    ap.add_argument("--before-regex", help="insert before the first line matching this (e.g. '^## ')")
    a = ap.parse_args()
    p = Path(a.readme); txt = p.read_text()
    sec = section(a.slugs, a.intro_text, a.heading)
    if START in txt:
        txt = re.sub(re.escape(START) + r".*?" + re.escape(END) + r"\n?", sec, txt, flags=re.S)
    else:
        lines = txt.splitlines(keepends=True)
        idx = None
        if a.before_regex:
            idx = next((i for i, l in enumerate(lines) if i > 0 and re.search(a.before_regex, l)), None)
        if idx is None:   # first '## ' heading
            idx = next((i for i, l in enumerate(lines) if l.startswith("## ")), len(lines))
        lines.insert(idx, sec + "\n")
        txt = "".join(lines)
    p.write_text(txt)
    print(f"updated {p}")


if __name__ == "__main__":
    main()
