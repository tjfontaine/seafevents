# -*- coding: utf-8 -*-
"""Unfolded tree diff for the file id engine.

Unlike seafobj's CommitDiffer this reports every item under an added or deleted folder,
reports every deleted file even when several share content (CommitDiffer's rename pass
keeps one per object id), and does no rename detection: pairing is done in planner.py.
It can stop early when a change is larger than a budget, so request paths can refuse work
that belongs to the background handler.
"""
import posixpath
from collections import namedtuple

ZERO_OBJ_ID = '0' * 40

# One directory entry as read from an fs object.
DirEntry = namedtuple('DirEntry', 'name obj_id is_dir size mtime')
# One changed item: full path in the library.
Entry = namedtuple('Entry', 'path obj_id is_dir size mtime')


class BudgetExceeded(Exception):
    pass


def join(parent, name):
    return posixpath.join(parent, name)


def diff_trees(list_dir, root1, root2, budget=None):
    """Diff two directory trees.

    `list_dir(dir_id)` returns the DirEntry list of a directory. Returns three lists of
    Entry: (deleted, added, modified). Modified holds files whose content changed; a folder
    is never "modified" (its changes show up as changes of its items).
    """
    deleted, added, modified = [], [], []
    spent = [0]

    def charge(n=1):
        spent[0] += n
        if budget is not None and spent[0] > budget:
            raise BudgetExceeded('diff larger than %d entries' % budget)

    def ls(dir_id):
        if not dir_id or dir_id == ZERO_OBJ_ID:
            return []
        charge()
        return list_dir(dir_id)

    def walk(path, dir_id, out):
        stack = [(path, dir_id)]
        while stack:
            p, d = stack.pop()
            for e in ls(d):
                cp = join(p, e.name)
                charge()
                out.append(Entry(cp, e.obj_id, e.is_dir, e.size, e.mtime))
                if e.is_dir:
                    stack.append((cp, e.obj_id))

    if root1 == root2:
        return deleted, added, modified

    queue = [('/', root1 or ZERO_OBJ_ID, root2 or ZERO_OBJ_ID)]
    while queue:
        path, id1, id2 = queue.pop()
        old = {e.name: e for e in ls(id1)}
        new = {e.name: e for e in ls(id2)}
        for name, e1 in old.items():
            e2 = new.get(name)
            p = join(path, name)
            if e2 is None or e2.is_dir != e1.is_dir:
                charge()
                deleted.append(Entry(p, e1.obj_id, e1.is_dir, e1.size, e1.mtime))
                if e1.is_dir:
                    walk(p, e1.obj_id, deleted)
            elif e1.obj_id != e2.obj_id:
                if e1.is_dir:
                    queue.append((p, e1.obj_id, e2.obj_id))
                else:
                    charge()
                    modified.append(Entry(p, e2.obj_id, False, e2.size, e2.mtime))
        for name, e2 in new.items():
            e1 = old.get(name)
            if e1 is None or e1.is_dir != e2.is_dir:
                p = join(path, name)
                charge()
                added.append(Entry(p, e2.obj_id, e2.is_dir, e2.size, e2.mtime))
                if e2.is_dir:
                    walk(p, e2.obj_id, added)

    key = lambda e: e.path
    return sorted(deleted, key=key), sorted(added, key=key), sorted(modified, key=key)
