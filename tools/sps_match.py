#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SPS (self-play) A/B match harness for VIVIO.

Plays a series of games between two USI engines (typically two VIVIO builds,
e.g. before/after a change), alternating colors, mimicking ShogiHome's USI
command flow:

    usi / setoption ... / isready (wait readyok) / usinewgame
    position startpos moves <hist> / go btime B wtime B byoyomi Y
    -> bestmove  (validated against an independent move generator)
    gameover <win|draw> to both engines, isready, usinewgame

Every bestmove is validated with tools/shogi_check.py (an independent,
engine-free implementation of the shogi rules).

Statistics (side-A viewpoint):
  - W/D/L and the overall score
  - Elo difference with a Wald 95% confidence interval
  - SPRT LLR with bounds [elo0, elo1]:
        LLR = W*ln(s1/s0) + L*ln((1-s1)/(1-s0)),
        s_i = 1 / (1 + 10**(-elo_i/400))
    (decisive-game formulation, as used by yane-sprt; draws enter through the
    stopping rule).  The match stops when |LLR| crosses one of the bounds
    ln(beta/(1-alpha)) / ln((1-beta)/alpha).

Draw handling: `draw` bestmove, 4-fold repetition of the exact position
(board + hands + side to move), or the ply limit.

Usage:
  python sps_match.py --a-exe DIR\\VIVIO.exe --a-dir DIR
                      --b-exe DIR2\\VIVIO.exe --b-dir DIR2
                      [--games 20] [--btime 1000] [--byoyomi 200]
                      [--max-plies 160] [--threads 1] [--elo0 0] [--elo1 3]
                      [--openings FILE] [--seed N] [--report FILE]
"""
import argparse, json, math, os, random, subprocess, sys, time, threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import shogi_check  # independent legality validation


class Eng:
    """One USI engine process with reader threads (ShogiHome-style driver)."""

    def __init__(self, exe, cwd, name, threads):
        self.name = name
        self.exe = os.path.abspath(exe)
        self.cwd = os.path.abspath(cwd)
        self.threads = threads
        self.out = []
        self.err = []
        self.p = None

    def start(self):
        self.p = subprocess.Popen(
            [self.exe], cwd=self.cwd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1)
        threading.Thread(target=self._rd, args=(self.p.stdout, self.out), daemon=True).start()
        threading.Thread(target=self._rd, args=(self.p.stderr, self.err), daemon=True).start()

    def _rd(self, stream, sink):
        try:
            for l in stream:
                sink.append(l.rstrip("\n"))
        except Exception:
            pass

    def send(self, s):
        self.p.stdin.write(s + "\n")
        self.p.stdin.flush()

    def alive(self):
        return self.p.poll() is None

    def wait_token(self, token, timeout):
        """Wait until a line starting with `token` appears; None on timeout, '__dead__' on exit."""
        t0 = time.time()
        n0 = len(self.out)
        while time.time() - t0 < timeout:
            if not self.alive():
                return "__dead__"
            for l in self.out[n0:]:
                if l.startswith(token):
                    return l
            time.sleep(0.02)
        return None

    def kill(self):
        try:
            self.send("quit")
        except Exception:
            pass
        time.sleep(0.2)
        try:
            self.p.kill()
        except Exception:
            pass


def setup(e):
    e.send("setoption name OwnBook value true")
    e.send("setoption name RandomBookSelect value true")
    e.send("setoption name ByoyomiMargin value %d" % args.byoyomi)
    e.send("setoption name Threads value %s" % args.threads)
    e.send("isready")
    r = e.wait_token("readyok", 30)
    if r in (None, "__dead__"):
        raise RuntimeError("%s: no readyok (r=%r)" % (e.name, r))
    e.send("usinewgame")


def position_key(pos):
    """Hashable key of a position (board + hands + side) for repetition checks."""
    cells = tuple(None if c is None else (c[0], c[1], c[2])
                  for row in pos.b for c in row)
    hands = tuple(tuple(h[k] for k in "PLNSGBR") for h in pos.hand)
    return (cells, hands, pos.side)


def play_game(eng_black, eng_white, openings):
    """Play one game.  Returns (winner, reason, moves, is_repetition).
    winner: 'A', 'B' or 'draw'."""
    moves = []
    seen = {}
    if openings:
        sfen = openings[random.randrange(len(openings))]
        base = "position sfen " + sfen
        start = shogi_check.Pos.from_sfen(sfen)
    else:
        base = "position startpos"
        start = shogi_check.Pos()
    for ply in range(args.max_plies):
        e = eng_black if ply % 2 == 0 else eng_white
        if not e.alive():
            raise RuntimeError("%s process died at ply %d" % (e.name, ply))
        pos = start.clone()
        for m in moves:
            pos.apply(m)
        e.send(base + ("" if not moves else " moves " + " ".join(moves)))
        e.send("go btime %d wtime %d byoyomi %d" % (args.btime, args.btime, args.byoyomi))
        bm = e.wait_token("bestmove", args.move_timeout)
        if bm == "__dead__":
            raise RuntimeError("%s process died while thinking (ply %d)" % (e.name, ply))
        if bm is None:
            raise RuntimeError("%s: no bestmove within %ds at ply %d" % (e.name, args.move_timeout, ply))
        tok = bm.split()[1] if len(bm.split()) > 1 else ""
        # independent legality validation
        if tok not in ("resign", "win", "draw"):
            legal = shogi_check.legal_moves(pos)
            if tok not in legal:
                raise RuntimeError("%s sent illegal bestmove %r at ply %d (legal=%s)"
                                   % (e.name, tok, ply, sorted(legal)[:8]))
        if tok in ("resign", "win", "draw"):
            if tok == "draw":
                return "draw", "declared", moves, False
            winner = e.name if tok == "win" else ("B" if e.name == "A" else "A")
            return winner, tok, moves, False
        moves.append(tok)
        # repetition check (4-fold of the exact position => sennichite draw)
        pos.apply(tok)
        key = position_key(pos)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] >= 4:
            return "draw", "repetition", moves, True
    return "draw", "ply-limit", moves, False


def compute_stats(w, d, l, elo0, elo1):
    """(score, elo, ci95, llr) from W/D/L, side-A viewpoint."""
    n = w + d + l
    if n == 0:
        return 0.0, 0.0, 0.0, 0.0
    score = (w + 0.5 * d) / n
    # Wald interval on the mean score, mapped through the logistic scale:
    # X in {1, 0.5, 0}: Var(X) = E[X^2] - E[X]^2
    var = (w + 0.25 * d) / n - score ** 2
    se = math.sqrt(max(var, 0.0) / n)
    score_c = min(max(score, 1e-4), 1 - 1e-4)
    elo = 400.0 * math.log10(score_c / (1 - score_c))
    lo_s = min(max(score - 1.96 * se, 1e-4), 1 - 1e-4)
    hi_s = min(max(score + 1.96 * se, 1e-4), 1 - 1e-4)
    elo_lo = 400.0 * math.log10(lo_s / (1 - lo_s))
    elo_hi = 400.0 * math.log10(hi_s / (1 - hi_s))
    ci = (elo_hi - elo_lo) / 2
    # SPRT LLR (decisive-game model, yane-sprt style)
    s0 = 1.0 / (1.0 + 10.0 ** (-elo0 / 400.0))
    s1 = 1.0 / (1.0 + 10.0 ** (-elo1 / 400.0))
    llr = 0.0
    if w:
        llr += w * math.log(s1 / s0)
    if l:
        llr += l * math.log((1 - s1) / (1 - s0))
    return score, elo, ci, llr


def main():
    global args
    ap = argparse.ArgumentParser(description="VIVIO SPS A/B self-play match")
    ap.add_argument("--a-exe", required=True)
    ap.add_argument("--a-dir", required=True, help="working dir for engine A (book/eval location)")
    ap.add_argument("--b-exe", required=True)
    ap.add_argument("--b-dir", required=True)
    ap.add_argument("--games", type=int, default=20)
    ap.add_argument("--btime", type=int, default=1000, help="per-move budget ms")
    ap.add_argument("--byoyomi", type=int, default=200, help="byoyomi ms")
    ap.add_argument("--max-plies", type=int, default=160)
    ap.add_argument("--threads", default="1")
    ap.add_argument("--elo0", type=float, default=0.0)
    ap.add_argument("--elo1", type=float, default=3.0)
    ap.add_argument("--alpha", type=float, default=0.05)
    ap.add_argument("--beta", type=float, default=0.05)
    ap.add_argument("--openings", default="", help="optional file: one 'sfen ...' position per line")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--report", default="", help="write JSON summary here")
    args = ap.parse_args()
    args.move_timeout = max(60, (args.btime + args.byoyomi) * 2 // 1000 + 30)
    random.seed(args.seed)

    openings = []
    if args.openings:
        with open(args.openings, encoding="utf-8") as f:
            for l in f:
                l = l.strip()
                if not l or l.startswith("#"):
                    continue
                openings.append(l.split("sfen ", 1)[-1])   # allow optional "sfen " prefix
        print("loaded %d opening positions" % len(openings))

    ea = Eng(args.a_exe, args.a_dir, "A", args.threads)
    eb = Eng(args.b_exe, args.b_dir, "B", args.threads)
    for e in (ea, eb):
        e.start()
    time.sleep(1.0)
    for e in (ea, eb):
        setup(e)
    print("=== SPS: A=%s vs B=%s (%d games, %dms+%dms) ==="
          % (ea.exe, eb.exe, args.games, args.btime, args.byoyomi))

    results = []   # (winner, reason, n_moves)
    stop = False
    lb = math.log(args.beta / (1 - args.alpha))
    ub = math.log((1 - args.beta) / args.alpha)
    for g in range(1, args.games + 1):
        # alternate colors: odd game -> A black
        eng_black, eng_white = (ea, eb) if g % 2 == 1 else (eb, ea)
        try:
            winner, reason, moves, rep = play_game(eng_black, eng_white, openings)
        except RuntimeError as ex:
            print("!!! game %d aborted: %s" % (g, ex))
            for e in (ea, eb):
                for line in e.err[-10:]:
                    print("   stderr: " + line)
            stop = True
            break
        results.append((winner, reason, len(moves)))
        print("  moves: " + " ".join(moves))
        w = sum(1 for r in results if r[0] == "A")
        d = sum(1 for r in results if r[0] == "draw")
        l = len(results) - w - d
        score, elo, ci, llr = compute_stats(w, d, l, args.elo0, args.elo1)
        verdict = "keep playing"
        if llr >= ub:
            verdict = "H1 accepted (>= %g elo): STOP" % args.elo1
        elif llr <= lb:
            verdict = "H0 accepted (< %g elo gain): STOP" % args.elo1
        print("game %2d: winner=%s (%s, %d plies)%s | W/D/L=%d/%d/%d "
              "score=%.3f elo=%+6.1f +-%4.1f LLR=%+6.2f [%.2f,%.2f] %s"
              % (g, winner, reason, len(moves), " REP" if rep else "",
                 w, d, l, score, elo, ci, llr, lb, ub, verdict))
        # gameover handshake, like ShogiHome (per-engine result token)
        for e in (ea, eb):
            e.send("gameover " + ("draw" if winner == "draw"
                                  else ("win" if e.name == winner else "loss")))
        time.sleep(0.3)
        for e in (ea, eb):
            setup(e)
        if verdict != "keep playing":
            stop = True
            break
    w = sum(1 for r in results if r[0] == "A")
    d = sum(1 for r in results if r[0] == "draw")
    l = len(results) - w - d
    score, elo, ci, llr = compute_stats(w, d, l, args.elo0, args.elo1)
    print("=== summary: %d games, W/D/L (A) = %d/%d/%d, score %.3f, elo %+.1f +-%.1f, LLR %+.2f ==="
          % (len(results), w, d, l, score, elo, ci, llr))
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump({"games": len(results), "W": w, "D": d, "L": l,
                       "score": score, "elo": elo, "ci95": ci, "llr": llr,
                       "detail": results}, f, ensure_ascii=False, indent=1)
        print("report written to " + args.report)
    for e in (ea, eb):
        e.kill()


if __name__ == "__main__":
    main()
