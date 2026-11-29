// VIVIO learning extension (proposal 8, azolca).
// This header is included by evaluate_twig.cpp ONLY when LEARNER is defined;
// the normal engine build is completely unaffected.
#ifndef LEARN_HOOK_H_INCLUDED
#define LEARN_HOOK_H_INCLUDED

#ifdef LEARNER

#include <functional>
#include "types.h"

namespace Eval {

// Invoked at the end of Position::evaluate() with the evaluation feature
// list and the raw score components:
//   list0/list1 : Apery-style eval feature indices (nlist entries)
//   nlist       : number of entries (always NLIST == 38)
//   sq_bk/sq_wk : king squares used for KK/KKP indexing
//   us          : the side the evaluation was requested for
//   scoreBoard  = p[0][0] - p[1][0] + p[2][0]  (black-perspective part;
//                 includes the MATERIAL*FV_SCALE constant, see material)
//   scoreTurn   = p[0][1] + p[1][1] + p[2][1]  (hand-correction part)
//   material    = st->material, the black-positive material balance in cp;
//                 scoreBoard contains material*FV_SCALE
//   eval(us)    = (+-scoreBoard + scoreTurn) / FV_SCALE
// The learner may swap the function pointer in/out to capture features.
extern std::function<void(const int*, const int*, int, int, int, Color, int, int, int)> g_eval_hook;

// Raw pointers into the evaluation tables (view [0], [1] interleaved):
int* kk_data();      // KK[81][81]              -> int[81*81*2]
int* kkp_data();     // KKP[81][81][fe_end]     -> int[81*81*fe_end*2]
short* kpp_data();   // KPP[81][fe_end][fe_end] -> short[81*fe_end*fe_end*2]
int learn_fe_end();
int learn_nsquare();

} // namespace Eval

#endif // LEARNER

#endif // LEARN_HOOK_H_INCLUDED
