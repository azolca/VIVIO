#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VIVIO self-play data collector for evaluation-parameter learning (proposal 8).

Plays N games of VIVIO vs itself (same binary both sides, colors alternating),
in W parallel worker processes, and writes one JSONL line per game:

    {"base": "startpos" | "sfen <sfen>", "moves": ["7g7f", ...], "r": 0|0.5|1}

r = 1 if BLACK (sente) won, 0 if WHITE won, 0.5 for a draw.

The USI flow (setup / position+go / gameover handshake) mirrors
tools/sps_match.py; every bestmove is validated with tools/shogi_check.py
unless --no-validate is given.

Usage:
  python sps_collect.py --exe ../bin/VIVIO.exe --dir ../bin
                        --games 1000 --workers 8 --threads 2
                        --btime 250 --byoyomi 100 --max-plies 200
                        --openings openings_bench16.txt --seed 1
                        --outdir ../learn/data
"""
import argparse, json, os, random, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import shogi_check
from sps_match import Eng


class Cfg:
    """Per-process config (workers run as child processes with their own Cfg)."""
    exe = ""
    cdir = ""
    games = 0
    workers = 1
    threads = "1"
    btime = 250
    byoyomi = 100
    max_plies = 200
    openings = ""
    seed = 1
    outdir = "."
    validate = True
    worker_id = 0


CFG = Cfg()


def load_openings(path):
    out = []
    if path:
        with open(path, encoding="utf-8") as f:
            for l in f:
                l = l.strip()
                if not l or l.startswith("#"):
                    continue
                out.append(l.split("sfen ", 1)[-1])
    return out


def setup_eng(e, cfg):
    e.send("setoption name OwnBook value true")
    e.send("setoption name RandomBookSelect value true")
    e.send("setoption name ByoyomiMargin value %d" % cfg.byoyomi)
    e.send("setoption name Threads value %s" % cfg.threads)
    e.send("isready")
    r = e.wait_token("readyok", 60)
    if r in (None, "__dead__"):
        raise RuntimeError("%s: no readyok (r=%r)" % (e.name, r))
    e.send("usinewgame")


def restart_and_setup(ea, eb, cfg, attempts=3):
    """(Re)start both engines and set them up. Returns True on success.
    Tries `attempts` times so that a transient engine-startup failure
    (e.g. 'no readyok') no longer kills the whole worker process."""
    for k in range(attempts):
        try:
            for e in (ea, eb):
                e.kill()
            for e in (ea, eb):
                e.start()
            time.sleep(1.0 + 2.0 * k)
            for e in (ea, eb):
                setup_eng(e, cfg)
            return True
        except RuntimeError as ex:
            print("[w%d] setup attempt %d/%d failed: %s"
                  % (cfg.worker_id, k + 1, attempts, ex), flush=True)
    return False


def position_key(pos):
    cells = tuple(None if c is None else (c[0], c[1], c[2]) for row in pos.b for c in row)
    hands = tuple(tuple(h[k] for k in "PLNSGBR") for h in pos.hand)
    return (cells, hands, pos.side)


def play_one(eb, ew, openings, cfg, move_timeout):
    """Play one game.
    Returns (base_str, winner_color in {'B','W','draw'}, reason, moves) where
    base_str is 'startpos' or 'sfen <sfen>' (without the 'position ' prefix)."""
    moves = []
    seen = {}
    if openings:
        sfen = openings[random.randrange(len(openings))]
        base = "position sfen " + sfen
        base_str = "sfen " + sfen
        start = shogi_check.Pos.from_sfen(sfen)
    else:
        base = "position startpos"
        base_str = "startpos"
        start = shogi_check.Pos()
    for ply in range(cfg.max_plies):
        e = eb if ply % 2 == 0 else ew
        if not e.alive():
            raise RuntimeError("%s process died at ply %d" % (e.name, ply))
        e.send(base + ("" if not moves else " moves " + " ".join(moves)))
        e.send("go btime %d wtime %d byoyomi %d" % (cfg.btime, cfg.btime, cfg.byoyomi))
        bm = e.wait_token("bestmove", move_timeout)
        if bm == "__dead__":
            raise RuntimeError("%s process died while thinking (ply %d)" % (e.name, ply))
        if bm is None:
            raise RuntimeError("%s: no bestmove within %ds at ply %d" % (e.name, move_timeout, ply))
        tok = bm.split()[1] if len(bm.split()) > 1 else ""
        pos = start.clone()
        for m in moves:
            pos.apply(m)
        if tok in ("resign", "win", "draw"):
            if tok == "draw":
                return base_str, "draw", "declared", moves
            # 'win' = the mover declares the mate win; 'resign' = the opponent wins
            wcolor = "B" if e is eb else "W"
            if tok == "resign":
                wcolor = "W" if wcolor == "B" else "B"
            return base_str, wcolor, tok, moves
        if cfg.validate:
            legal = shogi_check.legal_moves(pos)
            if tok not in legal:
                raise RuntimeError("%s sent illegal bestmove %r at ply %d (legal=%s)"
                                   % (e.name, tok, ply, sorted(legal)[:8]))
        moves.append(tok)
        pos.apply(tok)
        key = position_key(pos)
        seen[key] = seen.get(key, 0) + 1
        if seen[key] >= 4:
            return base_str, "draw", "repetition", moves
    return base_str, "draw", "ply-limit", moves


def worker_main():
    random.seed(CFG.seed * 100003 + CFG.worker_id)
    openings = load_openings(CFG.openings)
    os.makedirs(CFG.outdir, exist_ok=True)
    part = os.path.join(CFG.outdir, "collect_part_%d.jsonl" % CFG.worker_id)
    done = 0
    if os.path.exists(part):
        with open(part, encoding="utf-8") as f:
            done = sum(1 for _ in f)
    ea = Eng(CFG.exe, CFG.cdir, "A", CFG.threads)
    eb = Eng(CFG.exe, CFG.cdir, "B", CFG.threads)
    if not restart_and_setup(ea, eb, CFG):
        print("[w%d] giving up: engine setup failed" % CFG.worker_id, flush=True)
        return
    move_timeout = max(60, (CFG.btime + CFG.byoyomi) * 2 // 1000 + 30)
    n_ok, n_err = 0, 0
    t_loop0 = time.time()
    with open(part, "a", encoding="utf-8") as out:
        for g in range(done, CFG.games):
            eblack, ewhite = (ea, eb) if g % 2 == 0 else (eb, ea)
            try:
                base_str, winner, reason, moves = play_one(eblack, ewhite, openings, CFG, move_timeout)
            except RuntimeError as ex:
                print("[w%d] game %d aborted: %s" % (CFG.worker_id, g, ex), flush=True)
                n_err += 1
                # restart engines for the next game; give up the worker on repeated failure
                if not restart_and_setup(ea, eb, CFG):
                    print("[w%d] stopping: engine restart failed"
                          % CFG.worker_id, flush=True)
                    break
                continue
            r = 0.5 if winner == "draw" else (1.0 if winner == "B" else 0.0)
            rec = {"base": base_str, "moves": moves, "r": r}
            out.write(json.dumps(rec, ensure_ascii=False) + "\n")
            out.flush()
            n_ok += 1
            if n_ok % 10 == 0:
                dt = time.time() - t_loop0
                print("[w%d] %d/%d games ok (%.0f g/h this worker, %d aborted)"
                      % (CFG.worker_id, done + n_ok, CFG.games,
                         3600.0 * n_ok / max(dt, 1.0), n_err), flush=True)
            for e in (ea, eb):
                is_winner = (winner != "draw") and ((e is eblack) == (winner == "B"))
                e.send("gameover " + ("draw" if winner == "draw"
                                      else ("win" if is_winner else "loss")))
            time.sleep(0.2)
            if not restart_and_setup(ea, eb, CFG):
                print("[w%d] stopping: engine restart failed" % CFG.worker_id, flush=True)
                break
    for e in (ea, eb):
        e.kill()
    print("[w%d] finished: %d games ok, %d aborted -> %s" % (CFG.worker_id, n_ok, n_err, part))


def main():
    ap = argparse.ArgumentParser(description="VIVIO self-play data collector")
    ap.add_argument("--exe", required=True)
    ap.add_argument("--dir", required=True, help="engine working dir (book/eval)")
    ap.add_argument("--games", type=int, default=100, help="games per worker")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--threads", default="2", help="engine threads per side")
    ap.add_argument("--btime", type=int, default=250)
    ap.add_argument("--byoyomi", type=int, default=100)
    ap.add_argument("--max-plies", type=int, default=200)
    ap.add_argument("--openings", default="")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--outdir", default=".")
    ap.add_argument("--no-validate", action="store_true")
    ap.add_argument("--worker", type=int, default=-1,
                    help="internal: run only this worker id in-process")
    args = ap.parse_args()

    CFG.exe = args.exe
    CFG.cdir = args.dir
    CFG.games = args.games
    CFG.threads = args.threads
    CFG.btime = args.btime
    CFG.byoyomi = args.byoyomi
    CFG.max_plies = args.max_plies
    CFG.openings = args.openings
    CFG.seed = args.seed
    CFG.outdir = args.outdir
    CFG.validate = not args.no_validate

    if args.worker >= 0:
        CFG.worker_id = args.worker
        worker_main()
        return

    os.makedirs(CFG.outdir, exist_ok=True)
    t0 = time.time()
    procs = []
    for w in range(args.workers):
        cmd = [sys.executable, os.path.abspath(__file__),
               "--exe", args.exe, "--dir", args.dir,
               "--games", str(args.games), "--threads", args.threads,
               "--btime", str(args.btime), "--byoyomi", str(args.byoyomi),
               "--max-plies", str(args.max_plies),
               "--seed", str(args.seed), "--outdir", args.outdir,
               "--worker", str(w)]
        if args.openings:
            cmd += ["--openings", args.openings]
        if args.no_validate:
            cmd += ["--no-validate"]
        procs.append(subprocess.Popen(cmd))
        time.sleep(0.5)
    rc = 0
    for p in procs:
        rc |= p.wait()
    total = 0
    for w in range(args.workers):
        part = os.path.join(CFG.outdir, "collect_part_%d.jsonl" % w)
        if os.path.exists(part):
            with open(part, encoding="utf-8") as f:
                total += sum(1 for _ in f)
    print("=== collect done: %d games in %d part files, %.1f min, child rc=%d ==="
          % (total, args.workers, (time.time() - t0) / 60.0, rc))


if __name__ == "__main__":
    main()
