#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Validate every opening SFEN against the real engine.

For each line: send "position sfen X" + "go depth 1" to VIVIO and check the
returned bestmove against shogi_check's independent legal-move set.  Drops
any position the engine fails on (parse error, crash, illegal move) and
rewrites the pool file.  Run before a long high-TC SPS so that no game ever
aborts on a bad opening.

Usage:
  python tools/validate_openings.py --pool tools/openings_wdoor600.txt \
      --exe bin/VIVIO.exe --dir bin
"""
import os, sys, argparse, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shogi_check as sc  # noqa: E402
from sps_match import Eng  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--pool', required=True)
    ap.add_argument('--exe', default='bin\\VIVIO.exe')
    ap.add_argument('--dir', default='bin')
    ap.add_argument('--movetime', type=int, default=20)
    args = ap.parse_args()

    sfens = []
    with open(args.pool, encoding='utf-8') as f:
        for l in f:
            l = l.strip()
            if l and not l.startswith('#'):
                sfens.append(l.split('sfen ', 1)[-1])
    print('pool: %d openings' % len(sfens))

    eng = Eng(os.path.abspath(args.exe), os.path.abspath(args.dir), 'V', 1)
    eng.start()
    time.sleep(1.0)
    eng.send('setoption name OwnBook value false')
    eng.send('isready')
    eng.wait_token('readyok', 30)

    ok, bad = [], []
    t0 = time.time()
    for i, sf in enumerate(sfens):
        try:
            base = sc.Pos.from_sfen(sf)
            legal = set(sc.legal_moves(base))
            eng.send('position sfen ' + sf)
            eng.send('go depth 1')
            bm_line = eng.wait_token('bestmove', 60)
            tok = (bm_line.split()[1]
                   if bm_line and len(bm_line.split()) > 1 else '')
            if tok in legal:
                ok.append(sf)
            else:
                bad.append((sf, bm_line))
        except Exception as e:
            bad.append((sf, 'exception: %s' % e))
            # restart the engine to be safe
            try:
                eng.stop()
            except Exception:
                pass
            eng = Eng(os.path.abspath(args.exe), os.path.abspath(args.dir),
                      'V', 1)
            eng.start()
            time.sleep(1.0)
            eng.send('setoption name OwnBook value false')
            eng.send('isready')
            eng.wait_token('readyok', 30)
        if (i + 1) % 100 == 0:
            print('validated %d/%d (%.0fs), bad %d'
                  % (i + 1, len(sfens), time.time() - t0, len(bad)), flush=True)

    print('valid: %d, bad: %d (%.0fs)' % (len(ok), len(bad), time.time() - t0))
    for sf, why in bad[:10]:
        print('  BAD %s: %s' % (sf[:70], why))
    if bad:
        bak = args.pool + '.bak'
        with open(bak, 'w', encoding='utf-8') as f:
            f.write('\n'.join(sfens) + '\n')
        print('original kept as %s' % bak)
        with open(args.pool, 'w', encoding='utf-8') as f:
            f.write('# %d validated openings\n' % len(ok))
            for sf in ok:
                f.write('sfen ' + sf + '\n')
        print('rewritten: %s' % args.pool)
    else:
        print('all openings valid, pool unchanged')


if __name__ == '__main__':
    main()
