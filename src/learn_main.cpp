// VIVIO evaluation parameter learner (proposal 8). azolca.
//
// Links the engine sources and updates the KK/KKP/KPP evaluation tables by
// sparse AdaGrad on a game-result loss:
//     L = BCE(sigmoid(beta * dEval), result)
// where dEval = evaluate(us) - evaluate(them) in centipawns.
//
// The evaluation is always computed by the ENGINE's own Position::evaluate()
// (evaluate_twig.cpp).  When compiled with -DLEARNER, that translation unit
// invokes the hook Eval::g_eval_hook at the end of every evaluation, handing
// us the touched feature indices (KK / KKP / KPP) plus the raw score
// components.  Gradients therefore never drift from the shipping evaluation
// by construction.
//
// Parameter updates are applied directly to the engine tables (int/short)
// through a residual-accumulation scheme, so the trained tables ARE the
// arrays the engine will later load as *_synthesized.bin.  Workers run
// Hogwild-style in parallel (benign races on rarely-coaccessed params).
//
// Usage (run with CWD containing the original *_synthesized.bin files):
//   learn.exe --data train.jsonl [--data more.jsonl ...] --valid valid.jsonl
//             --outdir out --epochs 2 --lr 0.25 --beta 0.0025
//             --mask kk,kkp,kpp --kkp-hand-only --threads 44 --seed 1
//   --mask         subset of kk,kkp,kpp to update (default: all)
//   --kkp-hand-only Phase A: update only the hand-piece rows of KKP (k0 < 90)
//
// Data format (produced by tools/sps_collect.py), one game per line:
//   {"base":"startpos","moves":["7g7f",...],"r":1}
//   {"base":"sfen <sfen>","moves":[...],"r":0}
// r = 1 if BLACK (sente) won, 0 if WHITE won, 0.5 for a draw.

#ifdef LEARNER

#include <cmath>
#include <cstdio>
#include <cstdlib>
#ifdef _WIN32
#include <direct.h>
#endif
#include <algorithm>
#include <chrono>
#include <deque>
#include <functional>
#include <random>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

#include "position.h"
#include "thread.h"
#include "uci.h"
#include "search.h"
#include "evaluate.h"
#include "learn_hook.h"

using namespace std;

// ---------------------------------------------------------------- constants

static const int    NSQ_EXPECTED = 81;
static const int    FE_EXPECTED  = 1548;
static const int    FE_HAND_END  = 90;   // hand-piece index range of the eval list
static const double FV_SCALE_D  = 32.0;
static const size_t FLUSH_SAMPLES = 64;    // AdaGrad apply granularity

// parameter id = (tbl << 28) | linear_index   (linear < 2^28)
static const uint64_t TBL_SHIFT = 28;
static const uint64_t TBL_KK = 0, TBL_KKP = 1, TBL_KPP = 2;

// ------------------------------------------------------------------- tables

static int    g_fe = 0, g_nsq = 0;
static int*     g_kk  = nullptr;   // [81*81*2]
static int*     g_kkp = nullptr;   // [81*81*fe*2]
static short*   g_kpp = nullptr;   // [81*fe*fe*2]

static vector<float> g_resKk, g_resKkp, g_resKpp;   // residual fractions
static vector<float> g_gKk, g_gKkp, g_gKpp;         // AdaGrad accumulators

static uint64_t kk_id(int bk, int wk) { return (TBL_KK << TBL_SHIFT) | (uint64_t)(bk * g_nsq + wk); }
static uint64_t kkp_id(int bk, int wk, int k0) { return (TBL_KKP << TBL_SHIFT) | (uint64_t)((bk * g_nsq + wk) * g_fe + k0); }
static uint64_t kpp_id(int bk, int k0, int l0) { return (TBL_KPP << TBL_SHIFT) | (uint64_t)((bk * (uint64_t)g_fe + k0) * g_fe + l0); }

// masks
static bool g_maskKk = true, g_maskKkp = true, g_maskKpp = true;
static bool g_kkpHandOnly = false;

// hyper parameters
static double g_lr = 0.25;        // FV-unit step scale (1 FV = 1/32 cp)
static double g_beta = 0.0025;    // sigmoid temperature per cp
static double g_eps = 1e-8;

// ------------------------------------------------------------ hook capture

// thread-local capture state; the hook runs on the thread calling evaluate()
struct Capture {
    bool ready;
    int  sb;                         // scoreBoard in raw FV units
    vector<uint64_t> idsPos;         // params with +dScoreBoard/dP
    vector<uint64_t> idsNeg;         // params with -dScoreBoard/dP (white-side KPP)
};
static thread_local Capture t_cap;

static void learn_hook(const int* list0, const int* list1, int nlist,
                       int sq_bk, int sq_wk, Color us, int scoreBoard, int scoreTurn, int material) {
    (void)us; (void)scoreTurn; (void)material;
    Capture& c = t_cap;
    c.ready = true;
    c.sb = scoreBoard;
    c.idsPos.clear();
    c.idsNeg.clear();
    const int inv_wk = (g_nsq - 1) - sq_wk;   // Inv(sq) as in evaluate_twig.cpp
    if (g_maskKk) c.idsPos.push_back(kk_id(sq_bk, sq_wk));
    if (g_maskKkp) {
        for (int i = 0; i < nlist; ++i) {
            if (g_kkpHandOnly && list0[i] >= FE_HAND_END) continue;
            c.idsPos.push_back(kkp_id(sq_bk, sq_wk, list0[i]));
        }
    }
    if (g_maskKpp) {
        for (int i = 0; i < nlist; ++i)
            for (int j = 0; j < i; ++j) {
                c.idsPos.push_back(kpp_id(sq_bk, list0[i], list0[j]));
                c.idsNeg.push_back(kpp_id(inv_wk, list1[i], list1[j]));
            }
    }
}

// ------------------------------------------------------------- game records

struct Game {
    string base;          // "startpos" or "sfen ..."
    vector<string> moves;
    double r;             // 1: BLACK won, 0: WHITE won, 0.5: draw
};

// minimal JSON helpers for the controlled JSONL written by sps_collect.py
static bool json_key(const string& s, const string& key, size_t& pos) {
    const string p1 = "\"" + key + "\":";
    size_t a = s.find(p1);
    if (a == string::npos) return false;
    size_t q = a + p1.size();
    if (q < s.size() && s[q] == ' ') ++q;   // tolerate "key": value
    pos = q;
    return true;
}
static bool json_str(const string& s, const string& key, string& out) {
    size_t p;
    if (!json_key(s, key, p)) return false;
    if (p >= s.size() || s[p] != '"') return false;
    size_t e = s.find('"', p + 1);
    if (e == string::npos) return false;
    out = s.substr(p + 1, e - p - 1);
    return true;
}
static bool json_num(const string& s, const string& key, double& out) {
    size_t p;
    if (!json_key(s, key, p)) return false;
    out = atof(s.c_str() + p);
    return true;
}
static bool parse_game_line(const string& line, Game& g) {
    if (!json_str(line, "base", g.base)) return false;
    g.moves.clear();
    size_t p;
    if (json_key(line, "moves", p) && p < line.size() && line[p] == '[') {
        size_t end = line.find(']', p);
        if (end != string::npos) {
            ++p;
            while (p < end) {
                size_t a = line.find('"', p);
                if (a == string::npos || a >= end) break;
                size_t b = line.find('"', a + 1);
                if (b == string::npos || b > end) break;
                g.moves.push_back(line.substr(a + 1, b - a - 1));
                p = b + 1;
            }
        }
    }
    double r = 0.5;
    json_num(line, "r", r);
    g.r = r;
    return !g.base.empty();
}

// replay the "position" command (logic copied from uci.cpp:position(), NANOHA branch)
static const char* LEARN_STARTFEN = "lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL b - 1";

static void set_position(Position& pos, const Game& g, StateListPtr& States) {
    States = StateListPtr(new deque<StateInfo>(1));
    string fen;
    if (g.base.compare(0, 8, "startpos") == 0) fen = LEARN_STARTFEN;
    else if (g.base.size() > 5 && g.base.compare(0, 5, "sfen ") == 0) fen = g.base.substr(5);
    else fen = LEARN_STARTFEN;
    pos.set(fen, &States->back(), Threads.main());
}

// --------------------------------------------------------- AdaGrad apply

struct GradMap {
    unordered_map<uint64_t, double> m;
    size_t samples = 0;
    inline void add(uint64_t id, double g) { m[id] += g; }
};

static void apply_adagrad(GradMap& gm) {
    vector<uint64_t> ids;
    ids.reserve(gm.m.size());
    for (auto& kv : gm.m) ids.push_back(kv.first);
    sort(ids.begin(), ids.end());          // deterministic apply order
    const double n = (double)max<size_t>(1, gm.samples);
    for (uint64_t id : ids) {
        const double g = gm.m[id] / n;
        uint64_t lin = id & ((1ULL << TBL_SHIFT) - 1);
        const uint64_t tbl = id >> TBL_SHIFT;
        float* G; float* res;
        int* intp = nullptr; short* shortp = nullptr;
        if (tbl == TBL_KK)       { G = &g_gKk[0];  res = &g_resKk[0];  intp = g_kk; }
        else if (tbl == TBL_KKP) { G = &g_gKkp[0]; res = &g_resKkp[0]; intp = g_kkp; }
        else if (tbl == TBL_KPP) { G = &g_gKpp[0]; res = &g_resKpp[0]; shortp = g_kpp; }
        else continue;
        G[lin] += (float)(g * g);
        const double step = g_lr * g / sqrt((double)G[lin] + g_eps);
        res[lin] += (float)(-step);
        double v = res[lin];
        if (v > 32767.0) v = 32767.0;
        if (v < -32768.0) v = -32768.0;
        const long long d = lrint(v);
        res[lin] = (float)(v - (double)d);
        if (d == 0) continue;
        // the tables interleave the two views: view0 sits at flat index 2*lin
        const size_t tidx = (size_t)lin * 2;
        if (intp) {
            intp[tidx] += (int)d;
        } else {
            int nv = (int)shortp[tidx] + (int)d;
            if (nv > 32767) nv = 32767;
            if (nv < -32768) nv = -32768;
            shortp[tidx] = (short)nv;
        }
    }
    gm.m.clear();
    gm.samples = 0;
}

// ---------------------------------------------------------------- replay

// Replay one game and process every ply.  If gm != nullptr, accumulate
// gradients and apply AdaGrad; always accumulate the loss.
static void replay_game(Position& pos, const Game& g, StateListPtr& States,
                        GradMap* gm, double* lossSum, uint64_t* plies) {
    set_position(pos, g, States);
    Color side = pos.side_to_move();
    int ply = 0;
    while (true) {
        t_cap.ready = false;
        pos.evaluate(BLACK);                       // hook fires here
        if (t_cap.ready) {
            const Capture& c = t_cap;
            const double dBlack = 2.0 * c.sb / FV_SCALE_D;
            const double dUs = (side == BLACK ? dBlack : -dBlack);
            const double r = (side == BLACK ? g.r : 1.0 - g.r);
            const double z = g_beta * dUs;
            const double s = 1.0 / (1.0 + exp(-z));
            const double dLdz = s - r;
            const double sgn = (side == BLACK ? 1.0 : -1.0) * 2.0 / FV_SCALE_D;
            if (gm) {
                for (uint64_t id : c.idsPos) gm->add(id, dLdz * g_beta * sgn);
                for (uint64_t id : c.idsNeg) gm->add(id, -dLdz * g_beta * sgn);
                if (++gm->samples >= FLUSH_SAMPLES) apply_adagrad(*gm);
            }
            *lossSum += -r * log(max(s, 1e-12)) - (1.0 - r) * log(max(1.0 - s, 1e-12));
            ++*plies;
        }
        if (ply >= (int)g.moves.size()) break;
        string tok = g.moves[ply];
        Move m = UCI::to_move(pos, tok);
        if (m == MOVE_NONE) break;
        States->push_back(StateInfo());
        pos.do_move(m, States->back());
        side = pos.side_to_move();
        ++ply;
    }
}

// worker: process games [lo,hi) of the shuffled order
static void train_range(const vector<Game>& games, const vector<int>& order,
                        size_t lo, size_t hi, double* lossOut, uint64_t* pliesOut) {
    GradMap gm;
    StateListPtr States(new deque<StateInfo>(1));
    Position pos;
    double lossSum = 0.0;
    uint64_t plies = 0;
    for (size_t idx = lo; idx < hi; ++idx) {
        replay_game(pos, games[order[idx]], States, &gm, &lossSum, &plies);
    }
    apply_adagrad(gm);
    *lossOut = lossSum;
    *pliesOut = plies;
}

static double eval_holdout(const vector<Game>& games) {
    if (games.empty()) return -1.0;
    StateListPtr States(new deque<StateInfo>(1));
    Position pos;
    double lossSum = 0.0;
    uint64_t plies = 0;
    for (size_t i = 0; i < games.size(); ++i)
        replay_game(pos, games[i], States, nullptr, &lossSum, &plies);
    return plies ? lossSum / (double)plies : -1.0;
}

static void save_bins(const string& outdir) {
#ifdef _WIN32
    _mkdir(outdir.c_str());   // ignore EEXIST
#endif
    FILE* f;
    f = fopen((outdir + "/KK_synthesized.bin").c_str(), "wb");
    if (!f) fprintf(stderr, "[learn] WARNING: cannot write %s/KK_synthesized.bin\n", outdir.c_str());
    if (f) { fwrite(g_kk, 4, (size_t)g_nsq * g_nsq * 2, f); fclose(f); }
    f = fopen((outdir + "/KKP_synthesized.bin").c_str(), "wb");
    if (!f) fprintf(stderr, "[learn] WARNING: cannot write KKP_synthesized.bin\n");
    if (f) { fwrite(g_kkp, 4, (size_t)g_nsq * g_nsq * g_fe * 2, f); fclose(f); }
    f = fopen((outdir + "/KPP_synthesized.bin").c_str(), "wb");
    if (!f) fprintf(stderr, "[learn] WARNING: cannot write KPP_synthesized.bin\n");
    if (f) { fwrite(g_kpp, 2, (size_t)g_nsq * g_fe * g_fe * 2, f); fclose(f); }
}

// ------------------------------------------------------------------- main

int main(int argc, char* argv[]) {
    vector<string> dataFiles, validFiles;
    string outdir = "learn_out";
    string mask = "kk,kkp,kpp";
    int epochs = 2, threads = 8, maxGames = 0;
    unsigned long long seed = 1;

    for (int i = 1; i < argc; ++i) {
        string a = argv[i];
        auto next = [&]() { return (i + 1 < argc) ? string(argv[++i]) : string(); };
        if (a == "--data") dataFiles.push_back(next());
        else if (a == "--valid") validFiles.push_back(next());
        else if (a == "--outdir") outdir = next();
        else if (a == "--epochs") epochs = atoi(next().c_str());
        else if (a == "--lr") g_lr = atof(next().c_str());
        else if (a == "--beta") g_beta = atof(next().c_str());
        else if (a == "--threads") threads = atoi(next().c_str());
        else if (a == "--max-games") maxGames = atoi(next().c_str());
        else if (a == "--seed") seed = strtoull(next().c_str(), nullptr, 10);
        else if (a == "--mask") mask = next();
        else if (a == "--kkp-hand-only") g_kkpHandOnly = true;
        else { fprintf(stderr, "[learn] unknown arg: %s\n", a.c_str()); return 1; }
    }
    g_maskKk = mask.find("kk") != string::npos;
    g_maskKkp = mask.find("kkp") != string::npos;
    g_maskKpp = mask.find("kpp") != string::npos;

    fprintf(stderr, "[learn] engine init...\n");
    UCI::init(Options);
    Position::init();
    Search::init();
    Eval::init();
    Threads.init();

    g_fe = Eval::learn_fe_end();
    g_nsq = Eval::learn_nsquare();
    g_kk = Eval::kk_data();
    g_kkp = Eval::kkp_data();
    g_kpp = Eval::kpp_data();
    fprintf(stderr, "[learn] nsquare=%d fe_end=%d (expect %d x %d)\n", g_nsq, g_fe, NSQ_EXPECTED, FE_EXPECTED);
    if (g_nsq != NSQ_EXPECTED || g_fe != FE_EXPECTED) {
        fprintf(stderr, "[learn] FATAL: unexpected table layout\n");
        return 1;
    }

    const size_t kkN = (size_t)g_nsq * g_nsq;
    const size_t kkpN = (size_t)g_nsq * g_nsq * g_fe;
    const size_t kppN = (size_t)g_nsq * g_fe * g_fe;
    g_resKk.assign(kkN, 0.f);  g_gKk.assign(kkN, 0.f);
    g_resKkp.assign(kkpN, 0.f); g_gKkp.assign(kkpN, 0.f);
    g_resKpp.assign(kppN, 0.f); g_gKpp.assign(kppN, 0.f);
    fprintf(stderr, "[learn] shadow memory: KK %.0fMB, KKP %.0fMB, KPP %.0fMB (x2 for residuals)\n",
            kkN * 4.0 / 1e6, kkpN * 4.0 / 1e6, kppN * 4.0 / 1e6);

    vector<Game> train, valid;
    for (const string& fn : dataFiles) {
        FILE* fp = fopen(fn.c_str(), "rb");
        if (!fp) { fprintf(stderr, "[learn] cannot open %s\n", fn.c_str()); return 1; }
        string line;
        char buf[1 << 16];
        while (fgets(buf, sizeof(buf), fp)) {
            Game g;
            if (parse_game_line(buf, g)) {
                train.push_back(g);
                if (maxGames && train.size() >= (size_t)maxGames) break;
            }
        }
        fclose(fp);
    }
    for (const string& fn : validFiles) {
        FILE* fp = fopen(fn.c_str(), "rb");
        if (!fp) { fprintf(stderr, "[learn] cannot open %s\n", fn.c_str()); return 1; }
        char buf[1 << 16];
        while (fgets(buf, sizeof(buf), fp)) {
            Game g;
            if (parse_game_line(buf, g)) valid.push_back(g);
        }
        fclose(fp);
    }
    fprintf(stderr, "[learn] train games: %zu, holdout games: %zu\n", train.size(), valid.size());
    if (train.empty()) { fprintf(stderr, "[learn] no training data\n"); return 1; }
    fprintf(stderr, "[learn] lr=%.4g beta=%.4g mask=%s%s threads=%d epochs=%d\n",
            g_lr, g_beta, mask.c_str(), g_kkpHandOnly ? " (kkp-hand-only)" : "", threads, epochs);

    Eval::g_eval_hook = learn_hook;

    mt19937 rng((unsigned)seed);
    vector<int> order(train.size());
    for (size_t i = 0; i < order.size(); ++i) order[i] = (int)i;

    for (int ep = 1; ep <= epochs; ++ep) {
        const auto t0 = chrono::steady_clock::now();
        shuffle(order.begin(), order.end(), rng);
        const size_t W = (size_t)max(1, min(threads, (int)train.size()));
        vector<size_t> lo(W + 1);
        for (size_t w = 0; w < W; ++w) lo[w] = train.size() * w / W;
        lo[W] = train.size();
        vector<double> loss(W, 0.0);
        vector<uint64_t> plies(W, 0);
        vector<thread> ths;
        for (size_t w = 0; w < W; ++w) {
            if (lo[w] >= lo[w + 1]) continue;
            ths.emplace_back([&train, &order, lo_w = lo[w], hi_w = lo[w + 1], &loss, &plies, w]() {
                train_range(train, order, lo_w, hi_w, &loss[w], &plies[w]);
            });
        }
        for (auto& t : ths) t.join();
        double lossSum = 0.0;
        uint64_t plySum = 0;
        for (size_t w = 0; w < W; ++w) { lossSum += loss[w]; plySum += plies[w]; }
        const double meanLoss = plySum ? lossSum / (double)plySum : 0.0;
        const long long dt = (long long)chrono::duration_cast<chrono::seconds>(chrono::steady_clock::now() - t0).count();
        fprintf(stderr, "[learn] epoch %d/%d: %llds, plies %llu, train loss %.5f\n",
                ep, epochs, dt, (unsigned long long)plySum, meanLoss);
        if (!valid.empty()) {
            const double vl = eval_holdout(valid);
            fprintf(stderr, "[learn] epoch %d: holdout loss %.5f\n", ep, vl);
        }
        save_bins(outdir);
        fprintf(stderr, "[learn] checkpoint written to %s\n", outdir.c_str());
    }

    Threads.exit();
    fprintf(stderr, "[learn] done.\n");
    return 0;
}

#else
#include <cstdio>
int main() { fprintf(stderr, "build with -DLEARNER\n"); return 1; }
#endif // LEARNER
