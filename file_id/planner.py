# -*- coding: utf-8 -*-
"""Turn a tree diff into identity operations: which items moved, which were deleted, added
or modified.

Pairing rules, in order (see README "Stable file ids" for the contract):

1. Exact: a deleted and an added item of the same kind with the same non-zero object id
   (same content) are one item that moved. Among several candidates the same name wins,
   then path order. Empty files and empty folders (object id all zeros) never pair: their
   content says nothing about where they came from.
2. Structure: a deleted folder and an added folder pair when items moved from one to the
   other (most votes first, repeated until nothing changes). This keeps the id of a folder
   that was renamed and edited inside in the same commit.
3. Path: inside a paired folder, an item deleted at a relative path pairs with the item
   added at the same relative path, even if its content changed (move plus edit).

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

    # 4. fold implied moves into their ancestors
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
