import json, os, random, threading, time
import requests

HERE = os.path.dirname(os.path.abspath(__file__))

# The host panel keeps its environment variables in a .env file next to this
# script rather than in the process environment, so load it first.
try:
    with open(os.path.join(HERE, ".env")) as _f:
        for _line in _f:
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
except FileNotFoundError:
    pass

os.environ.setdefault("ENGINE_PATH", "/tmp/stockfish")
print("[run] token present:", bool(os.environ.get("LICHESS_TOKEN")), flush=True)
print("[run] engine:", os.environ.get("ENGINE_PATH"), os.path.exists(os.environ["ENGINE_PATH"]), flush=True)

ENGINE_OK = False
try:
    import subprocess, tarfile
    if not os.path.exists("/tmp/stockfish"):
        # Small engine on purpose: the free host caps us at 256 MB, and the
        # 80 MB Stockfish 16/17 binaries plus their NNUE nets pushed the box
        # into the OOM killer mid-game. Fairy-Stockfish 14 is 2.3 MB and can
        # run with classic evaluation (Use NNUE off).
        _urls = [
            "https://github.com/fairy-stockfish/Fairy-Stockfish/releases/download/fairy_sf_14/fairy-stockfish_x86-64",
            "https://github.com/fairy-stockfish/Fairy-Stockfish/releases/download/fairy_sf_14/fairy-stockfish_x86-64-modern",
        ]
        print("[diag] streaming engine download (no temp files)", flush=True)
        for _url in _urls:
            try:
                with requests.get(_url, stream=True, timeout=300) as _resp:
                    _resp.raise_for_status()
                    with open("/tmp/stockfish", "wb") as _out:
                        for _chunk in _resp.iter_content(1 << 20):
                            _out.write(_chunk)
                if os.path.getsize("/tmp/stockfish") > 100000:
                    os.chmod("/tmp/stockfish", 0o755)
                    print("[diag] engine fetched:", _url.rsplit("/", 1)[-1], os.path.getsize("/tmp/stockfish"), flush=True)
                    break
            except Exception as _de:
                print("[diag] download failed:", _de, flush=True)
    os.environ["ENGINE_PATH"] = "/tmp/stockfish"
    _probes = []
    for _i in range(2):
        _o = subprocess.run(["/tmp/stockfish"], input="uci\nquit\n", capture_output=True, text=True, timeout=60)
        _probes.append(_o.returncode)
        print("[diag] stockfish probe", _i + 1, "rc:", _o.returncode, _o.stdout.splitlines()[:1], flush=True)
        time.sleep(2)
    ENGINE_OK = _probes == [0, 0]
    print("[diag] engine ok (2 consecutive probes):", ENGINE_OK, flush=True)
except Exception as _e:
    print("[diag] stockfish probe failed:", _e, flush=True)

_bot_thread = threading.Thread(
    target=lambda: exec(open(os.path.join(HERE, "bot.py")).read(), {"__name__": "__main__"}),
    daemon=True,
)
_bot_thread.start()
time.sleep(12)

TOKEN = os.environ["LICHESS_TOKEN"]
BASE = "https://lichess.org"
HEAD = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json"}
ND = {"Authorization": "Bearer " + TOKEN, "Accept": "application/x-ndjson"}
# Keep the log next to the app so it can be read from the panel's file browser.
LOG = os.path.join(HERE, "matchlog.txt")
# Keep the state next to the app too, so the rate-limit history and a hold
# survive a deploy bouncing the process.
STATE = os.path.join(HERE, "autoplay_state.json")
ME = "itsduckstein"

OPPONENTS = [
    "RaspFish", "ResoluteBot", "ToromBot", "AllieTheChessBot", "Lynx_BOT",
    "Fairy-Stockfish", "EmptikBot", "Zahak", "WandererBot", "Humaia",
    "Boris-Trapsky", "LeelaRogue",
]
LIMIT, INC = 300, 0          # 5+0 (bots accept 300+0)
# The only bot that has answered 429 so far. A 429 from anyone else means the
# limit is on our account, not on that opponent, so it stops the matchmaker.
KNOWN_RATE_LIMITED = {"raspfish"}
# RaspFish refused four challenges in a row (429) and started nothing, so it is
# off the list for good; there are plenty of bots that do accept.
BLOCKED = {"raspfish"}
MAX_PER_DAY = 90             # stay under Lichess's 100/day/pair cap
THINK = os.environ.get("MOVE_TIME", "1.2")


def log(line):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    text = f"[{stamp}] {line}"
    print(text, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(text + "\n")
    except Exception:
        pass


def today():
    return time.strftime("%Y-%m-%d")


def load_state():
    try:
        with open(STATE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    if s.get("date") != today():
        s = {"date": today(), "sent": {}, "seen": [], "wins": 0, "losses": 0, "draws": 0,
             "streak": 0, "attempts": 0}
    return s


def save_state(s):
    try:
        with open(STATE, "w") as f:
            json.dump(s, f)
    except Exception:
        pass


_ignored = set()
_last_challenge = [0.0]
PAUSED = [False]
_hold_logged = [False]
# A hold flag next to the app: while it exists the matchmaker never
# challenges. It survives restarts, so a rate limit or a warning cannot be
# cleared by a deploy bouncing the process.
HOLD_FLAG = os.path.join(HERE, "hold.flag")
TEST_ONCE = [False]


def playing():
    try:
        r = requests.get(BASE + "/api/account/playing", headers=HEAD, timeout=20).json()
        # Only games that actually started. A challenge still waiting to be
        # accepted also shows up here with status "created", and counting it
        # as a running game made the stall check pause the matchmaker.
        return [g for g in r.get("nowPlaying", [])
                if g.get("gameId") not in _ignored and g.get("status") == "started"]
    except Exception as e:
        log(f"[auto] playing err {e}")
        return []


def bot_status():
    """What the bot process says it is doing (bot.py writes the file)."""
    for _p in (os.environ.get("BOT_STATUS_FILE"), "/tmp/duck_status.json"):
        if not _p:
            continue
        try:
            with open(_p) as _f:
                return json.load(_f)
        except Exception:
            pass
    return {}


def bot_stalled():
    """True only if it is our turn and no move has gone out for 150s.

    A long game is not a stall; the old check paused the matchmaker on any
    game older than 150 seconds, which is most of them.
    """
    s = bot_status()
    if not s.get("my_turn"):
        return False
    try:
        _since = float(s.get("turn_since") or 0)
    except Exception:
        return False
    return _since > 0 and (time.time() - _since) > 150


def idle_bots(names):
    """Names from this list that are online and not in a game right now.

    Challenging a bot that is already playing just wastes four minutes and a
    try, so ask Lichess which of them are free before picking one.
    """
    out = set()
    try:
        for i in range(0, len(names), 100):
            chunk = names[i:i + 100]
            r = requests.get(BASE + "/api/users/status", params={"ids": ",".join(chunk)},
                             headers=HEAD, timeout=20)
            for row in r.json():
                if row.get("online") and not row.get("playing"):
                    _n = row.get("name") or row.get("id") or ""
                    if _n:
                        out.add(_n.lower())
    except Exception as e:
        log(f"[auto] status err {e}")
        return None
    return out


def my_rating():
    try:
        me = requests.get(BASE + "/api/account", headers=HEAD, timeout=20).json()
        perfs = me.get("perfs", {})
        return {k: (v.get("rating"), v.get("games")) for k, v in perfs.items() if v.get("games")}
    except Exception as e:
        log(f"[auto] account err {e}")
        return {}


def collect_results(state):
    try:
        r = requests.get(
            BASE + f"/api/games/user/{ME}?max=10&rated=true&moves=false&clocks=false",
            headers=ND, timeout=25,
        )
        for raw in r.text.splitlines():
            if not raw.strip():
                continue
            g = json.loads(raw)
            gid = g.get("id")
            if gid in state["seen"]:
                continue
            state["seen"].append(gid)
            players = g.get("players", {})
            white = (players.get("white") or {}).get("user", {}).get("name", "?")
            black = (players.get("black") or {}).get("user", {}).get("name", "?")
            me_white = white.lower() == ME
            opp = black if me_white else white
            winner = g.get("winner")
            if not winner:
                res = "draw"
                state["draws"] += 1
            elif (winner == "white") == me_white:
                res = "win"
                state["wins"] += 1
            else:
                res = "loss"
                state["losses"] += 1
            diff = (players.get("white" if me_white else "black") or {}).get("ratingDiff")
            # Streak of losses in a row: a run of them with the same status is
            # the signal that the bot is broken, not that the engine is weak.
            state["streak"] = state.get("streak", 0) + 1 if res == "loss" else 0
            log(f"[game] {gid} vs {opp} {'white' if me_white else 'black'} {res} {g.get('status')} ratingDiff={diff} lossStreak={state['streak']}")
        state["seen"] = state["seen"][-200:]
    except Exception as e:
        log(f"[auto] results err {e}")
    return state


def hourly():
    perfs = my_rating()
    bits = " ".join(f"{k}={v[0]}({v[1]})" for k, v in sorted(perfs.items()))
    log(f"[rating] {bits}")


def mem_mb():
    for _p in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            with open(_p) as _f:
                return int(_f.read().strip()) / 1048576.0
        except Exception:
            pass
    return None


_mem_peak = [0.0]
_seen_gid = {}


def main():
    global _seen_gid
    log(f"[auto] matchmaker start think={THINK}s clock={LIMIT}+{INC}")
    hourly()
    last_hour = time.time()
    while True:
        try:
            if not _bot_thread.is_alive():
                log("[auto] bot thread died -> exit for restart")
                os._exit(1)
            state = load_state()
            state = collect_results(state)
            save_state(state)
            if time.time() - last_hour > 3600:
                hourly()
                last_hour = time.time()
            now_playing = playing()
            if now_playing:
                _m = mem_mb()
                if _m:
                    _mem_peak[0] = max(_mem_peak[0], _m)
                    if _m > 150 and not PAUSED[0]:
                        PAUSED[0] = True
                        log(f"[auto] memory {_m:.1f} MB over 150 MB limit: matchmaker PAUSED")
                if bot_stalled():
                    if not PAUSED[0]:
                        log("[auto] bot has not moved on its own turn for >150s: matchmaker PAUSED, no resign - letting the clock run out")
                    PAUSED[0] = True
                time.sleep(15)
                continue
            _seen_gid = {}
            if _mem_peak[0]:
                log(f"[auto] peak memory during last game: {_mem_peak[0]:.1f} MB")
                _mem_peak[0] = 0.0
            if PAUSED[0] and TEST_ONCE[0]:
                log("[auto] matchmaker paused (test game only); not challenging anyone")
                time.sleep(300)
                continue
            # Count real challenges only. The per-opponent penalty numbers are
            # not a budget: a handful of "100 games played today" answers (each
            # stored as MAX_PER_DAY) used to add up past this limit and put the
            # matchmaker to sleep for the rest of the day.
            total = state.get("attempts", 0)
            if total >= MAX_PER_DAY * len(OPPONENTS):
                log(f"[auto] daily attempt budget done ({total}), sleeping")
                time.sleep(600)
                continue
            if state.get("hold") or os.path.exists(HOLD_FLAG):
                if not _hold_logged[0]:
                    _hold_logged[0] = True
                    log("[auto] matchmaker on hold (Lichess rate limit or warning): not challenging, incoming challenges still accepted")
                time.sleep(600)
                continue
            try:
                _r = requests.get(BASE + "/api/bot/online", headers={"Accept": "application/x-ndjson"}, timeout=20)
                _bots = []
                for _l in _r.text.strip().split("\n"):
                    if not _l.strip():
                        continue
                    try:
                        _j = json.loads(_l)
                        _n = _j.get("username") or _j.get("id")
                        if _n and _n.lower() != ME.lower():
                            _bots.append(_n)
                    except Exception:
                        pass
            except Exception:
                _bots = []
            _low = {o.lower() for o in OPPONENTS}
            _extra = [b for b in _bots if b.lower() not in _low]
            pool = [o for o in OPPONENTS
                    if o.lower() not in BLOCKED and state["sent"].get(o, 0) < MAX_PER_DAY]
            # No random bots from the online list: a long list of quick
            # challenges is what tripped Lichess's rate limit at 05:31. The
            # known bots below are enough, one an hour.
            if not pool:
                log("[auto] no opponent with capacity, sleeping")
                time.sleep(300)
                continue
            if not pool:
                log("[auto] every opponent at cap, sleeping")
                time.sleep(600)
                continue
            _idle = idle_bots(pool[:300])
            if _idle:
                _free = [p for p in pool if p.lower() in _idle]
                if _free:
                    pool = _free
            # At most one challenge a minute, so a fast-failing loop cannot
            # turn into a burst that gets the bot rate-limited.
            # One challenge an hour, and never the same opponent twice in a
            # day: Lichess refused three challenges in a row, all to the same
            # bot, so the limit is probably per opponent.
            _today = today()
            _used_today = {k for k, d in (state.get("challenged") or {}).items() if d == _today}
            _fresh = [o for o in pool if o not in _used_today]
            if not _fresh:
                log("[auto] every opponent already challenged today: waiting for incoming challenges")
                time.sleep(1800)
                continue
            pool = _fresh
            _gap = 3600 - (time.time() - _last_challenge[0])
            if _gap > 0:
                time.sleep(_gap)
            target = min(pool, key=lambda o: state["sent"].get(o, 0))
            payload = {"rated": True, "clock": {"limit": LIMIT, "increment": INC},
                       "color": "random", "variant": "standard"}
            _last_challenge[0] = time.time()
            r = requests.post(BASE + f"/api/challenge/{target}", headers=HEAD, json=payload, timeout=25)
            log(f"[auto] challenge {target} -> {r.status_code} {r.text[:120]}")
            if r.status_code in (200, 201):
                TEST_ONCE[0] = True
                state["attempts"] = state.get("attempts", 0) + 1
                state["sent"][target] = state["sent"].get(target, 0) + 1
                if not isinstance(state.get("challenged"), dict):
                    state["challenged"] = {}
                state["challenged"][target] = today()
                save_state(state)
                # RaspFish and ResoluteBot often accept two to three minutes
                # after the challenge, so give it four minutes before giving up
                # and cancelling - otherwise the acceptance lands on a dead
                # challenge and the game never starts.
                for _ in range(60):
                    time.sleep(4)
                    if playing():
                        break
                else:
                    log(f"[auto] {target} did not start in 240s; trying next")
                    try:
                        _cid = r.json().get("id")
                    except Exception:
                        _cid = None
                    if _cid:
                        try:
                            _c = requests.post(BASE + f"/api/challenge/{_cid}/cancel", headers=HEAD, timeout=20)
                            log(f"[auto] cancel challenge {_cid} -> {_c.status_code}")
                        except Exception as _ce:
                            log(f"[auto] cancel err {_ce}")
                    state["sent"][target] = state["sent"].get(target, 0) + 8
                    save_state(state)
            elif r.status_code in (401, 403):
                # Anything about auth or permission means stop and let a human
                # look; never keep retrying against a warning.
                state["hold"] = True
                save_state(state)
                PAUSED[0] = True
                log(f"[auto] Lichess answered {r.status_code}: matchmaker STOPPED, needs a human. {r.text[:160]}")
                time.sleep(600)
            elif r.status_code == 429:
                # Rate limits are the first step towards a ban, so climb a
                # ladder instead of retrying: 15 minutes, then an hour, then
                # stop and wait for a human.
                _now = time.time()
                _rl = [t for t in state.get("rl", []) if _now - t < 3600]
                _rl.append(_now)
                state["rl"] = _rl
                # A refused opponent counts as tried for today: no point poking
                # the same bot again before tomorrow.
                if not isinstance(state.get("challenged"), dict):
                    state["challenged"] = {}
                state["challenged"][target] = today()
                if target.lower() not in KNOWN_RATE_LIMITED:
                    # A refusal from a fresh opponent is about our account,
                    # not about that bot: stop everything and wait for a human.
                    state["hold"] = True
                    save_state(state)
                    PAUSED[0] = True
                    log(f"[auto] rate limited (429) by {target}, a different opponent: matchmaker STOPPED, needs a human")
                else:
                    save_state(state)
                    log(f"[auto] rate limited (429) by {target} (#{len(_rl)} this hour): known opponent, waiting for the next hourly slot")
                time.sleep(600)
            else:
                state["sent"][target] = MAX_PER_DAY
                save_state(state)
                time.sleep(10)
        except Exception as e:
            log(f"[auto] loop err {e}")
            time.sleep(20)


if ENGINE_OK:
    main()
else:
    print("[auto] engine probe failed -> matchmaking disabled to protect rating", flush=True)
    while True:
        time.sleep(60)
        if not _bot_thread.is_alive():
            os._exit(1)

