#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Assemble a directory for SPS testing of a learned eval (PLAN.md 4.5-4.6).

Copies the engine binary and book/name files next to the newly exported
*_synthesized.bin files so that tools/sps_match.py can be pointed at the
directory with --b-dir.

Usage:
  python tools/make_eval_dir.py --engine-dir bin --eval-dir learn/eval_out
"""
import argparse, os, shutil, sys

FILES = ['VIVIO.exe', 'VIVIO.name', 'book_40.jsk']


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--engine-dir', default='bin')
    ap.add_argument('--eval-dir', required=True)
    args = ap.parse_args()

    if not os.path.isdir(args.eval_dir):
        sys.exit('[make_eval_dir] no such dir: %s (run export_bins.py first)' % args.eval_dir)
    for f in FILES:
        src = os.path.join(args.engine_dir, f)
        if not os.path.exists(src):
            print('[make_eval_dir] skip (not found): %s' % src)
            continue
        dst = os.path.join(args.eval_dir, f)
        shutil.copy2(src, dst)
        print('[make_eval_dir] copied %s -> %s' % (src, dst))
    bins = [f for f in os.listdir(args.eval_dir) if f.endswith('_synthesized.bin')]
    print('[make_eval_dir] eval dir now contains: %s' % ', '.join(sorted(bins)))
    print('[make_eval_dir] next: run tools/sps_match.py with --b-dir %s' % args.eval_dir)


if __name__ == '__main__':
    main()
