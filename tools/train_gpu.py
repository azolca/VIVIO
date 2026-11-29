#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VIVIO eval-table GPU learner (PLAN.md 4.4).

Trains the view0 KK/KKP/KPP tables (Apery layout) as three flat fp32
parameter vectors on the GPU, from a corpus produced by extract.exe.

Each corpus record (164 bytes, see extract_main.cpp):
  u8 sq_bk, u8 sq_wk, u8 stm, u8 r_us, u8 nlist, u8 pad[3],
  u16 list0[38], u16 list1[38], i32 sb

Model per position (FV units, view0 only; sign convention from the engine):
  sb_pred = wKK[bk*81+wk]
          + sum_i     wKKP[(bk*81+wk)*fe + list0[i]]          (i < nlist)
          + sum_{i>j} wKPP[(bk*fe+list0[i])*fe + list0[j]]    (i,j < nlist)
          - sum_{i>j} wKPP[(invwk*fe+list1[i])*fe + list1[j]]
  dBlack = 2*sb_pred/32,  dUs = (+-)dBlack by stm,  z = beta*dUs
  L = BCEWithLogits(z, r_us) + lam * sum_w (w - w_prior)^2

Usage:
  python tools/train_gpu.py --corpus learn/corpus --prior-dir bin
      --outdir learn/train_out --epochs 10 --batch 8192 --lr 0.03
      --lam 1e-6 --beta auto --device cuda
"""
import argparse, glob, json, os, sys, time

import numpy as np
import torch
import torch.nn.functional as F

REC_DTYPE = np.dtype([
    ('bk', 'u1'), ('wk', 'u1'), ('stm', 'u1'), ('rus', 'u1'),
    ('nl', 'u1'), ('pad', '3u1'),
    ('list0', '<u2', (38,)), ('list1', '<u2', (38,)),
    ('sb', '<i4'), ('mat', '<i4')])  # itemsize 168

NLIST_MAX = 38
FV_SCALE = 32.0


def log(msg):
    print(msg, flush=True)


def load_corpus(corpus_dir, teacher_dir=None):
    meta = {}
    with open(os.path.join(corpus_dir, 'meta.json'), encoding='utf-8') as f:
        meta = json.load(f)
    if meta.get('sb_mismatch', 0):
        sys.exit('[train] FATAL: corpus has sb mismatches=%d' % meta['sb_mismatch'])

    def read_split(pat):
        files = sorted(glob.glob(pat))
        if not files:
            sys.exit('[train] FATAL: no shard files match %s' % pat)
        arrs = [np.fromfile(f, dtype=REC_DTYPE) for f in files]
        return np.concatenate(arrs)

    tr = read_split(os.path.join(corpus_dir, 'train_*.bin'))
    va = read_split(os.path.join(corpus_dir, 'valid_*.bin'))

    def read_teacher(kind):
        """Join teacher shards onto corpus shards by name.
        Missing teacher shard -> zeros + mask False.  Longer teacher shard
        (e.g. +3 records from a replay quirk) -> trimmed with a note.
        Returns (values, ok_mask) concatenated in corpus file order."""
        arrs, mask = [], []
        cfiles = sorted(glob.glob(os.path.join(corpus_dir, kind + '_*.bin')))
        for cf in cfiles:
            n = os.path.getsize(cf) // 168
            tf = os.path.join(teacher_dir, os.path.basename(cf))
            if not os.path.exists(tf):
                log('[train] NOTE: no teacher shard for %s; masking %d records'
                    % (os.path.basename(cf), n))
                arrs.append(np.zeros(n, dtype='<i4'))
                mask.append(np.zeros(n, dtype=bool))
                continue
            a = np.fromfile(tf, dtype='<i4')
            if a.size < n:
                sys.exit('[train] FATAL: teacher shard %s short (%d < %d)'
                         % (tf, a.size, n))
            if a.size > n:
                log('[train] NOTE: teacher shard %s has %d extra records; trimming'
                    % (os.path.basename(cf), a.size - n))
                a = a[:n]
            arrs.append(a)
            mask.append(np.ones(n, dtype=bool))
        return np.concatenate(arrs), np.concatenate(mask)

    tr_tea = va_tea = None
    if teacher_dir:
        tr_tea, tr_tea_ok = read_teacher('train')
        va_tea, va_tea_ok = read_teacher('valid')
        log('[train] teacher: train %s (%d ok), valid %s (%d ok) (FV units, black-relative)'
            % (format(len(tr_tea), ','), int(tr_tea_ok.sum()),
               format(len(va_tea), ','), int(va_tea_ok.sum())))
    log('[train] corpus: train %s pos, valid %s pos, nlist range [%d,%d]'
        % (format(len(tr), ','), format(len(va), ','), meta['nlist_min'], meta['nlist_max_seen']))
    return meta, tr, va, tr_tea, tr_tea_ok, va_tea, va_tea_ok


def to_tensors(arr, tea=None, tea_ok=None):
    """Split a record array into per-field CPU tensors."""
    d = {
        'bk': torch.from_numpy(arr['bk'].astype(np.int64)),
        'wk': torch.from_numpy(arr['wk'].astype(np.int64)),
        'stm': torch.from_numpy(arr['stm'].astype(np.int64)),
        'rus': torch.from_numpy(arr['rus'].astype(np.int64)),
        'nl': torch.from_numpy(arr['nl'].astype(np.int64)),
        'lst0': torch.from_numpy(arr['list0'].astype(np.int32)),
        'lst1': torch.from_numpy(arr['list1'].astype(np.int32)),
        'mat': torch.from_numpy(arr['mat'].astype(np.float32)),
        'sb': torch.from_numpy(arr['sb'].astype(np.float32)),
    }
    if tea is not None:
        d['tea'] = torch.from_numpy(tea.astype(np.float32) / FV_SCALE)
        if tea_ok is None:
            tea_ok = np.ones(len(tea), dtype=bool)
        d['teaok'] = torch.from_numpy(tea_ok.astype(np.float32))
    return d


class Tables(torch.nn.Module):
    def __init__(self, nsq, fe, prior_kk, prior_kkp, prior_kpp):
        super().__init__()
        self.nsq, self.fe = nsq, fe
        self.wKK = torch.nn.Parameter(prior_kk.clone())
        self.wKKP = torch.nn.Parameter(prior_kkp.clone())
        self.wKPP = torch.nn.Parameter(prior_kpp.clone())
        # frozen priors for regularization (registered so .to(device) moves them)
        self.register_buffer('pKK', prior_kk.clone().detach())
        self.register_buffer('pKKP', prior_kkp.clone().detach())
        self.register_buffer('pKPP', prior_kpp.clone().detach())
        ii, jj = [], []
        for i in range(NLIST_MAX):
            for j in range(i):
                ii.append(i)
                jj.append(j)
        self.register_buffer('I', torch.tensor(ii, dtype=torch.long))  # [703]
        self.register_buffer('J', torch.tensor(jj, dtype=torch.long))
        self.register_buffer('arange38', torch.arange(NLIST_MAX, dtype=torch.long))

    def forward(self, bat):
        B = bat['bk'].shape[0]
        fe = self.fe
        bk, wk = bat['bk'], bat['wk']
        invwk = (self.nsq - 1) - wk
        nl = bat['nl']                                            # [B]
        l0 = bat['lst0'].clamp(max=fe - 1)                        # [B,38]
        l1 = bat['lst1'].clamp(max=fe - 1)
        kklin = bk * self.nsq + wk                                # [B]
        mkkp = (self.arange38[None, :] < nl[:, None]).float()     # [B,38]
        pmask = ((self.I[None, :] < nl[:, None])
                 & (self.J[None, :] < nl[:, None])).float()       # [B,703]
        sb = self.wKK[kklin] \
            + (self.wKKP[(kklin[:, None] * fe + l0).view(-1)]
               * mkkp.view(-1)).view(B, NLIST_MAX).sum(1) \
            + (self.wKPP[((bk[:, None] * fe + l0[:, self.I]) * fe
                          + l0[:, self.J]).view(-1)]
               * pmask.view(-1)).view(B, 703).sum(1) \
            - (self.wKPP[((invwk[:, None] * fe + l1[:, self.I]) * fe
                          + l1[:, self.J]).view(-1)]
               * pmask.view(-1)).view(B, 703).sum(1)
        return sb


def batch_to_device(bat, device):
    return {k: v.to(device, non_blocking=True) for k, v in bat.items()}


def eval_loss(model, data, beta, device, batch, tea_mode=False, huber_delta=100.0):
    n = data['bk'].shape[0]
    tot, cnt, mae_tot = 0.0, 0, 0.0
    with torch.no_grad():
        for lo in range(0, n, batch):
            bat = {k: data[k][lo:lo + batch].to(device) for k in data}
            sb = model(bat) + FV_SCALE * bat['mat']
            if tea_mode:
                resid = (sb - FV_SCALE * bat['tea']) / FV_SCALE
                ok = bat['teaok']
                tot += (F.huber_loss(resid, torch.zeros_like(resid),
                                     delta=huber_delta,
                                     reduction='none') * ok).sum().item()
                mae_tot += (resid.abs() * ok).sum().item()
                cnt += ok.sum().item()
            else:
                r = (bat['rus'] == 1).float() + 0.5 * (bat['rus'] == 2).float()
                dUs = (2.0 / FV_SCALE) * torch.where(bat['stm'] == 0, sb, -sb)
                z = beta * dUs
                tot += F.binary_cross_entropy_with_logits(
                    z, r, reduction='sum').item()
                cnt += bat['bk'].shape[0]
    return tot / cnt + (mae_tot / (cnt * FV_SCALE) if tea_mode else 0.0)


def calibrate_beta(model, data, device, batch):
    """1-D grid search of beta on the frozen-prior logits (PLAN.md 4.4)."""
    n = data['bk'].shape[0]
    dus = np.empty(n, dtype=np.float64)
    rr = np.empty(n, dtype=np.float64)
    with torch.no_grad():
        for lo in range(0, n, batch):
            bat = {k: data[k][lo:lo + batch].to(device) for k in data}
            sb = model(bat) + FV_SCALE * bat['mat']
            dUs = (2.0 / FV_SCALE) * torch.where(bat['stm'] == 0, sb, -sb)
            dus[lo:lo + bat['rus'].shape[0]] = dUs.cpu().numpy()
            rr[lo:lo + bat['rus'].shape[0]] = (
                (bat['rus'] == 1).float() + 0.5 * (bat['rus'] == 2).float()).cpu().numpy()
    z1 = dus.astype(np.float64)
    best = (None, 1e9)
    for b in np.logspace(-4, -1, 200):
        z = np.clip(b * z1, -60, 60)
        p = 1.0 / (1.0 + np.exp(-z))
        c = np.mean(-rr * np.log(np.maximum(p, 1e-12))
                    - (1 - rr) * np.log(np.maximum(1 - p, 1e-12)))
        if c < best[1]:
            best = (float(b), c)
    log('[train] calibrated beta=%.6g (valid BCE %.5f, vs beta=0.0025 BCE %.5f)'
        % (best[0], best[1], _bce_at(beta0(z1), z1, rr)))
    return best[0]


def _bce_at(b, z1, rr):
    p = 1.0 / (1.0 + np.exp(-b * z1))
    return np.mean(-rr * np.log(np.maximum(p, 1e-12))
                   - (1 - rr) * np.log(np.maximum(1 - p, 1e-12)))


def beta0(z1):
    return 0.0025


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--corpus', required=True)
    ap.add_argument('--prior-dir', default='bin')
    ap.add_argument('--outdir', default='learn/train_out')
    ap.add_argument('--epochs', type=int, default=10)
    ap.add_argument('--batch', type=int, default=8192)
    ap.add_argument('--lr', type=float, default=0.03)
    ap.add_argument('--lam', type=float, default=1e-6,
                    help='weight of sum_w (w - w_prior)^2 regularization')
    ap.add_argument('--beta', default='auto', help='number or "auto"')
    ap.add_argument('--teacher-dir', default=None,
                    help='dir with teacher shards (i32, same shard names); '
                         'enables regression mode')
    ap.add_argument('--huber-delta', type=float, default=100.0,
                    help='Huber delta in FV units (regression mode)')
    ap.add_argument('--device', default='cuda')
    ap.add_argument('--patience', type=int, default=3)
    ap.add_argument('--threads', type=int, default=8)
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--resume', default='',
                    help='ckpt to continue training from (weights only)')
    ap.add_argument('--no-gate', action='store_true',
                    help='skip the prior-vs-stored-sb gate (use after '
                         'promoting new bins: stored sb no longer matches)')
    args = ap.parse_args()
    tea_mode = args.teacher_dir is not None

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    torch.set_num_threads(args.threads)
    device = torch.device(args.device)
    if device.type == 'cuda':
        free, total = torch.cuda.mem_get_info()
        if free < 6 * 1024 ** 3:
            sys.exit('[train] FATAL: only %.1f GB of %d GB VRAM free - stop the maya '
                     'server (or another GPU app) before training'
                     % (free / 1024 ** 3, total / 1024 ** 3))
    os.makedirs(args.outdir, exist_ok=True)

    meta, tr, va, tr_tea, tr_tea_ok, va_tea, va_tea_ok = load_corpus(
        args.corpus, args.teacher_dir)
    log('[train] host data to tensors...')
    trT = to_tensors(tr, tr_tea, tr_tea_ok)
    vaT = to_tensors(va, va_tea, va_tea_ok)

    # priors: view0 = every 2nd element of the interleaved bins
    kk = np.fromfile(os.path.join(args.prior_dir, 'KK_synthesized.bin'),
                     dtype=np.int32)[0::2].astype(np.float32)
    kkp = np.fromfile(os.path.join(args.prior_dir, 'KKP_synthesized.bin'),
                      dtype=np.int32)[0::2].astype(np.float32)
    kpp = np.fromfile(os.path.join(args.prior_dir, 'KPP_synthesized.bin'),
                      dtype=np.int16)[0::2].astype(np.float32)
    nsq, fe = meta['nsq'], meta['fe']
    assert kk.size == nsq * nsq and kkp.size == nsq * nsq * fe and kpp.size == nsq * fe * fe
    log('[train] params: KK %d, KKP %d, KPP %d' % (kk.size, kkp.size, kpp.size))

    model = Tables(nsq, fe,
                   torch.from_numpy(kk), torch.from_numpy(kkp),
                   torch.from_numpy(kpp)).to(device)
    nparams = sum(p.numel() for p in model.parameters())
    log('[train] trainable params: %.1fM, device=%s' % (nparams / 1e6, device))

    # gate 4.6-1b: prior forward must reproduce stored sb exactly
    # (only valid when prior-dir == the bins used at corpus extraction;
    #  skip after promotion, when bin/ no longer matches the stored sb)
    if not args.no_gate:
        with torch.no_grad():
            bat = {k: vaT[k][:1024].to(device) for k in vaT}
            sb_full = model(bat) + FV_SCALE * bat['mat']
            diff = (sb_full - bat['sb']).abs().max().item()
        if diff != 0:
            sys.exit('[train] FATAL: forward(sb) != stored sb (max diff %.6g) - '
                     'index/sign implementation broken' % diff)
        log('[train] gate OK: forward reproduces engine scoreBoard (max diff 0)')
    else:
        log('[train] gate skipped (--no-gate: prior differs from extraction bins)')

    if args.resume:
        ck = torch.load(args.resume, map_location='cpu')
        with torch.no_grad():
            model.wKK.copy_(ck['wKK'])
            model.wKKP.copy_(ck['wKKP'])
            model.wKPP.copy_(ck['wKPP'])
        log('[train] resumed weights from %s (saved epoch %s, valid %s)'
            % (args.resume, ck.get('epoch'), ck.get('valid_loss')))

    beta = 0.0
    if tea_mode:
        log('[train] regression mode: teacher labels, huber delta %.0f FV'
            % args.huber_delta)
    elif args.beta == 'auto':
        log('[train] calibrating beta on holdout with frozen prior...')
        beta = calibrate_beta(model, vaT, device, args.batch)
        with open(os.path.join(args.outdir, 'beta.json'), 'w') as f:
            json.dump({'beta': beta}, f)
    else:
        beta = float(args.beta)
        log('[train] fixed beta = %g (no calibration)' % beta)
    log('[train] beta = %g' % beta) if not tea_mode else None

    w0 = [model.pKK, model.pKKP, model.pKPP]
    opt = torch.optim.Adam(model.parameters(), lr=args.lr)  # no weight decay:
    # decoupled decay would drift the (many) untouched entries away from prior.

    best = 1e18
    best_ep = -1
    rng = np.random.default_rng(args.seed)
    for ep in range(1, args.epochs + 1):
        t0 = time.time()
        model.train()
        tot, cnt = 0.0, 0
        order = rng.permutation(tr['bk'].shape[0])
        for lo in range(0, order.size, args.batch):
            idx = torch.from_numpy(order[lo:lo + args.batch].astype(np.int64))
            bat = {k: trT[k][idx].to(device) for k in trT}
            r = (bat['rus'] == 1).float() + 0.5 * (bat['rus'] == 2).float()
            sb = model(bat) + FV_SCALE * bat['mat']
            if tea_mode:
                resid = (sb - FV_SCALE * bat['tea']) / FV_SCALE
                ok = bat['teaok']
                per = F.huber_loss(resid, torch.zeros_like(resid),
                                   delta=args.huber_delta,
                                   reduction='none')
                loss = (per * ok).sum() / ok.sum().clamp(min=1.0)
            else:
                dUs = (2.0 / FV_SCALE) * torch.where(bat['stm'] == 0, sb, -sb)
                z = beta * dUs
                loss = F.binary_cross_entropy_with_logits(z, r)
            reg = sum(((w - w0i) ** 2).sum() for w, w0i
                      in zip(model.parameters(), w0))
            loss = loss + args.lam * reg
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()
            tot += loss.item() * bat['bk'].shape[0]
            cnt += bat['bk'].shape[0]
        vl = eval_loss(model, vaT, beta, device, args.batch,
                       tea_mode, args.huber_delta)
        log('[train] epoch %d/%d: %.0fs, train %.5f, valid %.5f, best %.5f'
            % (ep, args.epochs, time.time() - t0, tot / cnt, vl, min(best, vl)))
        if vl < best:
            best, best_ep = vl, ep
            torch.save({'wKK': model.wKK.detach().cpu(),
                        'wKKP': model.wKKP.detach().cpu(),
                        'wKPP': model.wKPP.detach().cpu(),
                        'beta': beta, 'epoch': ep, 'valid_loss': vl},
                       os.path.join(args.outdir, 'ckpt_best.pt'))
        if ep - best_ep >= args.patience:
            log('[train] early stop (no valid improvement in %d epochs)' % args.patience)
            break
    log('[train] best valid loss %.5f at epoch %d -> %s/ckpt_best.pt'
        % (best, best_ep, args.outdir))


if __name__ == '__main__':
    main()
