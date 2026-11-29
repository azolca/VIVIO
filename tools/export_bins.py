#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Write trained view0 tables back into VIVIO engine bins (PLAN.md 4.5).

Reads a train_gpu.py checkpoint (fp32 view0 weights) and the ORIGINAL
interleaved bins, writes new *_synthesized.bin with view0 (even flat slots)
replaced by the rounded/clipped learned values and view1 (odd slots) copied
unchanged.  Prints a diff audit.

Usage:
  python tools/export_bins.py --ckpt learn/train_out/ckpt_best.pt
      --prior-dir bin --outdir learn/eval_out
"""
import argparse, os, sys

import numpy as np
import torch


def load_bin(path, dtype, count):
    a = np.fromfile(path, dtype=dtype)
    if a.size != count * 2:
        sys.exit('[export] FATAL: %s has %d elems, expected %d (x2 views)'
                 % (path, a.size, count * 2))
    return a


def audit(name, old_view0, new_view0):
    diff = new_view0.astype(np.int64) - old_view0.astype(np.int64)
    changed = int((diff != 0).sum())
    log('[export] %s: nodes %d, changed %d (%.2f%%), max|d| %d, mean|d| %.3f'
        % (name, old_view0.size, changed, 100.0 * changed / old_view0.size,
           np.abs(diff).max() if changed else 0,
           np.abs(diff[diff != 0]).mean() if changed else 0.0))


def log(msg):
    print(msg, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--ckpt', required=True)
    ap.add_argument('--prior-dir', default='bin')
    ap.add_argument('--outdir', required=True)
    args = ap.parse_args()
    os.makedirs(args.outdir, exist_ok=True)

    ck = torch.load(args.ckpt, map_location='cpu', weights_only=False)
    log('[export] ckpt: epoch %s, valid_loss %s, beta %s'
        % (ck.get('epoch'), ck.get('valid_loss'), ck.get('beta')))

    specs = [
        ('KK',  'int32', 'int32', (81, 81)),
        ('KKP', 'int32', 'int32', (81, 81, 1548)),
        ('KPP', 'int16', 'int16', (81, 1548, 1548)),
    ]
    for name, bin_dtype, _, shape in specs:
        count = int(np.prod(shape))
        key = 'w' + name
        w = ck[key].numpy().astype(np.float64)  # fp32 learned values (FV units)
        assert w.size == count, (name, w.size, count)
        orig = load_bin(os.path.join(args.prior_dir, name + '_synthesized.bin'),
                        np.dtype(bin_dtype), count)
        if bin_dtype == 'int16':
            new = np.clip(np.rint(w), -32768, 32767).astype(np.int16)
        else:
            new = np.rint(w).astype(np.int32)
        out = orig.copy()
        out[0::2] = new                       # view0 = even flat slots
        audit(name, orig[0::2], new)
        dst = os.path.join(args.outdir, name + '_synthesized.bin')
        out.tofile(dst)
        log('[export] wrote %s' % dst)
    log('[export] done. copy engine files next (tools/make_eval_dir.py).')


if __name__ == '__main__':
    main()
