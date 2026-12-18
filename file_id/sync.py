# -*- coding: utf-8 -*-
"""The file id engine: bring a library's ids up to its HEAD, fill ids on read, page the
change log, resolve an id.

Every write happens under a per-library lock (MySQL GET_LOCK, shared by seafevents and
Seahub) and in one transaction together with the library's processed commit id, so
processing is idempotent and can be triggered from anywhere: the repo-update event, a
listing, the change feed, the backfill. Each run diffs the last processed commit against
the current HEAD (not the event's commit against its parent), so lost events, several
commits pushed at once, merge commits and "revert library" are all handled the same way.

`backend` is an object with get_head, get_root, get_parent_root, list_dir and get_dir_id
(see SeafileBackend; the tests use a fake one).
"""
import logging
import re
from collections import namedtuple

from . import store
from .differ import diff_trees, BudgetExceeded, ZERO_OBJ_ID
from .planner import plan_changes, ancestors, base, depth

logger = logging.getLogger(__name__)

Result = namedtuple('Result', 'status commit_id changes')

DEFAULT_LIMIT = 500
MAX_CHANGES_LIMIT = 1000
UUID_RE = re.compile(r'^[0-9a-f]{32}$')


# ---------------------------------------------------------------- catch-up

def catch_up(conn, backend, repo_id, budget=None, lock_timeout=60):
    """Process everything between the last processed commit and HEAD.

    status: current (nothing to do), processed, reset (old history unreadable: clients must
    re-list), started (first sight of the library, nothing to diff), missing (no such
    library), busy (lock not acquired in time). Raises BudgetExceeded (after rolling back)
    if the change is larger than `budget` entries.
    """
    if not store.acquire(conn, repo_id, lock_timeout):
        return Result('busy', None, 0)
    try:
        return _catch_up_locked(conn, backend, repo_id, budget)
    finally:
        store.release(conn, repo_id)


def _catch_up_locked(conn, backend, repo_id, budget):
    head = backend.get_head(repo_id)
    if head is None:
        return Result('missing', None, 0)
    state = store.get_state(conn, repo_id)
    if state is not None and state[0] == head:
        return Result('current', head, 0)
    try:
        if state is not None:
            old_root = backend.get_root(repo_id, state[0])
            if old_root is None:
                logger.warning('file id: commit %s of %s unreadable, emitting reset',
                               state[0], repo_id)
                store.add_changes(conn, repo_id, head, [{'op': 'reset', 'is_dir': True,
                                                         'path': '/'}])
                store.set_state(conn, repo_id, head)
                conn.commit()
                return Result('reset', head, 1)
        else:
            old_root = backend.get_parent_root(repo_id, head)
            if old_root is None:
                store.set_state(conn, repo_id, head)
                conn.commit()
                return Result('started', head, 0)
        new_root = backend.get_root(repo_id, head)
        deleted, added, modified = diff_trees(lambda d: backend.list_dir(repo_id, d),
                                              old_root, new_root, budget=budget)
        plan = plan_changes(deleted, added, modified)
        changes = apply_plan(conn, repo_id, head, plan)
        store.add_changes(conn, repo_id, head, changes)
        store.set_state(conn, repo_id, head)
        conn.commit()
        return Result('processed', head, len(changes))
    except BudgetExceeded:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise


def _translate(path, lifts):
    """Where the row for `path` is after the lifts (deepest lifted ancestor wins)."""
    best = None
    for old, lifted in lifts:
        if path.startswith(old + '/') and (best is None or len(old) > len(best[0])):
            best = (old, lifted)
    return best[1] + path[len(best[0]):] if best else path


def _change(op, path, file_uuid, is_dir, entry=None, old_path=None, reason=None):
    c = {'op': op, 'path': path, 'uuid': file_uuid, 'is_dir': bool(is_dir),
         'old_path': old_path, 'reason': reason}
    if entry is not None and not is_dir:
        c.update({'obj_id': entry.obj_id, 'size': entry.size, 'mtime': entry.mtime})
    return c


def apply_plan(conn, repo_id, commit_id, plan):
    """Apply a Plan to tags_fileuuidmap; return the change-log entries, in client order:
    moves, deletes, adds (parents first), modifies."""
    out_moves, out_deletes, out_supersedes = [], [], []

    def park(path, is_dir, reason, obj_id=None, src=None):
        token = store.new_token()
        own, moved = store.move_item(conn, repo_id, src or path,
                                     store.park_path('deleted', token), is_dir)
        u = own[0] if own else None
        if own or moved:
            store.add_tombstone(conn, repo_id, path, is_dir, obj_id, u, token, reason, commit_id)
        if reason == 'superseded':
            for x in own:
                out_supersedes.append(_change('delete', path, x, is_dir, reason='superseded'))
        return u

    def supersede(path, is_dir):
        # Rows already at a target path are stale (left by upstream before tracking, or
        # created by a Seahub feature racing this run): the item arriving wins.
        park(path, is_dir, 'superseded')

    moves = []
    for mv in plan.moves:
        if not store.representable(conn, mv.new):
            # cannot be stored at its new name: treat as deleted
            plan.deletes.append(_Del(mv.old, mv.is_dir, None))
        else:
            moves.append(mv)

    # 1. lift moved items out of the way, deepest first
    lifts = []
    for mv in sorted(moves, key=lambda m: (-depth(m.old), m.old)):
        lifted = store.park_path('moving', store.new_token())
        own, moved = store.move_item(conn, repo_id, mv.old, lifted, mv.is_dir)
        lifts.append((mv.old, lifted, mv, bool(own or moved)))

    # 2. park deleted items
    for e in sorted(plan.deletes, key=lambda e: e.path):
        src = _translate(e.path, [(o, l) for o, l, _, _ in lifts])
        u = park(e.path, e.is_dir, 'deleted', obj_id=e.obj_id, src=src)
        out_deletes.append(_change('delete', e.path, u, e.is_dir))

    # 3. land moved items, shallowest first
    for old, lifted, mv, had_rows in sorted(lifts, key=lambda x: (depth(x[2].new), x[2].new)):
        if had_rows:
            supersede(mv.new, mv.is_dir)
            store.move_item(conn, repo_id, lifted, mv.new, mv.is_dir)
        # else: nothing was at the old path; rows already at the new path (moved there by
        # someone else, e.g. an older seafevents' rename tracking) are this item's rows

    # 4. restores: an added item with a tombstone at the same path and the same content
    reattached = set()
    for e in plan.adds:
        if any(a in reattached for a in ancestors(e.path)):
            continue
        tb = store.find_tombstone(conn, repo_id, e.path, e.is_dir, e.obj_id)
        if tb:
            tid, token = tb
            supersede(e.path, e.is_dir)
            store.move_item(conn, repo_id, store.park_path('deleted', token), e.path, e.is_dir)
            store.delete_tombstone(conn, tid)
            if e.is_dir:
                reattached.add(e.path)

    # 5. every arriving item gets a row
    need = [(m.new, m.is_dir) for m in moves] + [(e.path, e.is_dir) for e in plan.adds] + \
           [(e.path, False) for e in plan.modifies]
    found = store.lookup_paths(conn, repo_id, need)
    missing = list(dict.fromkeys(k for k in need if k not in found))
    found.update(store.insert_rows(conn, repo_id, missing))

    for mv in sorted(moves, key=lambda m: (depth(m.new), m.new)):
        out_moves.append(_change('move', mv.new, found.get((mv.new, mv.is_dir)), mv.is_dir,
                                 old_path=mv.old))
    out_adds = [_change('add', e.path, found.get((e.path, e.is_dir)), e.is_dir, entry=e)
                for e in plan.adds]
    out_mods = [_change('modify', e.path, found.get((e.path, False)), False, entry=e)
                for e in plan.modifies]
    return out_moves + out_supersedes + out_deletes + out_adds + out_mods


class _Del(namedtuple('_Del', 'path is_dir obj_id')):
    pass


# ---------------------------------------------------------------- read paths

def lookup(conn, repo_id, parent_dir, entries):
    """{(name, is_dir): uuid} for entries of one folder that already have an id."""
    keys = {(store.join_path(parent_dir, n), bool(d)): (n, bool(d)) for n, d in entries}
    found = store.lookup_paths(conn, repo_id, list(keys))
    return {keys[k]: u for k, u in found.items()}


def ensure(conn, backend, repo_id, parent_dir, entries, budget=2000, lock_timeout=2):
    """Ids for entries of one folder, creating missing ones (create-on-read).

    Returns ({(name, is_dir): uuid}, complete). Missing ids are created only for entries
    that exist at the processed commit, after catching up (bounded by `budget`), so a row
    is never created for a path that is about to be renamed or deleted. If the lock is busy
    or the pending change is too large, returns what exists with complete=False; the
    background handler fills the rest.
    """
    entries = [(n, bool(d)) for n, d in entries]
    found = lookup(conn, repo_id, parent_dir, entries)
    if len(found) == len(set(entries)):
        return found, True
    if not store.acquire(conn, repo_id, lock_timeout):
        return found, False
    try:
        try:
            r = _catch_up_locked(conn, backend, repo_id, budget)
        except BudgetExceeded:
            return lookup(conn, repo_id, parent_dir, entries), False
        if r.status == 'missing':
            return found, False
        found = lookup(conn, repo_id, parent_dir, entries)
        missing = [k for k in entries if k not in found]
        if missing:
            state = store.get_state(conn, repo_id)
            dir_id = backend.get_dir_id(repo_id, state[0], parent_dir) if state else None
            present = set()
            if dir_id:
                present = {(e.name, bool(e.is_dir)) for e in backend.list_dir(repo_id, dir_id)}
            make = [(store.join_path(parent_dir, n), d) for n, d in missing if (n, d) in present]
            created = store.insert_rows(conn, repo_id, make)
            conn.commit()
            for (path, d), u in created.items():
                found[(base(path), d)] = u
        return found, len(found) == len(set(entries))
    finally:
        store.release(conn, repo_id)


def _in_prefix(path, prefix):
    return path is not None and (path == prefix or path.startswith(prefix + '/'))


def _strip(path, prefix):
    return path[len(prefix):] or '/'


def _filter_prefix(c, prefix):
    """Translate one change of an origin library into the view of a shared sub-folder."""
    if c['op'] == 'reset':
        return c
    if c['op'] == 'move':
        new_in, old_in = _in_prefix(c['path'], prefix), _in_prefix(c['old_path'], prefix)
        if new_in and c['path'] == prefix or old_in and c['old_path'] == prefix:
            return None
        if new_in and old_in:
            return dict(c, path=_strip(c['path'], prefix), old_path=_strip(c['old_path'], prefix))
        if old_in:
            return dict(c, op='delete', path=_strip(c['old_path'], prefix), old_path=None)
        if new_in:
            return dict(c, op='add', path=_strip(c['path'], prefix), old_path=None)
        return None
    if _in_prefix(c['path'], prefix) and c['path'] != prefix:
        return dict(c, path=_strip(c['path'], prefix))
    return None


def changes(conn, backend, repo_id, since=None, limit=DEFAULT_LIMIT, path_prefix=None,
            catch_up_first=True, budget=2000, lock_timeout=1):
    """One page of the id-level change log of a library.

    since=None returns no changes and the current cursor (start here after a full listing).
    `path_prefix` restricts and re-roots the log for a shared sub-folder (virtual library).
    """
    if catch_up_first and backend is not None:
        try:
            catch_up(conn, backend, repo_id, budget=budget, lock_timeout=lock_timeout)
        except BudgetExceeded:
            pass
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_CHANGES_LIMIT))
    state = store.get_state(conn, repo_id)
    processed = state[0] if state else None
    pruned = state[1] if state else 0
    head = backend.get_head(repo_id) if backend is not None else None
    res = {'limit': limit, 'processed_commit_id': processed, 'head_commit_id': head,
           'caught_up': processed is not None and processed == head,
           'reset_required': False, 'has_more': False, 'changes': []}
    if since is None:
        res['cursor'] = store.max_change_id(conn, repo_id)
        return res
    since = int(since)
    if since < pruned:
        res['reset_required'] = True
        res['cursor'] = store.max_change_id(conn, repo_id)
        return res
    rows = store.read_changes(conn, repo_id, since, limit + 1)
    res['has_more'] = len(rows) > limit
    rows = rows[:limit]
    out = []
    for (seq, commit_id, op, u, is_dir, path, old_path, obj_id, size, mtime, reason) in rows:
        c = {'seq': seq, 'commit_id': commit_id, 'op': op, 'uuid': u, 'is_dir': bool(is_dir),
             'path': path, 'old_path': old_path, 'superseded': reason == 'superseded'}
        if op in ('add', 'modify') and not is_dir:
            c.update({'obj_id': obj_id, 'size': size, 'mtime': mtime})
        if path_prefix and path_prefix != '/':
            c = _filter_prefix(c, path_prefix)
        if c is not None:
            out.append(c)
    res['changes'] = out
    res['cursor'] = rows[-1][0] if rows else since
    return res


def resolve(conn, file_uuid):
    """Where an id is now: {'repo_id', 'path', 'is_dir', 'deleted'} or None.

    For a deleted item `path` is where it was when deleted. Ids of the origin library are
    returned for items inside shared sub-folders."""
    file_uuid = (file_uuid or '').replace('-', '').lower()
    if not UUID_RE.match(file_uuid):
        return None
    row = store.get_row(conn, file_uuid)
    if row is None:
        return None
    repo_id, pp, fn, is_dir = row
    if store.is_live_parent(pp):
        return {'repo_id': repo_id, 'path': store.join_path(pp, fn), 'is_dir': bool(is_dir),
                'deleted': False}
    full = store.join_path(pp, fn)
    head, _, rest = full.partition('/')          # 'deleted:<token>', 'item/...'
    token = head.partition(':')[2]
    tb = store.tombstone_by_token(conn, token)
    if tb is None:
        return None
    rest = rest[len(store.PARK_NAME):]
    return {'repo_id': tb[0], 'path': tb[1] + rest, 'is_dir': bool(is_dir), 'deleted': True}
