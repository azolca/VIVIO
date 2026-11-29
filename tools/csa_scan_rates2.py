#!/usr/bin/env python3
"""csa_scan_rates generalized: scan CSA headers of arbitrary wdoor year dirs.

Same record format as csa_scan_rates.py:
  {"file", "pB", "pW", "rB", "rW"}
Usage:
  python tools/csa_scan_rates2.py --dirs wdoor2020,wdoor2021,wdoor2022 \
      --out learn/csa_index_2022.jsonl
"""
import os, re, json, sys, time, argparse
from multiprocessing import Pool

RE_NB  = re.compile(r'^N\+(.+)$', re.M)
RE_NW  = re.compile(r'^N-(.+)$', re.M)
RE_RB  = re.compile(r"^'black_rate:([^:]+):([\d.]+)$", re.M)
RE_RW  = re.compile(r"^'white_rate:([^:]+):([\d.]+)$", re.M)

def scan(path):
    try:
        with open(path, 'rb') as fh:
            head = fh.read(2600).decode('cp932', 'replace')
    except OSError:
        return None
    nb, nw = RE_NB.search(head), RE_NW.search(head)
    rb, rw = RE_RB.search(head), RE_RW.search(head)
    if not (nb and nw):
        return None
    return {'file': path.replace('\\', '/'),
            'pB': nb.group(1).strip(), 'pW': nw.group(1).strip(),
            'rB': float(rb.group(2)) if rb else None,
            'rW': float(rw.group(2)) if rw else None}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dirs', required=True, help='comma separated')
    ap.add_argument('--out', required=True)
    ap.add_argument('--procs', type=int, default=48)
    args = ap.parse_args()

    dirs = [d.strip() for d in args.dirs.split(',') if d.strip()]
    files = []
    for d in dirs:
        for root, dnames, fnames in os.walk(d):
            base = os.path.basename(root).lower()
            if base in ('player', 'prating', 'prating14'):
                dnames[:] = []  # skip site-snapshot dirs
                continue
            for fn in fnames:
                if fn.endswith('.csa'):
                    files.append(os.path.join(root, fn))
    print('csa files: %d' % len(files), flush=True)

    t0 = time.time()
    recs = []
    with Pool(args.procs) as pool:
        for i, r in enumerate(pool.imap_unordered(scan, files, chunksize=256)):
            if r:
                recs.append(r)
            if (i + 1) % 50000 == 0:
                print('scanned %d/%d (%.1f min)' % (i + 1, len(files),
                      (time.time() - t0) / 60), flush=True)
    print('parsed headers: %d (%.1f min)' % (len(recs), (time.time()-t0)/60))

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, 'w', encoding='utf-8') as fh:
        for r in recs:
            fh.write(json.dumps(r, ensure_ascii=False) + '\n')
    print('index written: %s' % args.out)

    n_no_rate = sum(1 for r in recs if r['rB'] is None or r['rW'] is None)
    print('games missing a rate: %d' % n_no_rate)
    for thr in (3900, 4100, 4200, 4300, 4500):
        keep = [r for r in recs
                if r['rB'] is not None and r['rW'] is not None
                and r['rB'] >= thr and r['rW'] >= thr]
        print('both rates >= %d : %6d games (%.1f%%)'
              % (thr, len(keep), 100*len(keep)/len(recs)))

if __name__ == '__main__':
    main()
