#!/usr/bin/env python3
"""nova_wopr_ratings.py — the family leaderboard: Elo ratings per player per game for GTNW Chess and its board games.

Sources (every finished, human-played game, oldest first):
  - Games DB play.sessions, game 'gtnwchess' (the Mac app; read-only play_reader, as nova_game_report.py):
      chess   -> the human side(s) from summary.players; the opponent is Nova at level 1-8, or the other human
      board   -> summary.variant set; the session's player owns the Human seat(s); the opponent is the strongest AI
                 seat (multi-player games: winning = beating all of them). Hot-seat and LAN board games are skipped
                 (one Mac can't say who sat where; both Macs record a LAN game).
  - nova_ops.wopr_games (Slack/Signal "wopr" games against Nova), result win/loss/draw/resigned.
  AI vs AI / spectator sessions never count.

Elo: everyone starts at 1000, K = 32; AI opponents are fixed anchors (they are calibrated, not rated): board-game AI
Easy 800 / Medium 1100 / Hard 1400 / Nova 1700; chess engine levels 1-8 = 600…2300. Human-vs-human chess (Amy) is
deduplicated by the game's seed, so a LAN game recorded on both Macs counts once.

Output: nova_ops.wopr_ratings (rebuilt each run; Grafana reads it); the GTNW link, Games DB play.wopr_link row for
player 'default' (role gtnw, Keychain nova-games-pg/gtnw, like nova_gtnw_world_brief.py): Little Mister's results of
the last 30 days, which a GTNW campaign turns into DEFCON relief (wins) and press jabs (losses); and, once per ISO week (Pacific, from Monday 9 AM),
a "WOPR STANDINGS" post to #nova-chat and the family Discord (service_config nova_wopr_ratings/standings_posted).

Run:  nova_wopr_ratings.py              (scheduler, every 30m)
      nova_wopr_ratings.py --dry-run    compute + print, no writes, no post
      nova_wopr_ratings.py --post       post this week's standings now (still once per week unless --force)
      nova_wopr_ratings.py --selftest   offline checks of the pure Elo/attribution helpers
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

K = 32
START = 1000.0
BOARD_AI = {"Easy": 800, "Medium": 1100, "Hard": 1400, "Nova": 1700}
CHESS_AI = {lvl: 600 + (lvl - 1) * 243 for lvl in range(1, 9)}   # Cadet 600 … Supernova ~2300
PLAYERS = {"default": "Little Mister", "jordan": "Little Mister", "amy": "Amy"}
TITLES = {"chess": "Chess", "checkers": "Checkers", "reversi": "Reversi", "connectFour": "Connect Four",
          "chineseCheckers": "Chinese Checkers", "gomoku": "Gomoku", "hex": "Hex", "dotsAndBoxes": "Dots & Boxes",
          "nineMensMorris": "Nine Men's Morris", "mancala": "Mancala", "battleship": "Battleship",
          "backgammon": "Backgammon", "go": "Go", "conquest": "Global Conquest"}
SERVICE = "nova_wopr_ratings"
PT = ZoneInfo("America/Los_Angeles")

SCHEMA = """
CREATE TABLE IF NOT EXISTS wopr_ratings (
  player text NOT NULL, game text NOT NULL, rating double precision NOT NULL,
  games int NOT NULL, wins int NOT NULL, losses int NOT NULL, draws int NOT NULL,
  best_win text, last_played timestamptz, updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (player, game)
);
"""


# ---------------------------------------------------------------- pure helpers

def expected(a: float, b: float) -> float:
    return 1.0 / (1.0 + 10 ** ((b - a) / 400.0))


def player_name(p: str | None) -> str | None:
    if not p or p == "AI vs AI":
        return None
    return PLAYERS.get(p, p.title())


def board_result(row: dict) -> list[tuple]:
    """(player, game, opponent, score, opp_is_ai, ai_rating) from one board-game session, or [] if not rateable."""
    s = row["summary"]
    seats = s.get("seats") or []
    controls = [str(x.get("control", "")) for x in seats]
    humans = [i for i, c in enumerate(controls) if c == "Human"]
    ais = [c.split("·")[-1].strip() for c in controls if c.startswith("AI")]
    who = player_name(row.get("player"))
    if who is None or len(humans) != 1 or not ais or any(c.startswith("LAN") for c in controls):
        return []
    strongest = max(ais, key=lambda n: BOARD_AI.get(n, 1100))
    winner = s.get("winner")
    me = seats[humans[0]].get("name")
    score = 0.5 if winner is None else (1.0 if winner == me else 0.0)
    return [(who, s["variant"], f"AI {strongest}", score, True, BOARD_AI.get(strongest, 1100))]


def chess_result(row: dict) -> list[tuple]:
    s = row["summary"]
    pl = s.get("players") or {}
    w, b = pl.get("white") or {}, pl.get("black") or {}
    res = s.get("winner")        # "white" / "black" / None
    out = []
    for side, me, opp in (("white", w, b), ("black", b, w)):
        if me.get("kind", "human") != "human":
            continue
        name = player_name(me.get("account") or (row.get("player") if me.get("local") else None))
        if name is None:
            continue
        score = 0.5 if res not in ("white", "black") else (1.0 if res == side else 0.0)
        if opp.get("kind") == "nova":
            lvl = int(opp.get("level") or 3)
            out.append((name, "chess", f"Nova L{lvl}", score, True, CHESS_AI.get(lvl, 1100)))
        else:
            oname = player_name(opp.get("account")) or "a guest"
            out.append((name, "chess", oname, score, False, None))
    return out


def rate(games: list[tuple]) -> dict:
    """games: (when, player, game, opponent, score, opp_is_ai, ai_rating) oldest first -> {(player, game): stats}."""
    table: dict = {}

    def st(p, g):
        return table.setdefault((p, g), {"rating": START, "games": 0, "wins": 0, "losses": 0, "draws": 0,
                                         "best_win": None, "best_win_rating": -1, "last_played": None})
    for when, p, g, opp, score, is_ai, ai_rating in games:
        me = st(p, g)
        if is_ai:
            o_rating = ai_rating
        else:
            o_rating = st(opp, g)["rating"]
        e = expected(me["rating"], o_rating)
        me["rating"] += K * (score - e)
        me["games"] += 1
        me["wins" if score == 1 else "losses" if score == 0 else "draws"] += 1
        me["last_played"] = when
        if score == 1 and o_rating > me["best_win_rating"]:
            me["best_win"], me["best_win_rating"] = opp, o_rating
    return table


# ---------------------------------------------------------------- IO

LINK_DAYS, LINK_MAX = 30, 50
GAMES_DSN = "host=192.168.1.5 port=5433 dbname=games user=gtnw sslmode=require connect_timeout=15"


def link_row(rid: str, game: str, score: float, opponent: str, when) -> dict:
    return {"id": rid, "game": game, "title": TITLES.get(game, game),
            "result": "win" if score == 1 else "loss" if score == 0 else "draw", "opponent": opponent[:60],
            "ended_at": when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def write_link(results: list[dict], table: dict) -> None:
    """Upsert play.wopr_link for GTNW (player 'default' = Little Mister in both games)."""
    import subprocess
    import psycopg2
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=LINK_DAYS)
    recent = sorted((r for r in results if dt.datetime.fromisoformat(r["ended_at"].replace("Z", "+00:00")) >= cutoff),
                    key=lambda r: r["ended_at"], reverse=True)[:LINK_MAX]
    link = {"generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "player": "default",
            "results": recent,
            "ratings": {g: round(v["rating"]) for (p, g), v in table.items() if p == "Little Mister"}}
    pw = subprocess.run(["security", "find-generic-password", "-s", "nova-games-pg", "-a", "gtnw", "-w"],
                        capture_output=True, text=True, check=True).stdout.strip()
    conn = psycopg2.connect(GAMES_DSN, password=pw)
    with conn, conn.cursor() as cur:
        cur.execute("INSERT INTO play.wopr_link (player, link, updated_at) VALUES ('default', %s::jsonb, now()) "
                    "ON CONFLICT (player) DO UPDATE SET link = EXCLUDED.link, updated_at = now()", (json.dumps(link),))
    conn.close()


def collect() -> tuple[list[tuple], list[dict]]:
    import nova_config
    import nova_game_report as rep
    games, link = [], []
    ops = nova_config.pg_connect("nova_ops")
    with ops, ops.cursor() as cur:
        cfg = rep.load_config(cur)
        cur.execute("SELECT person, game, result, finished_at, level, id FROM wopr_games WHERE finished_at IS NOT NULL "
                    "AND result IN ('win','loss','draw','resigned')")
        for person, game, result, when, level, gid in cur.fetchall():
            who = player_name(person)
            if not who:
                continue
            score = {"win": 1.0, "draw": 0.5}.get(result, 0.0)
            lvl = ["Easy", "Medium", "Hard", "Nova"][max(0, min(3, level))]
            if game == "chess":
                lv = [2, 4, 6, 7][max(0, min(3, level))]
                games.append((when, who, "chess", f"Nova L{lv} (Slack)", score, True, CHESS_AI[lv]))
            else:
                games.append((when, who, game, f"AI {lvl} (Slack)", score, True, BOARD_AI[lvl]))
            if who == "Little Mister":
                link.append(link_row(f"wopr-{gid}", game, score, games[-1][3], when))
    g = rep.games_connect(cfg)
    with g, g.cursor() as c:
        c.execute("SELECT player, coalesce(ended_at, last_seen_at), summary, id::text FROM play.sessions WHERE game='gtnwchess' "
                  "AND ended_at IS NOT NULL AND player <> 'AI vs AI' AND NOT coalesce((summary->>'spectator')::bool, false) "
                  "ORDER BY started_at")
        seen = set()
        for player, when, summ, sid in c.fetchall():
            row = {"player": player, "summary": summ or {}}
            if summ.get("variant"):
                for r in board_result(row):
                    games.append((when, *r))
                    if r[0] == "Little Mister":
                        link.append(link_row(sid, r[1], r[3], r[2], when))
            elif summ.get("players"):
                key = summ.get("seed")
                pl = summ["players"]
                h2h = all((pl.get(sd) or {}).get("kind", "human") == "human" for sd in ("white", "black"))
                if h2h and key:
                    if key in seen:
                        continue
                    seen.add(key)
                for r in chess_result(row):
                    games.append((when, *r))
                    if r[0] == "Little Mister":
                        link.append(link_row(sid, r[1], r[3], r[2], when))
    games.sort(key=lambda x: x[0])
    return games, link


def standings_text(table: dict) -> str:
    by_game: dict = {}
    for (p, g), v in table.items():
        by_game.setdefault(g, []).append((p, v))
    lines = ["*WOPR STANDINGS* (Elo; AI levels are fixed marks: Easy 800 · Medium 1100 · Hard 1400 · Nova 1700)"]
    for g in sorted(by_game, key=lambda g: -sum(v["games"] for _, v in by_game[g])):
        rows = sorted(by_game[g], key=lambda pv: -pv[1]["rating"])
        cells = [f"{p} *{round(v['rating'])}* ({v['wins']}-{v['losses']}-{v['draws']}"
                 + (f", best win: {v['best_win']}" if v["best_win"] else "") + ")" for p, v in rows]
        lines.append(f"• *{TITLES.get(g, g)}*: " + " · ".join(cells))
    if len(lines) == 1:
        lines.append("No rated games yet. `wopr play checkers` in Slack, or the Board Games window, to get on the board.")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        return selftest()
    games, link = collect()
    table = rate(games)
    text = standings_text(table)
    if "--dry-run" in argv:
        print(f"{len(games)} rated games, {len(link)} link results\n{text}")
        return 0
    try:
        write_link(link, table)
    except Exception as e:   # the leaderboard must not depend on the Games DB being up
        print(f"wopr link not written: {type(e).__name__}: {e}", file=sys.stderr)
    import nova_config
    ops = nova_config.pg_connect("nova_ops")
    with ops, ops.cursor() as cur:
        cur.execute(SCHEMA)
        cur.execute("DELETE FROM wopr_ratings")
        for (p, g), v in table.items():
            cur.execute("INSERT INTO wopr_ratings (player, game, rating, games, wins, losses, draws, best_win, last_played) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (p, g, round(v["rating"], 1), v["games"], v["wins"], v["losses"], v["draws"], v["best_win"], v["last_played"]))
        now = dt.datetime.now(PT)
        week = now.strftime("%G-W%V")
        due = (now.weekday() == 0 and now.hour >= 9) or "--post" in argv
        cur.execute("SELECT value FROM service_config WHERE service=%s AND key='standings_posted'", (SERVICE,))
        r = cur.fetchone()
        posted = (r[0] or {}).get("week") if r else None
        if due and table and (posted != week or "--force" in argv):
            ok = nova_config.post_both(text)    # #nova-chat + the family Discord
            if ok:
                cur.execute("INSERT INTO service_config (service, key, value, updated_by) VALUES (%s,'standings_posted',%s::jsonb,%s) "
                            "ON CONFLICT (service, key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()",
                            (SERVICE, json.dumps({"week": week}), SERVICE))
    print(f"{len(games)} rated games, {len(table)} ratings")
    return 0


def selftest() -> int:
    assert abs(expected(1000, 1000) - 0.5) < 1e-9
    t = rate([(1, "A", "checkers", "AI Hard", 1.0, True, 1400)])
    assert t[("A", "checkers")]["rating"] > 1000 + 28 and t[("A", "checkers")]["best_win"] == "AI Hard"
    t = rate([(1, "A", "chess", "B", 1.0, False, None)])
    assert round(t[("A", "chess")]["rating"]) == 1016 and round(t[("B", "chess")]["rating"]) == 1000  # B is only rated when B's row arrives
    row = {"player": "default", "summary": {"variant": "connectFour", "winner": "BLUE FORCE",
           "seats": [{"name": "BLUE FORCE", "control": "Human"}, {"name": "RED FORCE", "control": "AI · Nova"}]}}
    assert board_result(row) == [("Little Mister", "connectFour", "AI Nova", 1.0, True, 1700)]
    row["summary"]["seats"][1]["control"] = "Human"
    assert board_result(row) == []          # hot-seat: can't attribute
    row["summary"]["seats"][1]["control"] = "LAN opponent"
    assert board_result(row) == []
    ch = {"player": "default", "summary": {"winner": "black", "players": {
        "white": {"kind": "human", "account": "default", "local": True}, "black": {"kind": "nova", "level": 3}}}}
    assert chess_result(ch) == [("Little Mister", "chess", "Nova L3", 0.0, True, CHESS_AI[3])]
    assert "No rated games yet" in standings_text({})
    r = link_row("x", "connectFour", 1.0, "AI Nova", dt.datetime(2026, 11, 30, 10, tzinfo=dt.timezone.utc))
    assert r == {"id": "x", "game": "connectFour", "title": "Connect Four", "result": "win", "opponent": "AI Nova",
                 "ended_at": "2026-11-30T10:00:00Z"}, r
    print("selftest ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
