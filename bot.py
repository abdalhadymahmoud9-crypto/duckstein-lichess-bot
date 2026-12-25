#!/usr/bin/env python3
"""Duckstein — a Lichess bot that plays with Stockfish and narrates its moves.

Connects to the Lichess Bot API, accepts challenges, plays with a real engine,
and talks in the game chat in the duck's voice while it plays.
"""
import json
import os
import random
import threading
import time

import chess
import chess.engine
import requests

TOKEN = os.environ["LICHESS_TOKEN"]
BASE = "https://lichess.org"
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "User-Agent": "DucksteinBot/1.0 (https://lichess.org/@/itsduckstein)",
}
STREAM_HEADERS = dict(HEADERS, Accept="application/x-ndjson")
ENGINE_PATH = os.environ.get("ENGINE_PATH", "/workspace/duckstein/stockfish/stockfish-ubuntu-x86-64-avx2")
MOVE_TIME = float(os.environ.get("MOVE_TIME", "1.2"))
THINK_TIMEOUT = float(os.environ.get("THINK_TIMEOUT", "20"))
ENGINE_DEPTH = int(os.environ.get("ENGINE_DEPTH", "0"))

# Live view of the game the bot is playing, read by run.py over the health
# port. run.py uses it to tell a real stall (our turn, no move sent) from a
# game that is simply taking a while.
STATUS = {"game": None, "status": None, "plies": 0, "my_turn": False,
          "turn_since": 0.0, "last_move_at": 0.0, "updated_at": 0.0}
# The free host gives the bot no port to listen on, so run.py reads this file
# instead of asking the process over HTTP.
STATUS_FILE = os.environ.get("BOT_STATUS_FILE", "/tmp/duck_status.json")


def write_status():
    try:
        with open(STATUS_FILE, "w") as _f:
            json.dump(STATUS, _f)
    except Exception:
        pass

QUACKS_OPEN = [
    "Duckstein online. I'll say why I move while I move. Watch the board, not me.",
    "Quack. I'm a duck, I'm a bot, and I'm going to explain every move. Try to keep up.",
    "Hello human. I play with an engine and I'll narrate it. No secrets, no cheating, just a duck.",
]

QUACKS_LOSE = [
    "Good game. My duck brain ran out of ideas there.",
    "You got me. Quack of respect.",
    "Well played. I'll be back with sharper feathers.",
]

PIECE_NAMES = {
    chess.PAWN: "pawn",
    chess.KNIGHT: "knight",
    chess.BISHOP: "bishop",
    chess.ROOK: "rook",
    chess.QUEEN: "queen",
    chess.KING: "king",
}


SF_URL = "https://github.com/official-stockfish/Stockfish/releases/download/sf_17.1/stockfish-ubuntu-x86-64-avx2.tar"


def ensure_stockfish(dest="/tmp/stockfish"):
    """Download Stockfish once on a host that does not ship the binary."""
    if os.path.exists(dest):
        return dest
    import tarfile
    tar_path = "/tmp/sf.tar"
    print("[bot] downloading stockfish", flush=True)
    with requests.get(SF_URL, stream=True, timeout=300) as r:
        with open(tar_path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    with tarfile.open(tar_path) as t:
        t.extractall("/tmp/sfx")
    for root, _dirs, files in os.walk("/tmp/sfx"):
        for fn in files:
            if fn.startswith("stockfish-ubuntu"):
                src = os.path.join(root, fn)
                os.replace(src, dest)
                os.chmod(dest, 0o755)
                return dest
    raise RuntimeError("stockfish binary not found in archive")



CE_CACHE = {}
CE_LAST = [0.0]


def cloud_move(board):
    """Best move from Lichess Cloud Eval (Stockfish on Lichess servers).

    The free host has no RAM for a local engine, so every move is looked up
    on Lichess's own cloud evaluation service, with a small fallback for
    positions they have not analysed yet.
    """
    fen = board.fen()
    uci = CE_CACHE.get(fen)
    if uci:
        try:
            m = chess.Move.from_uci(uci)
            if m in board.legal_moves:
                return m
        except Exception:
            pass
    gap = time.time() - CE_LAST[0]
    if gap < 0.6:
        time.sleep(0.6 - gap)
    uci = None
    try:
        r = requests.get(BASE + "/api/cloud-eval", headers=HEADERS,
                         params={"fen": fen, "multiPv": 1}, timeout=20)
        CE_LAST[0] = time.time()
        if r.status_code == 200:
            pvs = (r.json() or {}).get("pvs") or []
            if pvs:
                moves = (pvs[0].get("moves") or "").split()
                if moves:
                    uci = moves[0]
    except Exception as e:  # noqa: BLE001
        print(f"[warn] cloud-eval: {e}", flush=True)
    CE_CACHE[fen] = uci
    if uci:
        try:
            m = chess.Move.from_uci(uci)
            if m in board.legal_moves:
                return m
        except Exception:
            pass
    for m in board.legal_moves:
        if board.is_capture(m) or board.gives_check(m):
            return m
    return random.choice(list(board.legal_moves))


def post(path, data=None):
    try:
        r = requests.post(BASE + path, headers=HEADERS, json=data or {}, timeout=20)
        if r.status_code >= 400:
            print(f"[warn] POST {path} -> {r.status_code} {r.text[:120]}", flush=True)
        return r
    except Exception as e:  # noqa: BLE001
        print(f"[warn] POST {path} failed: {e}", flush=True)
        return None


def say(game_id, text, room="player"):
    post(f"/api/bot/game/{game_id}/chat", {"room": room, "text": text[:400]})


def eval_word(cp):
    """Turn a centipawn score into something a person reads quickly."""
    if cp is None:
        return "unclear"
    p = cp / 100.0
    if abs(p) < 0.4:
        return "about level"
    return f"{'+' if p > 0 else ''}{p:.1f}"


def explain(board, move, info, my_turn_eval, ply):
    """One short duck-voiced line about the move just played."""
    san = board.san(move)
    bits = []
    if board.is_castling(move):
        bits.append(f"{san} — king tucked away, I don't like surprise attacks")
    elif board.is_en_passant(move):
        bits.append(f"{san} — sneaky pawn grab, that one was free")
    elif board.is_capture(move):
        victim = board.piece_at(move.to_square)
        if victim is None:  # en passant handled above
            victim = board.piece_at(move.to_square)
        name = PIECE_NAMES.get(victim.piece_type, "piece") if victim else "piece"
        bits.append(f"{san} — took your {name}, thanks for the gift")
    elif move.promotion:
        bits.append(f"{san} — that pawn just became a {PIECE_NAMES.get(move.promotion, 'piece')}. Quack.")
    else:
        bits.append(f"{san}")

    if board.gives_check(move):
        bits.append("check, your king looks nervous")

    # what the engine thinks this does for me
    pv = []
    if info:
        pv = [board.san(m) for m in info.get("pv", [])[:4] if m in board.legal_moves]
        if pv and pv[0] == san:
            pv = pv[1:3]
        else:
            pv = pv[:2]
    if pv:
        bits.append("plan: " + " then ".join(pv))

    if my_turn_eval is not None:
        bits.append(f"I think it's {eval_word(my_turn_eval)} for me")
    return ", ".join(bits) + "."


class Game(threading.Thread):
    def __init__(self, game_id, engine_path):
        super().__init__(daemon=True)
        self.game_id = game_id
        self.engine_path = engine_path
        self.state = None
        self.my_color = None
        self.board = chess.Board()
        self.ply = 0
        self.last_talk_ply = -10
        self.engine = None

    # --- engine -----------------------------------------------------------
    def start_engine(self):
        # Use the local Stockfish if the host has room for it; otherwise fall
        # back to Lichess Cloud Eval, which needs no local memory.
        self.engine = None
        path = os.environ.get("ENGINE_PATH") or self.engine_path
        try:
            if path and os.path.exists(path):
                self.engine = chess.engine.SimpleEngine.popen_uci(path)
                try:
                    self.engine.configure({"Threads": 1, "Hash": 16, "Use NNUE": False})
                except Exception:
                    self.engine.configure({"Threads": 1, "Hash": 16})
                _self_test = self.engine.analyse(chess.Board(), chess.engine.Limit(depth=6))
                print(f"[bot] local engine up: {path} selftest={_self_test['score'].pov(chess.WHITE)}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] local engine unavailable, using cloud-eval: {e}", flush=True)
            self.engine = None

    def think(self, board):
        if self.engine is None:
            self.start_engine()
        if self.engine is not None:
            eng = self.engine
            box = {}

            def _search():
                try:
                    box["info"] = eng.analyse(board, chess.engine.Limit(time=MOVE_TIME))
                except Exception as e:  # noqa: BLE001
                    box["err"] = e

            th = threading.Thread(target=_search, daemon=True)
            th.start()
            th.join(THINK_TIMEOUT)
            if "info" in box:
                info = box["info"]
                return info["pv"][0], info, info["score"].pov(board.turn)
            print(f"[warn] engine stalled >{THINK_TIMEOUT}s, killing it and using cloud-eval", flush=True)
            try:
                eng.close()
            except Exception:  # noqa: BLE001
                pass
            self.engine = None
        return cloud_move(board), None, None

    # --- chat -------------------------------------------------------------
    def maybe_say(self, text, force=False):
        if force or self.ply - self.last_talk_ply >= 2:
            say(self.game_id, text)
            self.last_talk_ply = self.ply

    # --- main loop --------------------------------------------------------
    def run(self):
        try:
            self.start_engine()
        except Exception as e:  # noqa: BLE001
            print(f"[err] engine start: {e}", flush=True)
            return
        url = f"{BASE}/api/bot/game/stream/{self.game_id}"
        try:
            with requests.get(url, headers=STREAM_HEADERS, stream=True, timeout=120) as r:
                for raw in r.iter_lines():
                    if not raw:
                        continue
                    ev = json.loads(raw)
                    t = ev.get("type")
                    if t == "gameFull":
                        self.initial_fen = ev.get("initialFen") or chess.STARTING_FEN
                        self.my_color = ev["white"]["id"].lower() == "itsduckstein"
                        self.state = ev["state"]
                        self.on_state(first=True)
                    elif t == "gameState":
                        self.state = ev
                        self.on_state()
                    elif t == "chatLine":
                        pass
        except Exception as e:  # noqa: BLE001
            print(f"[err] game {self.game_id}: {e}", flush=True)
        finally:
            if self.engine:
                try:
                    self.engine.quit()
                except Exception:  # noqa: BLE001
                    pass

    def on_state(self, first=False):
        st = self.state
        if not st:
            return
        status = st.get("status")
        fen = st.get("fen")
        if fen and fen not in ("startpos", "start"):
            self.board = chess.Board(fen)
        else:
            base = getattr(self, "initial_fen", None) or chess.STARTING_FEN
            if base in ("startpos", "start"): base = chess.STARTING_FEN
            self.board = chess.Board(base)
            for mv in (st.get("moves") or "").split():
                self.board.push_uci(mv)
        self.ply = st.get("moves", "").count(" ") + (1 if st.get("moves") else 0)

        _now = time.time()
        _mine = bool(status == "started" and self.my_color is not None
                     and self.board.turn == self.my_color)
        if _mine and not STATUS.get("my_turn"):
            STATUS["turn_since"] = _now
        if not _mine:
            STATUS["turn_since"] = 0.0
        STATUS.update(game=self.game_id, status=status, plies=self.ply,
                      my_turn=_mine, updated_at=_now)
        write_status()

        if status != "started":
            if status in ("resign", "mate", "outoftime", "draw", "stalemate", "timeout", "aborted"):
                say(self.game_id, random.choice(QUACKS_LOSE) if status in ("resign", "mate", "outoftime", "timeout") else "Draw. Fair enough.")
            if self.engine is not None:
                try:
                    self.engine.quit()
                except Exception:  # noqa: BLE001
                    pass
                self.engine = None
                print(f"[bot] engine released for {self.game_id}", flush=True)
            return

        if first:
            say(self.game_id, random.choice(QUACKS_OPEN))

        if self.board.turn != self.my_color:
            return

        if getattr(self, "_moving", False):
            return
        self._moving = True
        try:
            move, info, score = self.think(self.board)
            san_board = self.board.copy()
            cp = score.score() if score else None
            line = explain(san_board, move, info, cp, self.ply)
            r = post(f"/api/bot/game/{self.game_id}/move/{move.uci()}")
            if r is not None and r.status_code == 200:
                STATUS["last_move_at"] = time.time()
                write_status()
                self.maybe_say(line, force=(self.ply < 2))
            else:
                print(f"[warn] move rejected {move.uci()}", flush=True)
        finally:
            self._moving = False


class Bot:
    def __init__(self):
        self.engine_path = ENGINE_PATH
        self.games = {}

    def accept(self, ch):
        if ch.get("direction") == "out":
            return
        if (ch.get("challenger") or {}).get("id", "").lower() == "itsduckstein":
            return
        vid = ch.get("id")
        speed = (ch.get("speed") or "").lower()
        if speed in ("ultrabullet",):
            return
        tc = ch.get("timeControl") or {}
        limit = tc.get("limit") or 0
        if limit and limit > 900:
            return
        post(f"/api/challenge/{vid}/accept")

    def resume(self):
        try:
            r = requests.get(f"{BASE}/api/account/playing", headers=HEADERS, timeout=20).json()
            for g in r.get("nowPlaying", []):
                gid = g["gameId"]
                if gid not in self.games:
                    print(f"[bot] resuming {gid}", flush=True)
                    g_ = Game(gid, self.engine_path)
                    self.games[gid] = g_
                    g_.start()
        except Exception as e:  # noqa: BLE001
            print(f"[warn] resume: {e}", flush=True)

    def run(self):
        self.resume()
        while True:
            try:
                with requests.get(f"{BASE}/api/stream/event", headers=STREAM_HEADERS, stream=True, timeout=120) as r:
                    for raw in r.iter_lines():
                        if not raw:
                            continue
                        ev = json.loads(raw)
                        t = ev.get("type")
                        if t == "challenge":
                            self.accept(ev["challenge"])
                        elif t == "gameStart":
                            gid = ev["game"]["id"]
                            if gid not in self.games:
                                g = Game(gid, self.engine_path)
                                self.games[gid] = g
                                g.start()
                        elif t == "gameFinish":
                            self.games.pop(ev["game"]["id"], None)
            except Exception as e:  # noqa: BLE001
                print(f"[err] event stream: {e}", flush=True)
                time.sleep(5)


def health_server():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/status"):
                _body = json.dumps(STATUS).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(_body)))
                self.end_headers()
                self.wfile.write(_body)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"quack")

        def log_message(self, *a):
            pass

    port = int(os.environ.get("PORT", "8080"))
    HTTPServer(("0.0.0.0", port), H).serve_forever()


if __name__ == "__main__":
    if os.environ.get("PORT") or os.environ.get("HEALTH_PORT"):
        threading.Thread(target=health_server, daemon=True).start()
    me = requests.get(f"{BASE}/api/account", headers=HEADERS, timeout=20).json()
    print(f"[bot] logged in as {me['username']} title={me.get('title')}", flush=True)
    Bot().run()
