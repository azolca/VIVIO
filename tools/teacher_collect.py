#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plan B teacher collection.

Replays every game of a dataset (jsonl) through VIVIO via UCI, searches each
position for --movetime ms, and records the search score as a per-position
"teacher" value.  Output shards mirror the corpus shards one record at a
time (i32, black-relative scoreBoard units = FV * 32), so train_gpu.py can
join them by index.

Record order contract (must match src/extract_main.cpp):
  - games   : sorted(dataset_dir + "/*.jsonl"), file order, line order
  - worker  : game index g belongs to worker g % nshards
  - split   : g % split == 0  -> valid shard, else train shard
  - records : one per position, initial position + after every move
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sps_match import Eng  # noqa: E402

FV_SCALE = 32
MATE_CLAMP = 10000          # FV units; also used for "mate" scores
SCORE_RE = re.compile(r'score (cp|mate) (-?\d+)')

REC_DTYPE = np.dtype([
    ('bk', 'u1'), ('wk', 'u1'), ('stm', 'u1'), ('rus', 'u1'),
    ('nl', 'u1'), ('pad', '3u1'),
    ('list0', '<u2', (38,)), ('list1', '<u2', (38,)),
    ('sb', '<i4'), ('mat', '<i4')])


class TeacherDeath(Exception):
    pass


class TeacherNoScore(Exception):
    pass


def log(msg):
    with open('learn\\teacher_collect.log', 'a', encoding='utf-8') as f:
        f.write(time.strftime('[%m-%d %H:%M:%S] ') + msg + '\n')


def load_games(d):
    files = sorted(glob.glob(os.path.join(d, '*.jsonl')))
    games = []
    for fn in files:
        with open(fn, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                g = json.loads(line)
                games.append((g.get('base', 'startpos'), g['moves']))
    return games


def setup(e):
    e.send('setoption name OwnBook value false')
    e.send('setoption name Threads value %d' % e.threads)
    e.send('isready')
    r = e.wait_token('readyok', 60)
    if r in (None, '__dead__'):
        raise RuntimeError('%s: no readyok (r=%r)' % (e.name, r))
    e.send('usinewgame')


def teacher_for_search(e, base, moves, movetime):
    """Search current position; return teacher score in FV (stm-relative)."""
    pv = 'position ' + base + ('' if not moves else ' moves ' + ' '.join(moves))
    n0 = len(e.out)
    e.send(pv)
    e.send('go movetime %d' % movetime)
    timeout = max(60, movetime * 4 // 1000 + 30)
    bm = e.wait_token('bestmove', timeout)
    if bm in (None, '__dead__') or not e.alive():
        raise TeacherDeath('%s: bestmove %s (ply %d); tail=%r'
                           % (e.name, bm, len(moves), e.out[-8:]))
    tok = bm.split()[1] if len(bm.split()) > 1 else ''
    if tok == 'win':
        return MATE_CLAMP          # mover declares the win: stm-relative +
    if tok == 'resign':
        return -MATE_CLAMP         # mover resigns: stm-relative -
    if tok == 'draw':
        return 0
    score = None
    for line in e.out[n0:]:
        m = SCORE_RE.search(line)
        if m:
            kind, v = m.group(1), int(m.group(2))
            if kind == 'mate' or abs(v) > MATE_CLAMP:
                v = MATE_CLAMP if (v > 0 or kind == 'mate') and v >= 0 else -MATE_CLAMP
            score = v
    if score is None:
        tail = [l for l in e.out[n0:] if l.startswith(('info', 'bestmove'))]
        raise TeacherNoScore('%s: no score (ply %d); tail=%r'
                             % (e.name, len(moves), tail[-6:]))
    return score


def worker_process(args, games):
    import numpy as np
    out_dir = args.out
    os.makedirs(out_dir, exist_ok=True)
    e = Eng(args.exe, args.dir, 'T%d' % args.worker, args.threads)
    e.start()
    time.sleep(1.0)
    setup(e)

    corpus_mm = {}

    def corpus_sb(key, idx):
        mm = corpus_mm.get(key)
        if mm is None:
            path = os.path.join(args.corpus, '%s_w%02d.bin' % key)
            mm = np.memmap(path, dtype=REC_DTYPE, mode='r')
            corpus_mm[key] = mm
        return int(mm[idx]['sb'])

    def restart_engine():
        e.kill()
        e.start()
        time.sleep(1.0)
        setup(e)

    movetime = args.movetime
    t0 = time.time()
    buf = {}                      # shard key -> list of i32
    n_fallback = 0
    for g in range(args.worker, len(games), args.nshards):
        base, moves = games[g]
        if base == 'startpos':
            base = 'sfen lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL b - 1'
        elif base.startswith('sfen '):
            pass
        else:
            base = 'sfen ' + base
        stm_black = base.split()[2].lower().startswith('b')
        kind = 'valid' if g % args.split == 0 else 'train'
        shard = (kind, g % args.nshards)
        lst = buf.setdefault(shard, [])
        played = []
        for ply in range(len(moves) + 1):
            cp = None
            for attempt in range(2):
                try:
                    cp = teacher_for_search(e, base, played, movetime)
                    break
                except TeacherDeath:
                    log('w%d: engine died at game %d ply %d; restarting (attempt %d)'
                        % (args.worker, g, ply, attempt + 1))
                    restart_engine()
                except TeacherNoScore:
                    log('w%d: no score at game %d ply %d (attempt %d)'
                        % (args.worker, g, ply, attempt + 1))
            if cp is None:
                # two consecutive failures: fall back to the stored static
                # eval of this record (zero residual, keeps alignment)
                tsb = corpus_sb(shard, len(lst))
                n_fallback += 1
            else:
                tsb = (cp if stm_black else -cp) * FV_SCALE
            lst.append(tsb)
            if ply < len(moves):
                played.append(moves[ply])
                stm_black = not stm_black
        if g % 50 == 0:
            log('w%d: game %d/%d done (%.0fs)'
                % (args.worker, g, len(games), time.time() - t0))
    # write shards
    nrec = 0
    for (kind, w), lst in sorted(buf.items()):
        path = os.path.join(out_dir, '%s_w%02d.bin' % (kind, w))
        with open(path, 'wb') as f:
            f.write(b''.join(v.to_bytes(4, 'little', signed=True) for v in lst))
        nrec += len(lst)
    e.kill()
    log('worker %d: wrote %d teacher values, %d fallbacks (%.0fs)'
        % (args.worker, nrec, n_fallback, time.time() - t0))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--exe', default='bin\\VIVIO.exe')
    ap.add_argument('--dir', default='bin')
    ap.add_argument('--dataset', default='learn\\dataset1000')
    ap.add_argument('--out', default='learn\\teacher1000')
    ap.add_argument('--corpus', default='learn\\corpus1000')
    ap.add_argument('--threads', type=int, default=2)
    ap.add_argument('--movetime', type=int, default=300)
    ap.add_argument('--nshards', type=int, default=32)
    ap.add_argument('--split', type=int, default=10)
    ap.add_argument('--worker', type=int, default=-1,
                    help='run only this worker (internal)')
    ap.add_argument('--max-games', type=int, default=0,
                    help='limit number of games (smoke test)')
    args = ap.parse_args()
    args.exe = os.path.abspath(args.exe)
    args.dir = os.path.abspath(args.dir)
    os.makedirs('learn', exist_ok=True)
    # hard thread budget: engines x threads must stay within 84 threads
    if args.nshards * args.threads > 84:
        args.nshards = 84 // max(1, args.threads)
        log('thread budget: reduced workers to %d (84 / %d threads)'
            % (args.nshards, args.threads))

    games = load_games(args.dataset)
    if args.max_games:
        games = games[:args.max_games]
    if args.worker >= 0:
        worker_process(args, games)
        return

    total = sum(len(m) + 1 for _, m in games)
    log('teacher collection: %d games, %d positions, movetime=%dms, %d workers'
        % (len(games), total, args.movetime, args.nshards))

    if os.path.exists(os.path.join(args.out, 'meta.json')):
        log('teacher1000 already complete; skipping')
        return

    procs = []
    for w in range(args.nshards):
        procs.append(subprocess.Popen(
            [sys.executable, os.path.abspath(__file__),
             '--exe', args.exe, '--dir', args.dir, '--dataset', args.dataset,
             '--out', args.out, '--corpus', args.corpus,
             '--threads', str(args.threads),
             '--movetime', str(args.movetime), '--nshards', str(args.nshards),
             '--split', str(args.split), '--worker', str(w),
             '--max-games', str(args.max_games)]))
    fails = 0
    for w, p in enumerate(procs):
        rc = p.wait()
        if rc != 0:
            log('worker %d failed rc=%d' % (w, rc))
            fails += 1
    if fails:
        log('FATAL: %d workers failed' % fails)
        sys.exit(1)

    # verify alignment against corpus shards
    bad = 0
    nrec = 0
    corpus_files = sorted(glob.glob(os.path.join(args.corpus, '*.bin')))
    smoke = args.max_games > 0
    for f in corpus_files:
        base = os.path.basename(f)
        tp = os.path.join(args.out, base)
        ncorpus = os.path.getsize(f) // 168
        if not os.path.exists(tp):
            # a corpus shard with no records needs no teacher file; in smoke
            # runs only a few games are collected, so most corpus shards have
            # no teacher counterpart (not an error either)
            if ncorpus == 0 or smoke:
                continue
            log('missing teacher shard %s' % base)
            bad += 1
            continue
        nteach = os.path.getsize(tp) // 4
        if ncorpus != nteach:
            log('MISMATCH %s: corpus %d vs teacher %d' % (base, ncorpus, nteach))
            bad += 1
        nrec += nteach
    log('teacher values written: %d (expected %d), shard mismatches: %d'
        % (nrec, total, bad))
    with open(os.path.join(args.out, 'meta.json'), 'w') as f:
        json.dump({'records': nrec, 'movetime': args.movetime,
                   'nshards': args.nshards, 'split': args.split,
                   'games': len(games)}, f, indent=1)
    if nrec != total:
        sys.exit(1)
    # shard-level off-by-N mismatches are non-fatal: load_corpus trims and
    # masks them (round-1 had +3 on w12/w31 from a replay quirk)


if __name__ == '__main__':
    main()
