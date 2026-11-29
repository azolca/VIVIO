# VIVIO tools — SPS (自己対局) 計測環境

2 つの USI エンジン (例: 改良前後の VIVIO バイナリ) を色交替で対局させ、
勝敗・Elo (95%信頼区間)・SPRT 判定を集計する A/B 計測ツール一式。

## 構成

| ファイル | 役割 |
|---|---|
| `sps_match.py` | 対局ドライバ本体 (下記「USIフロー」に厳密準拠) |
| `shogi_check.py` | エンジン非依存の将棋ルール実装。bestmove の合法性行独立検証用 (元: `../NanohaWCSC27a_rust/tools/shogi_check.py` に `clone()`/`from_sfen()` を追加) |
| `openings_bench16.txt` | 既定の開始局面プール (NanohaWCSC27a bench の 16 局面)。未指定なら `position startpos` で開始 |

## USI フロー (ShogiHome 準拠)

各対局前に双方へ: `setoption` (OwnBook/RandomBookSelect/ByoyomiMargin/Threads) →
`isready` (`readyok` 待ち) → `usinewgame`。
各手: `position startpos moves <棋譜>` + `go btime B wtime B byoyomi Y` → `bestmove` →
対局終了時 `gameover win|draw`。`bestmove` は毎手 `shogi_check.py` で独立検証し、
非合法・タイムアウト・プロセス死は即 abort (stderr ダンプ付き)。

## 引き分け判定

- `bestmove draw` (エンジン宣言)
- 同一局面 (盤面+手駒+手番) の 4 回出現 (千日手)
- `--max-plies` 到達

## 集計

- A 側視点の W/D/L、勝率、`elo = -400*log10(1/s - 1)`
- Wald 95% CI (勝率の標準誤差をロジスティック逆変換)
- SPRT: LLR = W·ln(s1/s0) + L·ln((1-s1)/(1-s0))、
  境界 `ln(β/(1-α))` … `ln((1-β)/α)`、既定 (elo0,elo1)=(0,3)、α=β=0.05。
  |LLR| が境界横断で対局打ち切り (H1: B比 +elo1 以上 / H0: gain < elo1)

## 使い方

```
python tools/sps_match.py \
  --a-exe bin/VIVIO.exe --a-dir bin \
  --b-exe bin_new/VIVIO.exe --b-dir bin_new \
  --games 20 --btime 1000 --byoyomi 200 --max-plies 240 \
  --threads 1 --openings tools/openings_bench16.txt \
  --seed 1 --report result.json
```

主なオプション: `--btime` (1手あたり予算ms, 既定1000)、`--byoyomi` (秒読みms, 既定200)、
`--max-plies` (既定160)、`--games` (既定20、SPRT打ち切りあり)、`--threads`、
`--elo0/--elo1/--alpha/--beta` (SPRT 既定 0/3/0.05/0.05)、`--seed`、`--report` (JSON出力)。

## 実装メモ / 既知の注意

- VIVIO は `byoyomi` を `movetime` と同一扱いでパース (uci.cpp)。実際の持ち時間は
  `btime` + ByoyomiMargin でほぼ決まるため、比較実験では btime/ByoyomiMargin を固定すること。
- `go mate` / 詰みソルバー検証はこのツール外 (`bin/tsume_test.txt` + `go mate` で実施)。
- `from_sfen` は `+B`/`+P` 形式の成り表記と手駒 `Prs5p` 形式に対応。
  盤面は SFEN 先頭文字 = 9筋 (エンジンの `d` 出力と同一の向き) で構築。
- 千日手検出は「盤面+手駒+手番」の完全一致 4 回 (王手の千日手は未実装、SPS用途では非問題)。

## 学習パイプライン用ツール

| ファイル | 役割 |
|---|---|
| `sps_collect.py` | 自己対局による棋譜(jsonl)収集。ワーカ並列 + レジューム対応 |
| `csa_scan_rates2.py` | CSA 棋譜フォルダを走査し、対戦者レート条件付きで索引を作成 |
| `csa_to_dataset.py` | CSA 棋譜を jsonl データセット化(全手の合法性行検証付き) |
| `sample_games.py` | データセットから棋譜を層化抽出 |
| `teacher_collect.py` | 各局面をエンジンに movetime 指定で探索させ、評価値を教師として記録(corpus シャードと1対1対応) |
| `merge_corpus2.py` | 複数 corpus/teacher の N-way マージ |
| `train_gpu.py` | PyTorch (CUDA) による KK/KKP/KPP 回帰学習。`--resume`・`--lam` 正則化・early stopping 付き |
| `export_bins.py` | 学習した重みを `*_synthesized.bin` に書き出し |
| `make_eval_dir.py` | エンジン exe + 評価関数 + name ファイルの検証用ディレクトリを組成 |
| `gen_openings.py` | データセット棋譜から開始局面プール(SFEN)を生成 |
| `validate_openings.py` | 局面プールを実機で全検証(非合法・クラッシュ要因の除去) |
| `pick_challenger.py` | 挑戦者候補(学習ckpt)の選別 |
| `openings_wdoor600.txt` | 対戦棋譜から生成した 600 局面の開始局面プール |

## 典型フロー

```
sps_collect → csa_to_dataset → (sample_games) → extract → teacher_collect
→ train_gpu → export_bins → make_eval_dir → sps_match (SPRT 検定)
```
