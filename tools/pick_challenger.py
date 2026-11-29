#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pick the challenger ckpt with the lowest Huber loss on valid x teacher."""
import argparse
import json
import os
import sys

import numpy as np
import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import train_gpu as tg  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--corpus', default='learn/corpus1000')
    ap.add_argument('--teacher-dir', default='learn/teacher600')
    ap.add_argument('--prior-dir', default='bin')
    ap.add_argument('--ckpts', nargs='+', required=True)
    ap.add_argument('--batch', type=int, default=1024)
    ap.add_argument('--huber-delta', type=float, default=100.0)
    ap.add_argument('--out', default='learn/pick_challenger.json')
    args = ap.parse_args()

    torch.set_num_threads(8)
    device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')

    meta, tr, va, tr_tea, tr_tea_ok, va_tea, va_tea_ok = tg.load_corpus(
        args.corpus, args.teacher_dir)
    vaT = tg.to_tensors(va, va_tea, va_tea_ok)

    kk = np.fromfile(os.path.join(args.prior_dir, 'KK_synthesized.bin'),
                     dtype=np.int32)[0::2].astype(np.float32)
    kkp = np.fromfile(os.path.join(args.prior_dir, 'KKP_synthesized.bin'),
                      dtype=np.int32)[0::2].astype(np.float32)
    kpp = np.fromfile(os.path.join(args.prior_dir, 'KPP_synthesized.bin'),
                      dtype=np.int16)[0::2].astype(np.float32)
    nsq, fe = meta['nsq'], meta['fe']
    model = tg.Tables(nsq, fe, torch.from_numpy(kk),
                      torch.from_numpy(kkp), torch.from_numpy(kpp))

    res = {}
    for ck in args.ckpts:
        c = torch.load(ck, map_location='cpu')
        with torch.no_grad():
            model.wKK.copy_(c['wKK'])
            model.wKKP.copy_(c['wKKP'])
            model.wKPP.copy_(c['wKPP'])
        model.to(device)
        loss = tg.eval_loss(model, vaT, 0.0, device, args.batch,
                            True, args.huber_delta)
        res[ck] = loss
        print('[pick] %-40s huber(valid x teacher) = %.4f' % (ck, loss))

    best = min(res, key=res.get)
    with open(args.out, 'w', encoding='utf-8') as f:
        json.dump({'losses': res, 'best': best}, f, indent=1)
    print('[pick] best: %s' % best)


if __name__ == '__main__':
    main()
