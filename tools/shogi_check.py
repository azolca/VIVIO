# -*- coding: utf-8 -*-
# 独立実装: 局面構築 + 合法手全生成 (エンジンとは別実装で検証)
import sys, io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

def startpos():
    b = [[None]*9 for _ in range(9)]  # b[dan-1][file-1] -> (owner, kind, prom)
    back = ["L","N","S","G","K","G","S","N","L"]
    for i,k in enumerate(back):
        b[0][i] = (1,k,False); b[8][i] = (0,k,False)
    b[1][1] = (1,"B",False); b[1][7] = (1,"R",False)
    b[7][1] = (0,"R",False); b[7][7] = (0,"B",False)
    for i in range(9):
        b[2][i] = (1,"P",False); b[6][i] = (0,"P",False)
    return b

USI_R = lambda c: ord(c)-ord('a')+1   # 'a'..'i' -> dan 1..9
USI_F = lambda c: ord(c)-ord('0')     # '1'..'9' -> file 1..9

def parse_usi(m):
    if "*" in m:
        p, d = m[0], m[2:]
        return (None, (USI_F(d[0]), USI_R(d[1])), False, p)
    src = (USI_F(m[0]), USI_R(m[1])); dst = (USI_F(m[2]), USI_R(m[3]))
    promo = len(m) > 4 and m[4] == "+"
    return (src, dst, promo, None)

class Pos:
    def __init__(self):
        self.b = startpos()
        self.hand = [dict.fromkeys("PLNSGBR",0), dict.fromkeys("PLNSGBR",0)]
        self.side = 0
    def clone(self):
        import copy
        return copy.deepcopy(self)

    @classmethod
    def from_sfen(cls, sfen):
        """Minimal SFEN parser (board/hands/side) matching this Pos layout."""
        self = cls()
        fields = sfen.split()
        rows = fields[0].split("/")
        assert len(rows) == 9, "expected 9 ranks: " + fields[0]
        for r in range(9):          # start from a clean board
            for f in range(9):
                self.b[r][f] = None
        # rows[0] is the top of the diagram (= rank 1, gote's home), matching
        # startpos() where b[0] holds owner-1 (gote) pieces.
        # SFEN rows: leftmost char = file 9 (matching the engine's diagram),
        # ranks top-down (row i -> rank i+1 -> b[i]).
        for i, row in enumerate(rows):
            r = i + 1
            f = 9
            prom = False
            for ch in row:
                if ch == "+":
                    prom = True
                    continue
                if ch.isdigit():
                    for _ in range(int(ch)):
                        self.b[r - 1][f - 1] = None
                        f -= 1
                    prom = False
                    continue
                owner = 0 if ch.isupper() else 1
                kind = ch.upper()
                assert kind in "PLNSGBRK", "unknown piece " + ch
                self.b[r - 1][f - 1] = (owner, kind, prom)
                f -= 1
                prom = False
        if len(fields) > 1:
            self.side = 0 if fields[1] == "b" else 1
        for h in self.hand:
            for k in h:
                h[k] = 0
        if len(fields) > 2 and fields[2] != "-":
            f2 = fields[2]
            i = 0
            while i < len(f2):
                cnt = 1
                if f2[i].isdigit():
                    cnt = int(f2[i])
                    i += 1
                ch = f2[i]
                i += 1
                if ch == "+":       # promoted piece in hand: treat as base piece
                    ch = f2[i]
                    i += 1
                owner = 0 if ch.isupper() else 1
                self.hand[owner][ch.upper()] += cnt
        return self

    def apply(self, m):
        src, dst, promo, drop = parse_usi(m)
        f_, r_ = dst
        if src:
            f, r = src
            piece = self.b[r-1][f-1]
            self.b[r-1][f-1] = None
            owner, kind, _ = piece
            cap = self.b[r_-1][f_-1]
            if cap:
                ck = cap[1]
                self.hand[owner][ck] += 1
            self.b[r_-1][f_-1] = (owner, kind, True) if promo else piece
        else:
            self.hand[self.side][drop] -= 1
            self.b[r_-1][f_-1] = (self.side, drop, False)
        self.side ^= 1

GOLD_B = [(0,-1),(-1,-1),(1,-1),(-1,0),(1,0),(0,1)]
GOLD_W = [(0,1),(-1,1),(1,1),(-1,0),(1,0),(0,-1)]
KING  = [(-1,-1),(-1,0),(-1,1),(0,-1),(0,1),(1,-1),(1,0),(1,1)]
BISH  = [(-1,-1),(-1,1),(1,-1),(1,1)]
ROOK  = [(-1,0),(1,0),(0,-1),(0,1)]

def gen_moves_from(b, f, r, out):
    owner, kind, prom = b[r-1][f-1]
    d = -1 if owner==0 else 1
    mv = []
    if kind in ("P","L","N","S") and prom: mv = [(df,dr) for df,dr in (GOLD_B if owner==0 else GOLD_W)]
    elif kind=="P": mv = [(0,d)]
    elif kind=="L": mv = [(0,d,9)]
    elif kind=="N": mv = [(-1,2*d),(1,2*d)]
    elif kind=="S" and not prom: mv = [(0,d),(-1,d),(1,d),(-1,-d),(1,-d)]
    elif kind=="B" and not prom: mv = [(df,dr,9) for df,dr in BISH]
    elif kind=="R" and not prom: mv = [(df,dr,9) for df,dr in ROOK]
    elif kind in ("B","R"):  # 馬/龍
        for df,dr in (BISH if kind=="B" else ROOK): mv.append((df,dr,9))
        for df,dr in KING: mv.append((df,dr))
    elif kind=="K": mv = [(df,dr) for df,dr in KING]
    else:  # 金系
        mv = [(df,dr) for df,dr in (GOLD_B if owner==0 else GOLD_W)]
    for item in mv:
        steps = item[2] if len(item)>2 else 1
        df, dr = item[0], item[1]
        for s in range(1,steps+1):
            nf, nr = f+df*s, r+dr*s
            if not (1<=nf<=9 and 1<=nr<=9): break
            t = b[nr-1][nf-1]
            if t and t[0]==owner: break
            out.append((f,r,nf,nr))
            if t: break

def find_king(b, owner):
    for r in range(1,10):
        for f in range(1,10):
            t = b[r-1][f-1]
            if t and t[0]==owner and t[1]=="K": return (f,r)
    return None

def is_attacked(b, tf, tr, by_owner):
    tmp = []
    for r in range(1,10):
        for f in range(1,10):
            t = b[r-1][f-1]
            if t and t[0]==by_owner:
                gen_moves_from(b, f, r, tmp)
    return any(mv[2]==tf and mv[3]==tr for mv in tmp)

def legal_moves(pos):
    owner = pos.side
    out = []
    b = pos.b
    for r in range(1,10):
        for f in range(1,10):
            t = b[r-1][f-1]
            if not t or t[0]!=owner: continue
            cand = []; gen_moves_from(b, f, r, cand)
            for (sf,sr,tf,tr) in cand:
                piece = b[sr-1][sf-1]
                _, kind, prom = piece
                promos = [False]
                if kind in ("P","L","N","S","B","R") and not prom:
                    if (owner==0 and (sr<=3 or tr<=3)) or (owner==1 and (sr>=7 or tr>=7)):
                        promos.append(True)
                        # 強制成り: 歩/香が最終段、桂が最終2段に入る場合は成りのみ
                        if kind in ("P","L") and tr in (1,9):
                            promos = [True]
                        if kind=="N" and tr in ((1,2) if owner==0 else (8,9)):
                            promos = [True]
                for pr in promos:
                    b[sr-1][sf-1] = None
                    saved = b[tr-1][tf-1]
                    b[tr-1][tf-1] = (owner, kind, prom or pr)
                    ok = not is_attacked(b, *find_king(b, owner), by_owner=1-owner)
                    b[tr-1][tf-1] = saved
                    b[sr-1][sf-1] = piece
                    if ok:
                        out.append(f"{sf}{'abcdefghi'[sr-1]}{tf}{'abcdefghi'[tr-1]}{'+' if pr else ''}")
    for kind in "PLNSGBR":
        if pos.hand[owner][kind]==0: continue
        for tr in range(1,10):
            for tf in range(1,10):
                if b[tr-1][tf-1]: continue
                if kind=="P":
                    if any(b[rr-1][tf-1]==(owner,"P",False) for rr in range(1,10)): continue
                    if (owner==0 and tr==1) or (owner==1 and tr==9): continue
                if kind=="L" and ((owner==0 and tr==1) or (owner==1 and tr==9)): continue
                if kind=="N" and ((owner==0 and tr<=2) or (owner==1 and tr>=8)): continue
                b[tr-1][tf-1] = (owner,kind,False)
                pos.hand[owner][kind] -= 1
                ok = not is_attacked(b, *find_king(b, owner), by_owner=1-owner)
                if ok and kind=="P":
                    if is_pawn_drop_mate(pos, owner, tf, tr): ok = False
                b[tr-1][tf-1] = None
                pos.hand[owner][kind] += 1
                if ok:
                    out.append(f"{kind}*{tf}{'abcdefghi'[tr-1]}")
    return out

def is_pawn_drop_mate(pos, owner, tf, tr):
    # 歩を (tf,tr) に打った後、相手の全応手で玉を逃れられなければ詰み
    opp = 1-owner
    kf, kr = find_king(pos.b, opp)
    d = -1 if owner==0 else 1
    if not (kf==tf and kr == tr-d): return False
    b = pos.b
    # 駒の応手 (取り・逃げ・合い)
    for r in range(1,10):
        for f in range(1,10):
            t = b[r-1][f-1]
            if t and t[0]==opp:
                cand=[]; gen_moves_from(b,f,r,cand)
                for (sf,sr,xf,xr) in cand:
                    piece = b[sr-1][sf-1]
                    b[sr-1][sf-1]=None; saved=b[xr-1][xf-1]
                    b[xr-1][xf-1]=piece
                    ok = not is_attacked(b,*find_king(b,opp),by_owner=owner)
                    b[xr-1][xf-1]=saved; b[sr-1][sf-1]=piece
                    if ok: return False
    for kind in "PLNSGBR":
        if pos.hand[opp][kind]==0: continue
        for xr in range(1,10):
            for xf in range(1,10):
                if b[xr-1][xf-1]: continue
                if kind=="P" and any(b[rr-1][xf-1]==(opp,"P",False) for rr in range(1,10)): continue
                b[xr-1][xf-1]=(opp,kind,False); pos.hand[opp][kind]-=1
                ok = not is_attacked(b,*find_king(b,opp),by_owner=owner)
                b[xr-1][xf-1]=None; pos.hand[opp][kind]+=1
                if ok: return False
    return True

# --- main (単独実行時のみ) ---
if __name__ == "__main__":
    # 同フォルダの game_moves.txt (空白区切りのUSI指手列) を読み込む
    import os as _os
    pos = Pos()
    if _os.path.exists("game_moves.txt"):
        for m in open("game_moves.txt").read().split():
            pos.apply(m)
        print("side to move:", "後手" if pos.side else "先手")
        lm = legal_moves(pos)
        print("legal moves:", len(lm))
        print(" ".join(sorted(lm)))
