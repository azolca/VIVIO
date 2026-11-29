// SearchMateDFPN.h -- mate solver interface for the VIVIO project (USE_DFPN).
//
// The original NanohaWCSC27a distribution ships with the mate routine
// disabled ("tsume routine disabled", see ReadMe_ja.txt) and does NOT include
// the SearchMateDFPN sources, although the USE_DFPN hooks remain in
// uci.cpp / problem.cpp / search.cpp / Makefile.vs.
// This header re-creates the interface expected by those hooks, and the
// companion SearchMateDFPN.cpp implements the solver.
//
// Algorithm: iterative-deepening AND/OR proof search with a transposition
// table (df-pn style mate search).  Tsume rules:
//   - every attacker move must give check,
//   - the attacker must not repeat a position on the current line,
//   - uchifuzume (a pawn drop that mates while a defender pawn could
//     capture the dropped pawn) is rejected as the mating move.
// (2025-11-10 azolca, VIVIO project)

#if !defined(SEARCH_MATE_DFPN_H_INCLUDED)
#define SEARCH_MATE_DFPN_H_INCLUDED

#include "types.h"

// Maximum plies of a mate line the solver can handle / return.
const int MAX_MATE_PLY = 32;

namespace MateHashDFPN {
	void Clear();     // clear (and lazily allocate) the mate hash table
	int  hashfull();  // table usage in per-mille
}

// One entry of the mate hash table (df-pn style: proof/disproof numbers
// replaced here by a WIN/FAIL flag plus the ply budget of validity).
struct MateEntryDFPN {
	Key     key;      // position key (includes the side to move)
	Move    move;     // proving move / hardest defense; MOVE_NONE if none
	int32_t depth;    // remaining plies for which the value is valid
	uint8_t flag;     // 0 empty / 1 WIN (mate proven) / 2 FAIL (refuted)
	uint8_t terminal; // 1 = defender node with no defense (immediate mate)
	uint8_t padding[2];
};

// Move/position history of the current line, used for the repetition rule.
struct HistoryMateDFPN {
	Key  keys[MAX_MATE_PLY + 2];   // position keys from the root
	Move moves[MAX_MATE_PLY + 2];  // move leading into each line node
	int  length;                   // number of plies on the line
};

class SearchMateDFPN {
public:
	// Searches a mate for the attacker `us` (must be the side to move).
	//   depth    : kept for interface compatibility (call sites pass 0)
	//   maxdepth : ply limit of the search (call sites pass MAX_MATE_PLY)
	//   m        : receives the first move of the found mate line
	//   nodes    : node budget, decremented by the visited node count
	// Returns VALUE_MATE (mate found), -VALUE_MATE (no mate within
	// maxdepth) or VALUE_ZERO (node budget exhausted / unknown).
	int Mate(const Color us, Position& pos, int depth, int maxdepth, Move& m, int& nodes);

	// Rebuilds the mate line stored in the mate hash table.  The position
	// `pos` (root of the previously solved mate) is left untouched.
	// Returns the number of written moves (attacker/defender alternating).
	int QueryResolt(const Color us, Position& pos, int depth, Move* moves);
};

#endif // !defined(SEARCH_MATE_DFPN_H_INCLUDED)
