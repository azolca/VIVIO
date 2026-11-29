// VIVIO corpus extractor for GPU-based eval-table learning (PLAN.md 4.3).
//
// Replays self-play JSONL games with the ENGINE's own feature extraction
// (LEARNER hook, same as learn_main.cpp) and writes one fixed-size record
// per intermediate position (164 bytes):
//
//   u8 sq_bk, u8 sq_wk, u8 stm(0=B,1=W), u8 r_us(0=lost,1=won,2=draw),
//   u8 nlist, u8 pad[3], u16 list0[38], u16 list1[38], i32 sb, i32 material
//
// sb = engine scoreBoard (raw FV) = KK + KKP + (blackKPP - whiteKPP)
//      + material*FV_SCALE (black-positive material balance, st->material).
// The trainer must reproduce sb_pred == sb exactly (PLAN.md gate 4.6-1):
//   sb_pred = wKK[bk*81+wk]
//           + sum_i     wKKP[(bk*81+wk)*fe + list0[i]]
//           + sum_{i>j} wKPP[(bk*fe+list0[i])*fe + list0[j]]
//           - sum_{i>j} wKPP[(invwk*fe+list1[i])*fe + list1[j]]
//           + material*32
//
// Games are sharded round-robin over worker threads; every --split-th game
// (by global index) goes to the holdout shard.
//
// Usage (CWD-independent):
//   extract.exe --data-dir ../learn/dataset --outdir ../learn/corpus
//               --prior-dir ../bin --threads 32 --split 100 [--max-games N]

#ifdef LEARNER

#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <algorithm>
#include <chrono>
#include <deque>
#include <string>
#include <vector>
#ifdef _WIN32
#include <windows.h>
#include <direct.h>
#else
#include <dirent.h>
#include <sys/stat.h>
#endif

#include "position.h"
#include "thread.h"
#include "uci.h"
#include "search.h"
#include "evaluate.h"
#include "learn_hook.h"

using namespace std;

static const int    NSQ_EXPECTED = 81;
static const int    FE_EXPECTED  = 1548;
static const int    NLIST_MAX    = 38;
static const int    REC_BYTES    = 168;

static int g_fe = 0, g_nsq = 0;
static int*   g_kk  = nullptr;   // int[81*81*2]           (view0/1 interleaved)
static int*   g_kkp = nullptr;   // int[81*81*fe*2]
static short* g_kpp = nullptr;   // short[81*fe*fe*2]

// ------------------------------------------------------------ hook capture

struct Capture {
    bool ready;
    int sb, sq_bk, sq_wk, nlist, material;
    int list0[NLIST_MAX], list1[NLIST_MAX];
};
static thread_local Capture t_cap;

static void learn_hook(const int* list0, const int* list1, int nlist,
                       int sq_bk, int sq_wk, Color us, int scoreBoard, int scoreTurn, int material) {
    (void)us; (void)scoreTurn;
    Capture& c = t_cap;
    c.ready = true;
    c.sb = scoreBoard;
    c.material = material;
    c.sq_bk = sq_bk;
    c.sq_wk = sq_wk;
    c.nlist = nlist;
    const int n = nlist < NLIST_MAX ? nlist : NLIST_MAX;
    for (int i = 0; i < n; ++i) { c.list0[i] = list0[i]; c.list1[i] = list1[i]; }
    for (int i = n; i < NLIST_MAX; ++i) { c.list0[i] = 0; c.list1[i] = 0; }
}

// Reproduce scoreBoard from the captured lists with the CURRENT tables.
static long long sb_pred_of(const Capture& c) {
    const long long bk = c.sq_bk, wk = c.sq_wk;
    const long long fe = g_fe, nsq = g_nsq;
    const long long invwk = (g_nsq - 1) - c.sq_wk;
    long long s = 0;
    s += g_kk[(size_t)(bk * nsq + wk) * 2];
    for (int i = 0; i < c.nlist; ++i)
        s += g_kkp[(size_t)((bk * nsq + wk) * fe + c.list0[i]) * 2];
    for (int i = 0; i < c.nlist; ++i)
        for (int j = 0; j < i; ++j) {
            s += g_kpp[(size_t)((bk * fe + c.list0[i]) * fe + c.list0[j]) * 2];
            s -= g_kpp[(size_t)((invwk * fe + c.list1[i]) * fe + c.list1[j]) * 2];
        }
    return s;
}

// ------------------------------------------------------------- game records

struct Game {
    string base;
    vector<string> moves;
    double r;
};

static bool json_key(const string& s, const string& key, size_t& pos) {
    const string p1 = "\"" + key + "\":";
    size_t a = s.find(p1);
    if (a == string::npos) return false;
    size_t q = a + p1.size();
    if (q < s.size() && s[q] == ' ') ++q;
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

static const char* LEARN_STARTFEN = "lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL b - 1";

static void set_position(Position& pos, const Game& g, StateListPtr& States) {
    States = StateListPtr(new deque<StateInfo>(1));
    string fen;
    if (g.base.compare(0, 8, "startpos") == 0) fen = LEARN_STARTFEN;
    else if (g.base.size() > 5 && g.base.compare(0, 5, "sfen ") == 0) fen = g.base.substr(5);
    else fen = LEARN_STARTFEN;
    pos.set(fen, &States->back(), Threads.main());
}

// ------------------------------------------------------------------ stats

struct ExtractStats {
    long long games = 0, positions = 0, sbMismatch = 0, features = 0;
    int nlistMin = 1 << 30, nlistMax = 0;
};

static void write_record(FILE* out, const Capture& c, Color side, double r) {
    unsigned char rec[REC_BYTES] = {0};
    rec[0] = (unsigned char)c.sq_bk;
    rec[1] = (unsigned char)c.sq_wk;
    rec[2] = side == BLACK ? 0 : 1;
    const double rus = side == BLACK ? r : 1.0 - r;
    rec[3] = rus == 0.5 ? 2 : (rus == 1.0 ? 1 : 0);
    rec[4] = (unsigned char)c.nlist;
    for (int i = 0; i < NLIST_MAX; ++i) {
        unsigned short v0 = (unsigned short)c.list0[i];
        unsigned short v1 = (unsigned short)c.list1[i];
        memcpy(rec + 8 + i * 2, &v0, 2);
        memcpy(rec + 84 + i * 2, &v1, 2);
    }
    int sbi = c.sb;
    memcpy(rec + 160, &sbi, 4);
    int mati = c.material;
    memcpy(rec + 164, &mati, 4);
    fwrite(rec, 1, REC_BYTES, out);
}

// Replay one game, emitting one record per ply.
static void replay_game(Position& pos, const Game& g, StateListPtr& States,
                        FILE* out, ExtractStats& st) {
    set_position(pos, g, States);
    Color side = pos.side_to_move();
    int ply = 0;
    while (true) {
        t_cap.ready = false;
        pos.evaluate(BLACK);                       // hook fires here
        if (t_cap.ready) {
            const Capture& c = t_cap;
            const long long pred = sb_pred_of(c) + (long long)c.material * 32;
            ++st.positions;
            st.features += 1 + c.nlist + (long long)c.nlist * (c.nlist - 1);
            st.nlistMin = min(st.nlistMin, c.nlist);
            st.nlistMax = max(st.nlistMax, c.nlist);
            if (pred != c.sb) {
                ++st.sbMismatch;
                if (st.sbMismatch <= 3)
                    fprintf(stderr, "[extract] sb mismatch: pred=%lld sb=%d (bk=%d wk=%d nl=%d)\n",
                            pred, c.sb, c.sq_bk, c.sq_wk, c.nlist);
            }
            write_record(out, c, side, g.r);
        }
        if (ply >= (int)g.moves.size()) break;
        std::string usi = g.moves[ply];
        Move m = UCI::to_move(pos, usi);
        if (m == MOVE_NONE) break;
        States->push_back(StateInfo());
        pos.do_move(m, States->back());
        side = pos.side_to_move();
        ++ply;
    }
}

// worker: games with global index g where g % W == w
static void extract_range(const vector<Game>& games, size_t w, size_t W, int split,
                          const string& outdir, ExtractStats& st) {
    char name[512];
    snprintf(name, sizeof(name), "%s/train_w%02d.bin", outdir.c_str(), (int)w);
    FILE* ftr = fopen(name, "wb");
    snprintf(name, sizeof(name), "%s/valid_w%02d.bin", outdir.c_str(), (int)w);
    FILE* fva = fopen(name, "wb");
    if (!ftr || !fva) { fprintf(stderr, "[extract] cannot open shard files\n"); return; }
    StateListPtr States(new deque<StateInfo>(1));
    Position pos;
    for (size_t g = w; g < games.size(); g += W) {
        FILE* out = (g % (size_t)split == 0) ? fva : ftr;
        replay_game(pos, games[g], States, out, st);
        ++st.games;
    }
    fclose(ftr);
    fclose(fva);
}

// ------------------------------------------------------------------- main

int main(int argc, char* argv[]) {
    string dataDir, outdir = "corpus", priorDir = ".";
    int threads = 16, split = 100;
    long long maxGames = 0;

    for (int i = 1; i < argc; ++i) {
        string a = argv[i];
        auto next = [&]() { return (i + 1 < argc) ? string(argv[++i]) : string(); };
        if (a == "--data-dir") dataDir = next();
        else if (a == "--outdir") outdir = next();
        else if (a == "--prior-dir") priorDir = next();
        else if (a == "--threads") threads = atoi(next().c_str());
        else if (a == "--split") { string v = next(); split = max(1, atoi(v.c_str())); }
        // NB: max is the Windows macro (windows.h w/o NOMINMAX); keeping the
        // side-effecting next() out of its arguments prevents double eval.
        else if (a == "--max-games") maxGames = atoll(next().c_str());
        else { fprintf(stderr, "[extract] unknown arg: %s\n", a.c_str()); return 1; }
    }

    fprintf(stderr, "[extract] engine init...\n");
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
    fprintf(stderr, "[extract] nsquare=%d fe_end=%d\n", g_nsq, g_fe);
    Eval::g_eval_hook = learn_hook;
    if (g_nsq != NSQ_EXPECTED || g_fe != FE_EXPECTED) {
        fprintf(stderr, "[extract] FATAL: unexpected table layout\n");
        return 1;
    }

    // load the original tables from priorDir (engine loads *_synthesized.bin from CWD)
    {
        const string p = priorDir;
        FILE* f;
        size_t n;
        f = fopen((p + "/KK_synthesized.bin").c_str(), "rb");
        if (!f) { fprintf(stderr, "[extract] FATAL: %s/KK_synthesized.bin not found (use --prior-dir)\n", p.c_str()); return 1; }
        n = (size_t)g_nsq * g_nsq * 2;   fread(g_kk, 4, n, f);  fclose(f);
        f = fopen((p + "/KKP_synthesized.bin").c_str(), "rb");
        if (!f) { fprintf(stderr, "[extract] FATAL: KKP_synthesized.bin not found\n"); return 1; }
        n = (size_t)g_nsq * g_nsq * g_fe * 2;  fread(g_kkp, 4, n, f); fclose(f);
        f = fopen((p + "/KPP_synthesized.bin").c_str(), "rb");
        if (!f) { fprintf(stderr, "[extract] FATAL: KPP_synthesized.bin not found\n"); return 1; }
        n = (size_t)g_nsq * g_fe * g_fe * 2;   fread(g_kpp, 2, n, f); fclose(f);
        fprintf(stderr, "[extract] prior tables loaded from %s\n", priorDir.c_str());
    }

    // collect jsonl files
    vector<string> files;
    {
#ifdef _WIN32
        WIN32_FIND_DATAA fd;
        HANDLE h = FindFirstFileA((dataDir + "/*.jsonl").c_str(), &fd);
        if (h == INVALID_HANDLE_VALUE) { fprintf(stderr, "[extract] no .jsonl in %s\n", dataDir.c_str()); return 1; }
        do { files.push_back(dataDir + "/" + fd.cFileName); } while (FindNextFileA(h, &fd));
        FindClose(h);
#else
        DIR* d = opendir(dataDir.c_str());
        if (!d) { fprintf(stderr, "[extract] cannot open %s\n", dataDir.c_str()); return 1; }
        struct dirent* e;
        while ((e = readdir(d))) {
            string n = e->d_name;
            if (n.size() > 6 && n.compare(n.size() - 6, 6, ".jsonl") == 0)
                files.push_back(dataDir + "/" + n);
        }
        closedir(d);
#endif
        sort(files.begin(), files.end());
    }

    vector<Game> games;
    for (const string& fn : files) {
        FILE* fp = fopen(fn.c_str(), "rb");
        if (!fp) { fprintf(stderr, "[extract] cannot open %s\n", fn.c_str()); return 1; }
        char buf[1 << 16];
        while (fgets(buf, sizeof(buf), fp)) {
            Game g;
            if (parse_game_line(buf, g)) {
                games.push_back(g);
                if (maxGames && games.size() >= (size_t)maxGames) break;
            }
        }
        fclose(fp);
        if (maxGames && games.size() >= (size_t)maxGames) break;
    }
    fprintf(stderr, "[extract] games: %zu from %d files\n", games.size(), (int)files.size());
    if (games.empty()) { fprintf(stderr, "[extract] no games\n"); return 1; }

#ifdef _WIN32
    _mkdir(outdir.c_str());
#else
    mkdir(outdir.c_str(), 0755);
#endif

    const size_t W = (size_t)max(1, min(threads, (int)games.size()));
    fprintf(stderr, "[extract] extracting with %d threads, holdout = every %dth game\n", (int)W, split);
    const auto t0 = chrono::steady_clock::now();
    vector<ExtractStats> stats(W);
    vector<thread> ths;
    for (size_t w = 0; w < W; ++w)
        ths.emplace_back([&, w]() { extract_range(games, w, W, split, outdir, stats[w]); });
    for (auto& t : ths) t.join();

    ExtractStats tot;
    for (auto& s : stats) {
        tot.games += s.games; tot.positions += s.positions;
        tot.sbMismatch += s.sbMismatch; tot.features += s.features;
        tot.nlistMin = min(tot.nlistMin, s.nlistMin);
        tot.nlistMax = max(tot.nlistMax, s.nlistMax);
    }
    const long long dt = (long long)chrono::duration_cast<chrono::seconds>(chrono::steady_clock::now() - t0).count();
    fprintf(stderr, "[extract] done: %llds, games %lld, positions %lld, features %lld (%.1f/pos)\n",
            dt, tot.games, tot.positions, tot.features,
            tot.positions ? (double)tot.features / tot.positions : 0.0);
    if (tot.positions == 0) {
        fprintf(stderr, "[extract] FATAL: hook never fired - objects were built without -DLEARNER (rebuild via build_extract.bat)\n");
        Threads.exit();
        return 3;
    }
    fprintf(stderr, "[extract] nlist range [%d, %d], sb mismatches: %lld\n",
            tot.nlistMin, tot.nlistMax, tot.sbMismatch);

    // meta.json (aggregated)
    {
        const string mp = outdir + "/meta.json";
        FILE* f = fopen(mp.c_str(), "wb");
        if (f) {
            fprintf(f, "{\"nsq\":%d,\"fe\":%d,\"nlist_max\":%d,\"rec_bytes\":%d,"
                       "\"games\":%lld,\"positions\":%lld,\"features\":%lld,"
                       "\"sb_mismatch\":%lld,\"nlist_min\":%d,\"nlist_max_seen\":%d,"
                       "\"split\":%d}\n",
                    g_nsq, g_fe, NLIST_MAX, REC_BYTES, tot.games, tot.positions,
                    tot.features, tot.sbMismatch, tot.nlistMin, tot.nlistMax, split);
            fclose(f);
            fprintf(stderr, "[extract] wrote %s\n", mp.c_str());
        }
    }

    Threads.exit();
    fprintf(stderr, "[extract] done.\n");
    return tot.sbMismatch ? 2 : 0;
}

#else
#include <cstdio>
int main() { fprintf(stderr, "build with -DLEARNER\n"); return 1; }
#endif // LEARNER
