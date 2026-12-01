#!/usr/bin/env python3
"""nova_wopr_games.py — play GTNW Chess's games against Nova over Slack / Signal / Discord ("wopr …" messages).

The gateway (nova_gateway/agent.py, run_agent) answers any message that starts with "wopr" deterministically by
POSTing it here; no LLM ever sees or rewrites a move. This service runs on the Studio (.6), where GTNW Chess is
installed, and drives the app headless: `GTNW Chess --wopr` takes one JSON turn on stdin (rebuild from seed +
history, play the human's move, let every AI seat answer) and prints JSON (see WOPRCLI.swift in kochj23/GTNWChess).

State: nova_ops.wopr_games, one row per game; the open game per (person, venue) is the one with finished_at NULL.
Venue = Slack channel id, or the channel name ("signal", "discord"). Finished games stay for ratings
(nova_wopr_ratings.py).

Commands (after "wopr"):
  wopr                          help + the game list
  wopr play <game> [easy|medium|hard|nova] [black|second] [N players]
  wopr <move>                   e.g. "wopr e4", "wopr c3-d4", "wopr 4", "wopr #3" (number from the list)
  wopr moves | board | resign | games

Images (Slack only): the board is rendered by the app to a PNG and uploaded into the same thread.

Run:   /opt/homebrew/bin/python3 nova_wopr_games.py            (launchd net.digitalnoise.nova-wopr-games, port 18797)
Test:  /opt/homebrew/bin/python3 nova_wopr_games.py --selftest  (parsing only, no DB/app)
       curl -s localhost:18797/wopr -d '{"person":"test","venue":"cli","text":"wopr play connect four"}'
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("NOVA_WOPR_PORT", "18797"))
# GTNW Games 2.0 (renamed from GTNW Chess); the old path is the fallback until every Mac has 2.0.
APP = os.environ.get("NOVA_WOPR_APP") or next(
    (p for p in ("/Applications/GTNW Games.app/Contents/MacOS/GTNW Games",
                 "/Applications/GTNW Chess.app/Contents/MacOS/GTNW Chess") if os.path.exists(p)),
    "/Applications/GTNW Games.app/Contents/MacOS/GTNW Games")
# Only the gateway nodes (and this host) may call in; nothing here is secret, but moves are someone's game.
ALLOWED = {"127.0.0.1", "::1", "192.168.1.2", "192.168.1.6", "192.168.1.250"}
LIST_MAX = 18

log = logging.getLogger("wopr")

# alias -> (kind rawValue, title, player options)
GAMES = {
    "chess": ("chess", "Chess", [2]),
    "checkers": ("checkers", "Checkers", [2]), "draughts": ("checkers", "Checkers", [2]),
    "reversi": ("reversi", "Reversi", [2]), "othello": ("reversi", "Reversi", [2]),
    "connect four": ("connectFour", "Connect Four", [2]), "connect 4": ("connectFour", "Connect Four", [2]),
    "c4": ("connectFour", "Connect Four", [2]),
    "chinese checkers": ("chineseCheckers", "Chinese Checkers", [2, 3, 4, 6]),
    "gomoku": ("gomoku", "Gomoku", [2]), "five in a row": ("gomoku", "Gomoku", [2]),
    "hex": ("hex", "Hex", [2]),
    "dots and boxes": ("dotsAndBoxes", "Dots & Boxes", [2]), "dots": ("dotsAndBoxes", "Dots & Boxes", [2]),
    "nine mens morris": ("nineMensMorris", "Nine Men's Morris", [2]), "morris": ("nineMensMorris", "Nine Men's Morris", [2]),
    "mancala": ("mancala", "Mancala", [2]), "kalah": ("mancala", "Mancala", [2]),
    "battleship": ("battleship", "Battleship", [2]),
    "backgammon": ("backgammon", "Backgammon", [2]),
    "go": ("go", "Go 9×9", [2]),
    "conquest": ("conquest", "Global Conquest", [2, 3, 4]), "global conquest": ("conquest", "Global Conquest", [2, 3, 4]),
    "blackjack": ("blackjack", "Black Jack", [2]), "black jack": ("blackjack", "Black Jack", [2]),
    "poker": ("poker", "Texas Hold'em", [2, 3, 4, 5, 6]), "holdem": ("poker", "Texas Hold'em", [2, 3, 4, 5, 6]),
    "texas holdem": ("poker", "Texas Hold'em", [2, 3, 4, 5, 6]),
    "tic tac toe": ("ticTacToe", "Tic-Tac-Toe", [2]), "tictactoe": ("ticTacToe", "Tic-Tac-Toe", [2]),
    "noughts and crosses": ("ticTacToe", "Tic-Tac-Toe", [2]),
    "hearts": ("hearts", "Hearts", [4]),
    "gin rummy": ("ginRummy", "Gin Rummy", [2]), "gin": ("ginRummy", "Gin Rummy", [2]),
    "bridge": ("bridge", "Bridge", [4]), "contract bridge": ("bridge", "Bridge", [4]),
}
LEVELS = {"easy": 0, "medium": 1, "hard": 2, "nova": 3}
LEVEL_NAMES = ["Easy", "Medium", "Hard", "Nova"]

HELP = ("*WOPR: SHALL WE PLAY A GAME?*\n"
        "`wopr play <game> [easy|medium|hard|nova] [black]` starts one; then `wopr <move>` "
        "(or `wopr #3` for the 3rd move in the list), `wopr moves`, `wopr board`, `wopr resign`.\n"
        "Games: chess, checkers, reversi, connect four, chinese checkers (2/3/4/6), gomoku, hex, dots and boxes, "
        "morris, mancala, battleship, backgammon, go, conquest (2/3/4), blackjack, poker (2-6), tic tac toe, "
        "hearts, gin rummy, bridge. Card games show only your own hand.")


# ---------------------------------------------------------------- parsing (pure)

def parse(text: str) -> tuple[str, dict]:
    """'wopr play chess hard black' -> ('play', {...}); 'wopr e4' -> ('move', {'move': 'e4'})."""
    t = re.sub(r"^\s*wopr\b[:,]?\s*", "", text.strip(), flags=re.I).strip()
    low = t.lower().replace("’", "'").replace("'", "")
    if low in ("", "help", "?"):
        return "help", {}
    if low in ("moves", "board", "resign", "games", "show"):
        return ("board" if low == "show" else low), {}
    m = re.match(r"^(?:play|new|start)\s+(.+)$", low)
    if m:
        rest = " " + m.group(1) + " "
        game = None
        for alias in sorted(GAMES, key=len, reverse=True):
            if f" {alias} " in rest:
                game = alias
                rest = rest.replace(f" {alias} ", " ", 1)
                break
        if not game:
            return "error", {"error": "I don't know that game. " + HELP}
        level = next((LEVELS[w] for w in rest.split() if w in LEVELS), 1)
        second = bool(re.search(r"\b(black|second|white is nova|you first|nova first)\b", rest))
        pm = re.search(r"\b([2-6])(?:\s*(?:players|player|p|way))?\b", rest)
        players = int(pm.group(1)) if pm else 2
        kind, title, opts = GAMES[game]
        if players not in opts:
            players = opts[0] if 2 not in opts else 2
        # Blackjack's seat 1 is the house: you always play the hand.
        return "play", {"kind": kind, "title": title, "level": level,
                        "human": 1 if second and kind != "blackjack" else 0, "players": players}
    return "move", {"move": t}


# ---------------------------------------------------------------- app + DB

def app_turn(req: dict) -> dict:
    p = subprocess.run([APP, "--wopr"], input=json.dumps(req), capture_output=True, text=True, timeout=45)
    line = (p.stdout or "").strip().splitlines()[-1:] or ["{}"]
    try:
        return json.loads(line[0])
    except json.JSONDecodeError:
        return {"ok": False, "error": f"engine said: {(p.stderr or p.stdout)[:200]}"}


def db():
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import nova_config
    return nova_config.pg_connect("nova_ops")


SCHEMA = """
CREATE TABLE IF NOT EXISTS wopr_games (
  id          bigserial PRIMARY KEY,
  person      text NOT NULL,
  venue       text NOT NULL,
  game        text NOT NULL,
  players     int  NOT NULL DEFAULT 2,
  seed        text NOT NULL DEFAULT '0',
  history     jsonb NOT NULL DEFAULT '[]'::jsonb,
  level       int  NOT NULL DEFAULT 1,
  human_seat  int  NOT NULL DEFAULT 0,
  started_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz,
  result      text,            -- win / loss / draw / resigned (from the human's side)
  winner_seat int
);
CREATE UNIQUE INDEX IF NOT EXISTS wopr_games_open ON wopr_games (person, venue) WHERE finished_at IS NULL;
"""

_lock = threading.Lock()


def open_game(cur, person, venue):
    cur.execute("SELECT id, game, players, seed, history, level, human_seat FROM wopr_games "
                "WHERE person=%s AND venue=%s AND finished_at IS NULL", (person, venue))
    r = cur.fetchone()
    return None if not r else dict(zip(["id", "game", "players", "seed", "history", "level", "human"], r))


def title_of(kind: str) -> str:
    return next((t for k, t, _ in GAMES.values() if k == kind), kind)


# ---------------------------------------------------------------- replies

def reply_for(g: dict, res: dict, *, fresh=False, list_all=False) -> str:
    names = res.get("names") or ["BLUE FORCE", "RED FORCE"]
    me = names[g["human"]] if g["human"] < len(names) else "you"
    lines = []
    if fresh:
        lines.append(f"*WOPR · {title_of(g['game']).upper()}*: you are {me}, Nova plays at {LEVEL_NAMES[g['level']]}.")
    for p in res.get("played", []):
        who = "You" if p["seat"] == g["human"] else f"Nova ({p['name']})"
        lines.append(f"{who}: *{p['text']}*" + ("  ✕" if p.get("capture") else ""))
    if res.get("scores"):
        lines.append(" · ".join(f"{names[i]} {s}" for i, s in enumerate(res["scores"])) + f" ({res.get('scoreNoun', 'score')})")
    lines.append(res.get("status", ""))
    legal = res.get("legal") or []
    if legal and not res.get("over"):
        shown = legal if list_all else legal[:LIST_MAX]
        lines.append("Your moves: " + " · ".join(f"#{i + 1} {m}" for i, m in enumerate(shown))
                     + (f" · …{len(legal) - len(shown)} more (`wopr moves`)" if len(legal) > len(shown) else ""))
    if res.get("over"):
        lines.append("A STRANGE GAME. SHALL WE PLAY ANOTHER? (`wopr play …`)")
    return "\n".join(l for l in lines if l)


def post_image(path, channel, thread):
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import slack_post_image
        slack_post_image.upload_image(path, channel, "", thread or "")
    except SystemExit:
        log.warning("board image upload failed")
    except Exception as e:  # never lose the move over a picture
        log.warning(f"board image upload failed: {e}")


def handle(person: str, venue: str, text: str, slack_channel: str = "", slack_thread: str = "") -> str:
    cmd, a = parse(text)
    if cmd == "help":
        return HELP
    if cmd == "error":
        return a["error"]
    with _lock, db() as conn, conn.cursor() as cur:
        g = open_game(cur, person, venue)
        if cmd == "games":
            cur.execute("SELECT game, result, count(*) FROM wopr_games WHERE person=%s AND finished_at IS NOT NULL "
                        "GROUP BY 1,2 ORDER BY 1,2", (person,))
            rows = cur.fetchall()
            now = f"Open: {title_of(g['game'])}." if g else "No game open."
            return now + ("\n" + "\n".join(f"{title_of(k)}: {r or '?'} ×{n}" for k, r, n in rows) if rows else "")
        if cmd == "play":
            if g:
                cur.execute("UPDATE wopr_games SET finished_at=now(), result='abandoned' WHERE id=%s", (g["id"],))
            seed = str(int.from_bytes(os.urandom(8), "big") or 1)
            g = {"game": a["kind"], "players": a["players"], "seed": seed, "history": [], "level": a["level"], "human": a["human"]}
            cur.execute("INSERT INTO wopr_games (person, venue, game, players, seed, level, human_seat) VALUES "
                        "(%s,%s,%s,%s,%s,%s,%s) RETURNING id", (person, venue, g["game"], g["players"], seed, g["level"], g["human"]))
            g["id"] = cur.fetchone()[0]
            move = None
        else:
            if not g:
                return "No game open. " + HELP
            if cmd == "resign":
                cur.execute("UPDATE wopr_games SET finished_at=now(), result='resigned' WHERE id=%s", (g["id"],))
                return f"{title_of(g['game'])}: resignation accepted. WOPR logs another victory. `wopr play …` for a rematch."
            move = a["move"] if cmd == "move" else None
        png = tempfile.mktemp(prefix="wopr-", suffix=".png") if slack_channel else None
        res = app_turn({"game": g["game"], "players": g["players"], "seed": g["seed"], "history": g["history"],
                        "level": g["level"], "human": g["human"], "move": move, "render": png})
        if not res.get("ok"):
            return f"WOPR: {res.get('error', 'no answer')}" + ("" if cmd == "move" else "")
        over = res.get("over")
        result = None
        if over:
            w = res.get("winner")
            result = "draw" if w is None else ("win" if w == g["human"] else "loss")
        cur.execute("UPDATE wopr_games SET history=%s::jsonb, updated_at=now(), finished_at=CASE WHEN %s THEN now() END, "
                    "result=%s, winner_seat=%s WHERE id=%s",
                    (json.dumps(res.get("history", [])), bool(over), result, res.get("winner"), g["id"]))
    if png and os.path.exists(png):
        post_image(png, slack_channel, slack_thread)
        os.unlink(png)
    return reply_for(g, res, fresh=(cmd == "play"), list_all=(cmd == "moves"))


# ---------------------------------------------------------------- HTTP

class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info("%s " + fmt, self.client_address[0], *args)

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "app": os.path.exists(APP)})
        self._send(404, {"ok": False})

    def do_POST(self):
        if self.client_address[0] not in ALLOWED:
            return self._send(403, {"ok": False})
        if self.path != "/wopr":
            return self._send(404, {"ok": False})
        try:
            n = min(int(self.headers.get("Content-Length", "0")), 8192)
            req = json.loads(self.rfile.read(n) or b"{}")
            person = str(req.get("person") or "unknown")[:64]
            venue = str(req.get("venue") or "unknown")[:64]
            text = str(req.get("text") or "")[:500]
            reply = handle(person, venue, text, str(req.get("slack_channel") or ""), str(req.get("slack_thread") or ""))
            self._send(200, {"ok": True, "reply": reply})
        except Exception as e:
            log.exception("wopr turn failed")
            self._send(200, {"ok": False, "reply": f"WOPR fault: {type(e).__name__}. The game is saved; try again."})


def selftest():
    assert parse("wopr")[0] == "help"
    c, a = parse("wopr play chess hard black")
    assert c == "play" and a["kind"] == "chess" and a["level"] == 2 and a["human"] == 1, a
    c, a = parse("WOPR play chinese checkers 6 players nova")
    assert a["kind"] == "chineseCheckers" and a["players"] == 6 and a["level"] == 3, a
    c, a = parse("wopr play connect four")
    assert a["kind"] == "connectFour" and a["level"] == 1 and a["players"] == 2, a
    c, a = parse("wopr play nine men's morris easy")
    assert a["kind"] == "nineMensMorris" and a["level"] == 0, a
    c, a = parse("wopr play conquest 5")
    assert a["players"] == 2, a  # 5 isn't offered -> 2
    c, a = parse("wopr play hearts nova")
    assert a["kind"] == "hearts" and a["players"] == 4 and a["level"] == 3, a
    c, a = parse("wopr play blackjack second")
    assert a["kind"] == "blackjack" and a["human"] == 0, a
    c, a = parse("wopr play gin rummy hard")
    assert a["kind"] == "ginRummy", a
    assert parse("wopr c3-d4") == ("move", {"move": "c3-d4"})
    assert parse("wopr: #3") == ("move", {"move": "#3"})
    assert parse("wopr play tiddlywinks")[0] == "error"
    r = reply_for({"game": "checkers", "human": 0, "level": 1},
                  {"names": ["BLUE FORCE", "RED FORCE"], "played": [{"seat": 0, "name": "BLUE FORCE", "text": "c3-d4"},
                   {"seat": 1, "name": "RED FORCE", "text": "f6-e5", "capture": False}],
                   "status": "BLUE FORCE TO MOVE", "legal": [f"m{i}" for i in range(30)], "over": False})
    assert "You: *c3-d4*" in r and "Nova (RED FORCE): *f6-e5*" in r and "12 more" in r, r
    print("selftest ok")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if "--selftest" in sys.argv:
        selftest()
        sys.exit(0)
    if "--schema" in sys.argv:
        with db() as c, c.cursor() as cur:
            cur.execute(SCHEMA)
        print("schema ok")
        sys.exit(0)
    log.info(f"WOPR games on :{PORT}, app {APP}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
