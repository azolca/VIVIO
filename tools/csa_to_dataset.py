#!/usr/bin/env python3
"""Phase 0 step 2: convert filtered CSA games to the engine's JSONL dataset.

Input : learn/csa_index.jsonl  (from csa_scan_rates.py)
Output: learn/dataset_wdoor/games_NN.jsonl (--shards shards) + reject.log

Filter: both players' floodgate rates >= --threshold, standard startpos,
        >= --min-moves plies, dedupe (players+date+first 12 plies).
Moves are emitted in the NANOHA build's USI form (UCI::move):
  normal "7g7f" / promotion "7g7f+" / drop "P*3e".
Result r is black-relative: 1 = sente win, 0 = gote win, 0.5 = draw.
"""
import os, re, json, argparse, time, random
from multiprocessing import Pool

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IDX  = os.path.join(ROOT, 'learn', 'csa_index_2324.jsonl')
OUTD = os.path.join(ROOT, 'learn', 'dataset_wdoor2324')

import argparse

BASE = {'FU':0,'KY':1,'KE':2,'GI':3,'KI':4,'KA':5,'HI':6,'OU':7}  # unpromoted
PROM = {'TO':0,'NY':1,'NK':2,'NG':3,'UM':5,'RY':6}                 # promoted
ALLK = dict(BASE); ALLK.update(PROM)
USIP = {0:'P',1:'L',2:'N',3:'S',4:'G',5:'B',6:'R',7:'K'}
SQ   = lambda f, r: '%d%s' % (f, chr(ord('a') + r - 1))

MV = re.compile(r'^([+-])(\d)(\d)(\d)(\d)([A-Z]{2})$')

def replay(lines, txt):
    """-> (moves_usi, r) or (None, reason)"""
    plines, moves = [], []
    for ln in lines:
        if ln.startswith('P') and not ln.startswith("'"):
            plines.append(ln)
    # --- standard startpos board: index = (rank-1)*9 + (file-1), owner 1/2
    b   = [None] * 81
    hand = {1: [0]*8, 2: [0]*8}
    if len(plines) != 9:
        return None, 'startpos: %d P-lines' % len(plines)
    for ln in plines:
        m = re.match(r'^P([1-9])((?:[+*\-][0-9A-Z]{2}| \* ){9})$', ln)
        if not m: return None, 'startpos parse: %r' % ln
        rank = int(m.group(1)); cells = m.group(2)
        for i in range(9):
            cell = cells[i*3:(i+1)*3]
            if cell == ' * ': continue
            sign, kind = cell[0], cell[1:]
            if sign not in '+-' or kind not in BASE:
                return None, 'startpos piece %r' % cell
            b[(rank-1)*9 + i] = (BASE[kind], False, 1 if sign == '+' else 2)

    lines = lines + re.findall(r"'summary:.*", txt)
    result = None
    for ln in lines:
        if ln.startswith("'summary"):
            if ' draw' in ln or 'sennnichi' in ln:
                result = 0.5; break
            m = re.search(r'[: ]([\w.\-]+) win(?:[ :]|$)', ln)
            if not m: return None, 'no winner: %r' % ln
            result = ('WINNER', m.group(1))
            break
    if result is None:
        return None, 'no summary'
    if result != 0.5:
        tag, winner = result
        if winner not in (pB_name, pW_name): return None, 'winner not a player'
        result = 1.0 if winner == pB_name else 0.0

    for ln in lines:
        m = MV.match(ln)
        if not m: continue
        sign, cf, cr, ct, rr, kind = m.groups()
        cf, cr, ct, rr = int(cf), int(cr), int(ct), int(rr)
        owner = 1 if sign == '+' else 2
        s_from = (cr-1)*9 + (9-cf)
        s_to   = (rr-1)*9 + (9-ct)
        k_dst  = ALLK[kind]
        is_prom_char = kind in PROM
        if cf == 0:                                    # drop
            if b[s_to]:                    return None, 'drop onto occupied: %s' % ln
            if hand[owner][k_dst] <= 0:    return None, 'drop from empty hand: %s' % ln
            if is_prom_char:               return None, 'drop of promoted piece'
            hand[owner][k_dst] -= 1
            b[s_to] = (k_dst, False, owner)
            moves.append('%s*%s' % (USIP[k_dst], SQ(ct, rr)))
        else:
            if b[s_from] is None:          return None, 'empty source: %s' % ln
            k_src, promo_src, ow = b[s_from]
            if ow != owner:                return None, 'wrong owner: %s' % ln
            if b[s_to] and b[s_to][2] == owner:
                                           return None, 'own piece at dest: %s' % ln
            if is_prom_char:
                if not promo_src:
                    if k_src != k_dst:     return None, 'promo kind mismatch: %s' % ln
                    if k_src == 4:         return None, 'gold promoted: %s' % ln
            else:
                if promo_src:              return None, 'promoted piece unmoved: %s' % ln
                if k_src != k_dst:         return None, 'piece kind mismatch: %s' % ln
            if b[s_to]:
                hand[owner][b[s_to][0]] += 1
            b[s_to]   = (k_src, promo_src or is_prom_char, owner)
            b[s_from] = None
            moves.append(SQ(cf, cr) + SQ(ct, rr) +
                         ('+' if (is_prom_char and not promo_src) else ''))
    return moves, result

pB_name = pW_name = ''

def work(arg):
    path, min_moves = arg
    try:
        with open(path, 'rb') as fh:
            txt = fh.read().decode('cp932', 'replace')
    except OSError as e:
        return None, '%s: oserror %s' % (path, e)
    nb = re.search(r'^N\+(.+)$', txt[:3500], re.M)
    nw = re.search(r'^N-(.+)$', txt[:3500], re.M)
    if not (nb and nw): return None, '%s: no player names' % path
    globals()['pB_name'] = nb.group(1).strip()
    globals()['pW_name'] = nw.group(1).strip()
    moves, r = replay(txt.splitlines(), txt)
    if moves is None:
        return None, '%s: %s' % (path.split('wdoor', 1)[-1], r)
    if len(moves) < min_moves:
        return None, '%s: too short (%d)' % (path.split('wdoor', 1)[-1], len(moves))
    date = re.search(r'(\d{14})\.csa$', path)
    key = (pB_name, pW_name, date.group(1)[:8] if date else '', '|'.join(moves[:12]))
    return json.dumps({'base': 'startpos', 'moves': moves, 'r': r, 'key': key},
                      ensure_ascii=False), None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--threshold', type=float, default=4100)
    ap.add_argument('--min-moves', type=int, default=40)
    ap.add_argument('--shards', type=int, default=32)
    ap.add_argument('--procs', type=int, default=40)
    ap.add_argument('--limit', type=int, default=0, help='cap #games (smoke)')
    ap.add_argument('--index', default=IDX, help='csa index jsonl')
    ap.add_argument('--out', default=OUTD, help='output dataset dir')
    args = ap.parse_args()
    # Windows WaitForMultipleObjects limit: 63 handles max in a pool
    if args.procs > 60: args.procs = 60

    sel = []
    with open(args.index, encoding='utf-8') as fh:
        for ln in fh:
            g = json.loads(ln)
            if g['rB'] is not None and g['rW'] is not None and \
               g['rB'] >= args.threshold and g['rW'] >= args.threshold:
                sel.append(g['file'])
    random.seed(1234); random.shuffle(sel)
    if args.limit: sel = sel[:args.limit]
    print('selected games (both >= %s): %d' % (args.threshold, len(sel)))

    os.makedirs(args.out, exist_ok=True)
    for f in os.listdir(args.out):
        os.remove(os.path.join(args.out, f))

    t0 = time.time()
    ok, rejects = [], []
    with Pool(args.procs) as pool:
        for line, err in pool.imap_unordered(work, ((f, args.min_moves) for f in sel),
                                             chunksize=8):
            (rejects if line is None else ok).append(line if line is not None else err)
    print('converted: %d  rejected: %d  (%.1f min)' %
          (len(ok), len(rejects), (time.time()-t0)/60))

    seen, uniq, tot = set(), [], 0
    for ln in ok:
        g = json.loads(ln)
        k = tuple(g['key'])
        if k in seen: continue
        seen.add(k); tot += len(g['moves']); uniq.append(g)
    print('after dedupe: %d games, %d positions' % (len(uniq), tot))

    for i, g in enumerate(uniq):
        with open(os.path.join(args.out, 'games_%02d.jsonl' % (i % args.shards)),
                  'a', encoding='utf-8') as fh:
            fh.write(json.dumps({'base': 'startpos', 'moves': g['moves'],
                                 'r': g['r']}, ensure_ascii=False) + '\n')
    with open(os.path.join(args.out, 'reject.log'), 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(rejects))
    with open(os.path.join(args.out, 'meta.txt'), 'w') as fh:
        fh.write('threshold=%s games=%d positions=%d\n' % (args.threshold, len(uniq), tot))
    print('written to %s' % args.out)

if __name__ == '__main__':
    main()
