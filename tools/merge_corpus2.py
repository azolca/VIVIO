#!/usr/bin/env python3
"""merge_corpus2: concatenate N corpora (+ their teacher shards) per shard.

Generalizes merge_corpus.py. Shards are concatenated per shard-name, so
train_gpu can treat the union as one corpus (record order = corpus order).
Teachers join by index; missing teacher shards are masked by train_gpu.

Usage:
  python tools/merge_corpus2.py \
    --corpora learn/corpus_wdoor,learn/corpus_wdoor2324,learn/corpus_wdoor2022 \
    --teachers learn/teacher_wdoor2,learn/teacher_wdoor2324,learn/teacher_wdoor2022 \
    --out-c learn/corpus_wdoor_all2 --out-t learn/teacher_wdoor_all2
"""
import os, json, argparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)


def shard_names(d, prefix):
    return sorted(f for f in os.listdir(d) if f.startswith(prefix)
                  and f.endswith('.bin'))


def merge_dirs(srcs, outd, prefix):
    os.makedirs(outd, exist_ok=True)
    names = sorted(set().union(*[set(shard_names(s, prefix)) for s in srcs]))
    total = 0
    for n in names:
        with open(os.path.join(outd, n), 'wb') as out:
            for s in srcs:
                p = os.path.join(s, n)
                if os.path.exists(p):
                    with open(p, 'rb') as fh:
                        data = fh.read()
                    out.write(data)
                    if prefix in ('train', 'valid'):
                        total += len(data) // 168
    return names, total


def load_meta(d):
    with open(os.path.join(d, 'meta.json'), encoding='utf-8') as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--corpora', required=True)
    ap.add_argument('--teachers', required=True)
    ap.add_argument('--out-c', required=True, dest='out_c')
    ap.add_argument('--out-t', required=True, dest='out_t')
    args = ap.parse_args()

    corpora = [c.strip() for c in args.corpora.split(',') if c.strip()]
    teachers = [t.strip() for t in args.teachers.split(',') if t.strip()]
    metas = [load_meta(d) for d in corpora]

    grand = {}
    for prefix in ('train', 'valid'):
        names, n = merge_dirs(corpora, args.out_c, prefix)
        print('corpus %-5s: %d shards, %d positions' % (prefix, len(names), n))
        grand['corpus_' + prefix] = {'shards': len(names), 'positions': n}
        names_t, _ = merge_dirs(teachers, args.out_t, prefix)
        print('teacher %-5s: %d shards' % (prefix, len(names_t)))
        grand['teacher_' + prefix] = {'shards': len(names_t)}

    meta = dict(metas[0])  # nsq/fe/rec_bytes/split identical across corpora
    meta.update({
        'games': sum(m['games'] for m in metas),
        'positions': sum(m['positions'] for m in metas),
        'features': sum(m['features'] for m in metas),
        'sb_mismatch': sum(m['sb_mismatch'] for m in metas),
        'nlist_min': min(m['nlist_min'] for m in metas),
        'nlist_max_seen': max(m['nlist_max_seen'] for m in metas),
        'merged_from': corpora, 'teacher_dirs': teachers,
        **grand})
    with open(os.path.join(args.out_c, 'meta.json'), 'w') as f:
        json.dump(meta, f, indent=1)
    print('meta.json written')


if __name__ == '__main__':
    main()
