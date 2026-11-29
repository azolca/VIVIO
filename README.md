# VIVIO

将棋エンジン **VIVIO** — **NanohaWCSC27a 0.8.1**(なのはシリーズ, Stockfish 由来, GPLv3)を改良したフォークです。

- **現行バージョン**: 1.3.0
- **作者**: azolca(`id author azolca`)
- **ライセンス**: GPLv3(`Copying.txt`)

## 概要

| 項目 | 内容 |
|---|---|
| 探索 | Stockfish 由来の alpha-beta + aspiration windows / singular extension など |
| 評価関数 | `EVAL_TWIG`: KK(2.1万)/KKP(8.1千万)/KPP(7.8千万) の3層テーブル, fe_end=1548, FV_SCALE=32 |
| 評価関数の学習 | WCSC 対戦棋譜(wdoor, R≥4100)から自己対局教師を収集し、PyTorch (CUDA) で回帰学習した重みを使用 |
| 保護機構 | 誤判定メイトの再発防止ガード(`Mate1plyVerify`)、玉が無い局面での評価関数フォールバック |

バージョン履歴の主な出来事:

- **1.0.0** 合成データによる事前学習重み
- **1.1.0** 対戦棋譜コーパスからの回帰学習 (reg1)
- **1.2.0** コーパス拡張版 (reg4)
- **1.3.0** 深い教師(1秒/局面)・強正則化・全面再学習による再構築 (reg7)

## フォルダ構成

```
VIVIO/
├── src/                 ... ソースコード (NanohaWCSC27a から改名・改良)
├── tools/               ... 学習・検証ツール一式 (詳細は tools/README.md)
├── bin/                 ... 実行に必要なファイルを置く場所 (VIVIO.exe / VIVIO.name / 評価関数)
├── build_vivio.bat      ... エンジン本体のビルド (vcvars64 + nmake)
├── build_extract.bat    ... 棋譜→特徴量(corpus) 抽出ツールのビルド
├── build_learn.bat      ... 学習ツール(C++)のビルド
├── collect500k.bat      ... 自己対局によるデータセット収集
├── extract_corpus.bat   ... corpus 抽出の実行
├── train_gpu.bat        ... GPU 学習の実行
├── export_eval.bat      ... 学習重みの bin への書き戻し + 検証
├── IMPROVEMENT_PROPOSALS.md ... 改良提案メモ(実装済み機能の棚卸し付き)
├── LEARNING_DESIGN.md   ... 評価関数学習システムの設計・実装メモ
└── Copying.txt          ... GPLv3
```

実行には以下を `bin/` に置いてください(リポジトリには含まれません):

| ファイル | 説明 |
|---|---|
| `VIVIO.exe` | ビルド済みエンジン(`build_vivio.bat` で作成) |
| `VIVIO.name` | 1行目: エンジン名 / 2行目: バージョン |
| `KK_synthesized.bin` / `KKP_synthesized.bin` / `KPP_synthesized.bin` | 評価関数(学習済み重み)。合計約860MB |
| `book_40.jsk` | 定跡ファイル(`BookFile` オプションの既定値) |

## ビルド

Visual Studio Build Tools (C++/x64) が要ります。`build_vivio.bat` は
`vcvars64.bat` を呼び出して `nmake -f Makefile.vs` を実行します。

- CXXFLAGS には実行機材(Xeon E5-2699 v4 = Broadwell-EP, AVX2/FMA 対応・
  AVX-512 非対応)に合わせて **`/arch:AVX2`** を指定しています。他のCPUで
  ビルドする場合は適宜変更してください。
- POPCNT/BMI2(`-DUSE_POPCNT -DUSE_PEXT`)は Haswell 以降で有効です。
- DFPN 詰み探索を有効化する場合は `enable_dfpn.py` を使用します。

## 評価関数の学習パイプライン(tools/)

1. **データ収集** `collect500k.bat` / `tools/sps_collect.py` — 自己対局で棋譜(jsonl)を収集
2. **前処理** `tools/csa_to_dataset.py` + `tools/csa_scan_rates2.py` — CSA棋譜をレート条件付きでデータセット化
3. **特徴量抽出** `extract_corpus.bat` / `src/extract.exe` — 局面を KK/KKP/KPP 特徴量レコード(168B)化
4. **教師収集** `tools/teacher_collect.py` — 各局面をエンジンに探索させ、評価値を教師として記録
5. **学習** `tools/train_gpu.py` — PyTorch による回帰学習(BCE + Huber, 事前重みへの正則化)
6. **書き戻し・検証** `tools/export_bins.py` / `tools/make_eval_dir.py` / `tools/sps_match.py` — bin 再構築と自己対局 A/B 検定(勝率・Elo・SPRT)

学習済みの対戦検証では、高持ち時間(1秒/手)・3000局規模の SPRT で
改良版が有意に勝ち越すことを確認しています。

## ライセンス・クレジット

- 本プロジェクトは **NanohaWCSC27a 0.8.1**(なのはシリーズ)をベースに、
  azolca が改良したものです。GPLv3 に従い公開します。
- 元プロジェクトの文書は `ReadMe_original_ja.txt` に残しています。
- 定跡ファイル `book_40.jsk` の出所・利用条件は元の配布物に準拠します。
