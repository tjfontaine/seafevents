# -*- coding: utf-8 -*-
"""Turn a tree diff into identity operations: which items moved, which were deleted, added
or modified.

Pairing rules, in order (see README "Stable file ids" for the contract):

1. Exact: a deleted and an added item of the same kind with the same non-zero object id
   (same content) are one item that moved. Among several candidates the same name wins,
   then path order. Empty files and empty folders (object id all zeros) are left to rule 4.
2. Structure: a deleted folder and an added folder pair when items moved from one to the
   other (most votes first, repeated until nothing changes). This keeps the id of a folder
   that was renamed and edited inside in the same commit.
   Siblings: if no item kept its content, a deleted and an added folder in the same parent
   still pair when they are each other's only candidate and either their names differ only
   in case or at least half of the smaller folder's entry names are shared.
3. Path: inside a paired folder, an item deleted at a relative path pairs with the item
   added at the same relative path, even if its content changed (move plus edit).
4. Empty: empty files (and empty folders) pair only when unambiguous: exactly one deleted
   and one added in the whole change, or else exactly one of each in the same folder.

Moves implied by a moved ancestor (same name, parent moved to the new parent) are folded
into the ancestor's move; only the content change, if any, is kept (as a modify).
"""
import posixpath
from collections import defaultdict, Counter, namedtuple

from .differ import ZERO_OBJ_ID

Move = namedtuple('Move', 'old new is_dir obj_id content_changed')


class Plan(object):
    def __init__(self, moves, deletes, adds, modifies):
        self.moves = moves          # top-most moves only
        self.deletes = deletes      # top-most deletes only (Entry, old path)
        self.adds = adds            # every added item, parents first (Entry)
        self.modifies = modifies    # files whose content changed (Entry, new path)

    def __repr__(self):
        return 'Plan(moves=%r, deletes=%r, adds=%r, modifies=%r)' % (
            self.moves, self.deletes, self.adds, self.modifies)


def parent(p):
    return posixpath.dirname(p)


def base(p):
    return posixpath.basename(p)


def depth(p):
    return p.count('/')


def ancestors(p):
    """Proper ancestors of p, nearest first, ending with '/'."""
    out = []
    while p not in ('/', ''):
        p = parent(p)
        out.append(p)
    return out


def _exact_pairs(dels, adds):
    pairs = {}
    gd, ga = defaultdict(list), defaultdict(list)
    for k, e in dels.items():
        if e.obj_id != ZERO_OBJ_ID:
            gd[(e.is_dir, e.obj_id)].append(k)
    for k, e in adds.items():
        if e.obj_id != ZERO_OBJ_ID:
            ga[(e.is_dir, e.obj_id)].append(k)
    for g, dl in gd.items():
        al = ga.get(g)
        if not al:
            continue
        free = defaultdict(list)
        for d in sorted(dl):
            free[base(d[0])].append(d)
        rest = []
        for a in sorted(al):
            same = free.get(base(a[0]))
            if same:
                pairs[same.pop(0)] = a
            else:
                rest.append(a)
        left = sorted(d for lst in free.values() for d in lst)
        for d, a in zip(left, rest):
            pairs[d] = a
    return pairs


def plan_changes(deleted, added, modified):
    dels = {(e.path, e.is_dir): e for e in deleted}
    adds = {(e.path, e.is_dir): e for e in added}

    pairs = _exact_pairs(dels, adds)
    used_new = set(pairs.values())

    # 2. structural folder pairing
    ud = {p for (p, isd) in dels if isd and (p, True) not in pairs}
    ua = {p for (p, isd) in adds if isd and (p, True) not in used_new}
    changed = True
    while changed and ud and ua:
        changed = False
        votes = Counter()
        for (op, _), (np_, _) in pairs.items():
            po, pn = parent(op), parent(np_)
            if po in ud and pn in ua:
                votes[(po, pn)] += 1
        for (po, pn), _ in sorted(votes.items(), key=lambda kv: (-kv[1], kv[0])):
            if po in ud and pn in ua:
                pairs[(po, True)] = (pn, True)
                used_new.add((pn, True))
                ud.discard(po)
                ua.discard(pn)
                changed = True

    # 2b. sibling folders renamed in place with every child changed
    if ud and ua:
        kids_d, kids_a = defaultdict(set), defaultdict(set)
        for (p_, _) in dels:
            if parent(p_) in ud:
                kids_d[parent(p_)].add(base(p_))
        for (p_, _) in adds:
            if parent(p_) in ua:
                kids_a[parent(p_)].add(base(p_))

        def related(d, a):
            if parent(d) != parent(a):
                return False
            if base(d).lower() == base(a).lower():
                return True
            cd, ca = kids_d[d], kids_a[a]
            shared = len(cd & ca)
            return shared > 0 and 2 * shared >= min(len(cd), len(ca))

        cand_d = {d: [a for a in sorted(ua) if related(d, a)] for d in sorted(ud)}
        cand_a = defaultdict(list)
        for d, al in cand_d.items():
            for a in al:
                cand_a[a].append(d)
        for d, al in cand_d.items():
            if len(al) == 1 and len(cand_a[al[0]]) == 1:
                pairs[(d, True)] = (al[0], True)
                used_new.add((al[0], True))
                ud.discard(d)
                ua.discard(al[0])

    # 3. path pairing inside paired folders
    dirmap = {op: np_ for (op, isd), (np_, _) in pairs.items() if isd}

    def map_path(p):
        for a in ancestors(p):
            if a in dirmap:
                return dirmap[a] + p[len(a):]
        return None

    for k in sorted((k for k in dels if k not in pairs), key=lambda k: (depth(k[0]), k[0])):
        m = map_path(k[0])
        if m is not None and (m, k[1]) in adds and (m, k[1]) not in used_new:
            pairs[k] = (m, k[1])
            used_new.add((m, k[1]))
            if k[1]:
                dirmap[k[0]] = m

    # 4. empty files and folders all share the zero object id: pair them only when the
    #    pairing is unambiguous (one of each kind in the whole change, or in one folder)
    for is_dir in (False, True):
        zd = sorted(k for k, e in dels.items() if k[1] == is_dir and k not in pairs
                    and e.obj_id == ZERO_OBJ_ID)
        za = sorted(k for k, e in adds.items() if k[1] == is_dir and k not in used_new
                    and e.obj_id == ZERO_OBJ_ID)
        if len(zd) == 1 and len(za) == 1:
            found = [(zd[0], za[0])]
        else:
            byd, bya = defaultdict(list), defaultdict(list)
            for k in zd:
                byd[parent(k[0])].append(k)
            for k in za:
                bya[parent(k[0])].append(k)
            found = [(byd[p][0], bya[p][0]) for p in sorted(byd)
                     if len(byd[p]) == 1 and len(bya.get(p, ())) == 1]
        for d, a in found:
            pairs[d] = a
            used_new.add(a)
            if is_dir:
                dirmap[d[0]] = a[0]

    # 5. fold implied moves into their ancestors
    def implied(op, np_):
        po = parent(op)
        return po in dirmap and dirmap[po] == parent(np_) and base(op) == base(np_)

    moves, modifies = [], list(modified)
    for (op, isd), (np_, _) in sorted(pairs.items()):
        de, ae = dels[(op, isd)], adds[(np_, isd)]
        content_changed = (not isd) and de.obj_id != ae.obj_id
        if not implied(op, np_):
            moves.append(Move(op, np_, isd, ae.obj_id, content_changed))
        if content_changed:
            modifies.append(ae)

    rest_dels = [e for k, e in dels.items() if k not in pairs]
    del_dirs = {e.path for e in rest_dels if e.is_dir}
    deletes = sorted((e for e in rest_dels if not any(a in del_dirs for a in ancestors(e.path))),
                     key=lambda e: e.path)
    rest_adds = sorted((e for k, e in adds.items() if k not in used_new),
                       key=lambda e: (depth(e.path), e.path))
    modifies.sort(key=lambda e: e.path)
    return Plan(moves, deletes, rest_adds, modifies)
