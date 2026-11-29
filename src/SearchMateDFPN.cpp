// SearchMateDFPN.cpp -- mate solver for the VIVIO project (USE_DFPN).
//
// The original NanohaWCSC27a distribution ("tsume routine disabled") does not
// include the SearchMateDFPN sources, so this file re-implements the mate
// solver behind the existing USE_DFPN hooks:
//   - uci.cpp      : "go mate <N>" command
//   - problem.cpp  : "mate <file>" command (solve_mate)
//   - search.cpp   : global SearchMate object (unused by the normal search)
//
// Algorithm: iterative deepening over the mate length (1, 3, 5, ... plies)
// with an AND/OR proof search and a transposition table keyed by the
// position key (which includes the side to move).  OR nodes (attacker to
// move) are proven when a single checking move leads to a proven AND node;
// AND nodes (defender to move) are proven when every legal defense leads to
// a proven OR node (no defense at all means immediate checkmate, subject to
// the uchifuzume rule).  A line is refuted as soon as one refutation is
// found on the corresponding node type.
//
// Soundness notes:
//   - The depth limit is folded into the leaves: at the ply limit the
//     attacker can no longer mate, so the node is refuted.  A refutation
//     found with `k` plies remaining is valid for every budget <= k, and a
//     proof for every budget >= k; this is how the TT entries are reused
//     across deepening iterations.
//   - Repetitions: the attacker may not repeat a position of the current
//     line (a cycle only wastes plies, so cutting it preserves any mate
//     within the same budget; this makes the repetition rule sound for both
//     proofs and refutations regardless of the path stored in the TT).
//   - Uchifuzume: a pawn drop that checkmates is rejected when the defender
//     has a pawn that geometrically attacks the dropped square (the capture
//     itself is then either legal -- so the drop was not a mate anyway --
//     or illegal due to a pin, which is exactly the forbidden case).
//
// (2025-11-10 azolca, VIVIO project; ASCII-only comments for encoding safety)

#include <algorithm>
#include <vector>

#include "SearchMateDFPN.h"
#include "position.h"
#include "movegen.h"
#include "uci.h"       // Options["MateHashMB"]

using namespace std;

namespace {

	struct TimeoutException {};

	enum { MATE_PROVEN = 1, MATE_UNKNOWN = 0, MATE_REFUTED = -1 };
	enum { TT_EMPTY = 0, TT_WIN = 1, TT_FAIL = 2 };

	// the TT entry layout is exported via SearchMateDFPN.h (sizeof debug)
	typedef ::MateEntryDFPN MateTTEntry;

	vector<MateTTEntry> MateHash;
	size_t MateUsedCount = 0;

	void mate_hash_clear() {
		const size_t mb = (size_t)(int)Options["MateHashMB"];   // 64..8192
		size_t entries = (mb << 20) / sizeof(MateTTEntry);
		size_t size = 1024;
		while (size <= entries) {
			size <<= 1;
		}
		size >>= 1;                      // largest power of two <= entries
		if (size < 1024) size = 1024;
		if (MateHash.size() != size) {
			MateHash.assign(size, MateTTEntry());
		} else {
			fill(MateHash.begin(), MateHash.end(), MateTTEntry());
		}
		MateUsedCount = 0;
	}

	inline MateTTEntry& slot_of(const Key key) {
		return MateHash[key & (MateHash.size() - 1)];
	}

	inline void store(const Key key, const Move move, const int depth,
		const int flag, const bool terminal) {
		MateTTEntry& e = slot_of(key);
		if (e.flag == TT_EMPTY) ++MateUsedCount;
		e.key = key;
		e.move = move;
		e.depth = (int32_t)depth;
		e.flag = (uint8_t)flag;
		e.terminal = (uint8_t)(terminal ? 1 : 0);
	}

	// --- search state (single-threaded solver) ---
	int* NodeBudget;                 // remaining node budget (decremented)
	Color Attacker, Defender;        // colors of the two sides
	Key  PathKeys[MAX_MATE_PLY + 2]; // keys of the current line
	Move PathMoves[MAX_MATE_PLY + 2];// move leading into each line node
	Move RootBest;                   // first move of the found mate line

	inline void consume_node() {
		if (--NodeBudget < 0) throw TimeoutException();
	}

	// The attacker must not repeat a position of the current line.
	inline bool repetition_on_path(const Key key, const int depth) {
		for (int i = 0; i < depth; ++i) {
			if (PathKeys[i] == key) return true;
		}
		return false;
	}

	int search_and(Position& pos, int depth, int remaining);
	int search_or(Position& pos, int depth, int remaining);

	// Defender to move (in check).  Returns MATE_PROVEN when every defense
	// loses, MATE_REFUTED when one defense escapes, MATE_UNKNOWN when the
	// node budget ran out before the node could be resolved.
	int search_and(Position& pos, const int depth, const int remaining) {
		consume_node();
		const Key key = pos.key();
		PathKeys[depth] = key;

		MateTTEntry& e = slot_of(key);
		if (e.flag == TT_WIN  && e.depth <= remaining) return MATE_PROVEN;
		if (e.flag == TT_FAIL && e.depth >= remaining) return MATE_REFUTED;

		ExtMove evasions[MAX_MOVES];
		ExtMove* last = generate<EVASIONS>(pos, evasions);

		if (last == evasions) {
			// no legal defense: checkmate unless the mating move was an
			// illegal uchifuzume pawn drop.
			const Move attack = PathMoves[depth];
			bool uchifuzume = false;
			if (is_drop(attack) && ptype_of(attack) == FU) {
				uchifuzume = pos.is_pawn_drop_mate(Attacker, to_sq(attack));
			}
			if (uchifuzume) {
				store(key, MOVE_NONE, remaining, TT_FAIL, false);
				return MATE_REFUTED;
			}
			store(key, MOVE_NONE, remaining, TT_WIN, true);
			return MATE_PROVEN;
		}

		bool all_proven = true;
		bool saw_unknown = false;
		for (ExtMove* p = evasions; p != last; ++p) {
			const Move defense = p->move;
			StateInfo st;
			pos.do_move(defense, st);
			PathKeys[depth + 1] = pos.key();
			PathMoves[depth + 1] = defense;
			const int r = search_or(pos, depth + 1, remaining - 1);
			pos.undo_move(defense);
			if (r == MATE_REFUTED) {
				store(key, MOVE_NONE, remaining, TT_FAIL, false);
				return MATE_REFUTED;         // one escape kills the mate
			}
			if (r == MATE_UNKNOWN) {
				all_proven = false;
				saw_unknown = true;
			}
		}
		if (all_proven) {
			store(key, evasions[0].move, remaining, TT_WIN, false);
			return MATE_PROVEN;
		}
		if (saw_unknown) return MATE_UNKNOWN;
		store(key, MOVE_NONE, remaining, TT_FAIL, false);
		return MATE_REFUTED;
	}

	// Attacker to move.  Returns MATE_PROVEN when a checking move leads to
	// a proven defender node, MATE_REFUTED when all checking moves fail (or
	// none exists), MATE_UNKNOWN when the budget ran out.
	int search_or(Position& pos, const int depth, const int remaining) {
		consume_node();
		const Key key = pos.key();
		PathKeys[depth] = key;

		if (repetition_on_path(key, depth)) return MATE_REFUTED;

		MateTTEntry& e = slot_of(key);
		if (e.flag == TT_WIN  && e.depth <= remaining) return MATE_PROVEN;
		if (e.flag == TT_FAIL && e.depth >= remaining) return MATE_REFUTED;

		if (remaining <= 0) return MATE_REFUTED;   // no plies left: cannot mate

		// candidates: all legal moves that give check (tsume rule).
		// generate_check (mate.cpp) enumerates only legal checking moves,
		// handles the counter-check (evasion) case, and already excludes
		// uchifuzume pawn drops (bUchifudume flag).
		ExtMove moves[MAX_MOVES];
		bool uchifuzume_flag = false;
		ExtMove* last = (Attacker == BLACK)
		    ? pos.generate_check<BLACK>(moves, uchifuzume_flag)
		    : pos.generate_check<WHITE>(moves, uchifuzume_flag);
		if (last == 0) last = moves;      // no enemy king: cannot mate
		const int nCands = (int)(last - moves);
		if (nCands == 0) {
			store(key, MOVE_NONE, remaining, TT_FAIL, false);
			return MATE_REFUTED;         // no check available: cannot mate
		}

		bool saw_unknown = false;
		for (int i = 0; i < nCands; ++i) {
			const Move m = moves[i].move;
			StateInfo st;
			pos.do_move(m, st);
			PathKeys[depth + 1] = pos.key();
			PathMoves[depth + 1] = m;
			const int r = search_and(pos, depth + 1, remaining - 1);
			pos.undo_move(m);
			if (r == MATE_PROVEN) {
				store(key, m, remaining, TT_WIN, false);
				if (depth == 0) RootBest = m;
				return MATE_PROVEN;
			}
			if (r == MATE_UNKNOWN) saw_unknown = true;
		}
		if (saw_unknown) return MATE_UNKNOWN;
		store(key, MOVE_NONE, remaining, TT_FAIL, false);
		return MATE_REFUTED;
	}
}

// --- MateHashDFPN -----------------------------------------------------------

void MateHashDFPN::Clear() {
	if (MateHash.empty()) {
		mate_hash_clear();
	} else {
		fill(MateHash.begin(), MateHash.end(), MateTTEntry());
		MateUsedCount = 0;
	}
}

int MateHashDFPN::hashfull() {
	if (MateHash.empty()) return 0;
	return (int)(MateUsedCount * 1000 / MateHash.size());
}

// --- SearchMateDFPN ---------------------------------------------------------

int SearchMateDFPN::Mate(const Color us, Position& pos, int /*depth*/,
	const int maxdepth, Move& m, int& nodes) {
	m = MOVE_NONE;
	if (pos.in_check()) return -VALUE_MATE;   // attacker king is attacked

	Attacker = us;
	Defender = ~us;
	NodeBudget = &nodes;
	if (MateHash.empty()) mate_hash_clear();  // callers usually Clear() first

	RootBest = MOVE_NONE;
	PathKeys[0] = pos.key();
	PathMoves[0] = MOVE_NONE;
	try {
		for (int target = 1; target <= maxdepth; target += 2) {
			const int r = search_or(pos, 0, target);
			if (r == MATE_PROVEN) {
				m = RootBest;
				return VALUE_MATE;
			}
			if (r == MATE_UNKNOWN) return VALUE_ZERO;  // budget exhausted
		}
	} catch (TimeoutException&) {
		return VALUE_ZERO;
	}
	return -VALUE_MATE;   // no mate within maxdepth
}

int SearchMateDFPN::QueryResolt(const Color us, Position& pos, int depth, Move* moves) {
	(void)us;
	(void)depth;
	int num = 0;
	int nPlayed = 0;
	StateInfo states[MAX_MATE_PLY + 2];
	Move played[MAX_MATE_PLY + 2];

	for (;;) {
		MateTTEntry& e = slot_of(pos.key());
		if (e.flag != TT_WIN || e.move == MOVE_NONE || num >= MAX_MATE_PLY) break;
		const Move attack = e.move;
		moves[num++] = attack;
		pos.do_move(attack, states[nPlayed]);
		played[nPlayed++] = attack;

		MateTTEntry& d = slot_of(pos.key());
		if (d.terminal) break;                       // mating move: line done
		if (d.flag != TT_WIN || d.move == MOVE_NONE) break;
		const Move defense = d.move;
		moves[num++] = defense;
		pos.do_move(defense, states[nPlayed]);
		played[nPlayed++] = defense;
	}
	// restore the position for the caller
	for (int i = nPlayed - 1; i >= 0; --i) pos.undo_move(played[i]);
	return num;
}
