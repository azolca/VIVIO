#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate a large opening pool for high-game-count SPS matches.

Samples games from the (R>=4100) dataset dirs, replays the first --plies
moves with shogi_check.Pos (the same rules module sps_match uses for
legality checking), dedupes the resulting positions and writes them as one
"sfen ..." per line (sps_match --openings format).

Self-tests: serializing the startpos reproduces the canonical SFEN, and
every emitted line round-trips through Pos.from_sfen.

Usage:
  python tools/gen_openings.py --out tools/openings_wdoor600.txt \
      --count 600 --plies 12
"""
import os, sys, glob, json, random, argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shogi_check as sc  # noqa: E402

HAND_ORDER = "RBGSNLP"          # Apery-style SFEN hand order (upper = sente)

CANON_STARTPOS = ("lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/"
                  "LNSGKGSNL b - 1")


def piece_str(owner, kind, prom):
    return ('+' if prom else '') + (kind if owner == 0 else kind.lower())


def to_sfen(pos):
    b, hand, side = pos.b, pos.hand, pos.side
    rows = []
    for d in range(9):                      # dan 1..9, top-down (b[dan-1])
        row, empties = [], 0
        for f in range(9, 0, -1):           # file 9 -> 1, leftmost = file 9
            p = b[d][f - 1]
            if p is None:
                empties += 1
                continue
            if empties:
                row.append(str(empties))
                empties = 0
            owner, kind, prom = p
            row.append(piece_str(owner, kind, prom))
        if empties:
            row.append(str(empties))
        rows.append(''.join(row))
    sf = '/'.join(rows)
    sf += ' b' if side == 0 else ' w'
    hh = ''
    for owner in (0, 1):
        for k in HAND_ORDER:
            n = hand[owner][k]
            if n:
                hh += (str(n) if n > 1 else '') + (k if owner == 0 else k.lower())
    sf += ' ' + (hh if hh else '-')
    return sf + ' 1'


def pos_key(pos):
    return (tuple(str(p) for row in pos.b for p in row if p),
            tuple(sorted(pos.hand[0].items())),
            tuple(sorted(pos.hand[1].items())), pos.side)


def load_games(dirs, rng, per_dir, plies):
    out = []
    for d in dirs:
        files = sorted(glob.glob(os.path.join(d, '*.jsonl')))
        rng.shuffle(files)
        take = []
        for fn in files:
            with open(fn, encoding='utf-8') as f:
                for line in f:
                    mv = json.loads(line)['moves']
                    if len(mv) >= plies:
                        take.append(mv)
                    if len(take) >= per_dir:
                        break
            if len(take) >= per_dir:
                break
        print('  %s: sampled %d games' % (os.path.basename(d), len(take)))
        out.extend(take)
    rng.shuffle(out)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='tools/openings_wdoor600.txt')
    ap.add_argument('--count', type=int, default=600)
    ap.add_argument('--plies', type=int, default=12)
    ap.add_argument('--per-dir', type=int, default=2500,
                    help='games sampled per dataset dir')
    ap.add_argument('--seed', type=int, default=42)
    args = ap.parse_args()

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    os.chdir(ROOT)
    rng = random.Random(args.seed)

    # self-test 1: startpos serialization
    assert to_sfen(sc.Pos()) == CANON_STARTPOS, to_sfen(sc.Pos())
    # self-test 2: canonical SFEN parses back into an identical state
    p = sc.Pos.from_sfen(CANON_STARTPOS)
    assert to_sfen(p) == CANON_STARTPOS

    games = load_games(['learn\\dataset_wdoor', 'learn\\dataset_wdoor2324',
                        'learn\\dataset_wdoor2022'], rng,
                       args.per_dir, args.plies)
    print('sampled %d games total' % len(games))

    seen, out, bad = set(), [], 0
    for mv in games:
        pos = sc.Pos()
        try:
            for m in mv[:args.plies]:
                pos.apply(m)
        except Exception:
            bad += 1
            continue
        sf = to_sfen(pos)
        if to_sfen(sc.Pos.from_sfen(sf)) != sf:   # round-trip guard
            bad += 1
            continue
        k = pos_key(pos)
        if k in seen:
            continue
        seen.add(k)
        out.append(sf)
        if len(out) >= args.count:
            break
    print('unique openings: %d (skipped %d broken games)'
          % (len(out), bad))

    with open(args.out, 'w', encoding='utf-8') as f:
        f.write('# %d opening positions after %d plies, sampled from '
                'dataset_wdoor{,2324,2022} (R>=4100), seed %d\n'
                % (len(out), args.plies, args.seed))
        for sf in out:
            f.write('sfen ' + sf + '\n')
    print('written: %s' % args.out)


if __name__ == '__main__':
    main()
