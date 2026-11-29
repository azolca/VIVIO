#!/usr/bin/env python3
"""Stratified sample of games from dataset dirs into one jsonl file.

Used to build a reduced dataset for the high-cost teacher run (movetime
1000 ms).  Copies jsonl lines verbatim; order (file, line) is preserved so
extract/teacher shard assignment stays deterministic.

Usage:
  python tools/sample_games.py --dirs learn\\dataset_wdoor,learn\\dataset_wdoor2324,learn\\dataset_wdoor2022 \
      --per-dir 4000 --seed 7 --out learn\\dataset_wdoor_q\\games.jsonl
"""
import os, sys, glob, json, random, argparse


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dirs', required=True)
    ap.add_argument('--per-dir', type=int, default=4000)
    ap.add_argument('--seed', type=int, default=7)
    ap.add_argument('--out', required=True)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    total, taken = 0, 0
    with open(args.out, 'w', encoding='utf-8', newline='\n') as fo:
        for d in args.dirs.split(','):
            files = sorted(glob.glob(os.path.join(d, '*.jsonl')))
            # reservoir-free: random sample of (file, offset) pairs
            pool = []
            for fn in files:
                with open(fn, encoding='utf-8') as f:
                    for ln in f:
                        if ln.strip():
                            pool.append((fn, ln))
            rng.shuffle(pool)
            take = pool[:args.per_dir]
            print('%s: %d games, sampled %d' % (os.path.basename(d),
                                                len(pool), len(take)))
            for fn, ln in take:
                fo.write(ln)
            total += len(pool)
            taken += len(take)
    print('total %d games in pool, wrote %d -> %s'
          % (total, taken, args.out))


if __name__ == '__main__':
    main()
