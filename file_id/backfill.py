# -*- coding: utf-8 -*-
"""One-off backfill: give every existing file and folder an id.

Safe to run while the server is in use:
  * it works one folder at a time, each under the library's lock and after catching the
    library up, and lists the folder at the processed commit, so a row is only ever created
    for an item that exists at the commit the ids are current for;
  * it only inserts missing rows; existing ids (comments, tags, smart links) are kept;
  * progress is saved after every folder (fileid_backfill), so it resumes where it stopped;
  * --rate caps the items listed per second.

Usage, inside the Seafile container:
  cd /opt/seafile/seafile-server-latest && ./seahub.sh python-env \
      python3 -m seafevents.file_id.backfill --all --rate 200
Options: --repo ID (repeatable), --all, --rate N, --restart, --max-dirs N,
         --prune-changes-days N (drop change-log entries older than N days and exit).
"""
import argparse
import logging
import sys
import time

from sqlalchemy import text

from . import store, sync

logger = logging.getLogger(__name__)


def _key(path):
    return tuple(p for p in path.split('/') if p)


def _is_prefix(a, b):
    return b[:len(a)] == a


def _get_progress(conn, repo_id):
    return conn.execute(text('SELECT last_path, done, items FROM fileid_backfill WHERE repo_id=:r'),
                        {'r': repo_id}).fetchone()


def _set_progress(conn, repo_id, cursor, done, items):
    r = conn.execute(text('UPDATE fileid_backfill SET last_path=:c, done=:d, items=:i, '
                          'updated_at=:at WHERE repo_id=:r'),
                     {'r': repo_id, 'c': cursor, 'd': bool(done), 'i': items,
                      'at': store.utcnow()})
    if r.rowcount == 0:
        conn.execute(text('INSERT INTO fileid_backfill (repo_id, last_path, done, items, '
                          'updated_at) VALUES (:r, :c, :d, :i, :at)'),
                     {'r': repo_id, 'c': cursor, 'd': bool(done), 'i': items,
                      'at': store.utcnow()})


def backfill_repo(conn, backend, repo_id, rate=None, max_dirs=None, restart=False,
                  sleep=time.sleep, clock=time.monotonic, lock_timeout=30):
    """Backfill one library. Returns a dict: repo_id, done, created, dirs, skipped."""
    prog = _get_progress(conn, repo_id)
    if prog and prog[1] and not restart:
        return {'repo_id': repo_id, 'done': True, 'created': 0, 'dirs': 0, 'skipped': True}
    cursor = None if restart or not prog else prog[0]
    total = 0 if restart or not prog else (prog[2] or 0)
    ckey = _key(cursor) if cursor is not None else None

    created = dirs = seen = 0
    slept = 0.0
    start = clock()
    stack = ['/']
    while stack:
        if max_dirs is not None and dirs >= max_dirs:
            return {'repo_id': repo_id, 'done': False, 'created': created, 'dirs': dirs,
                    'skipped': False}
        path = stack.pop()
        key = _key(path)
        done_already = ckey is not None and key <= ckey
        if done_already and not _is_prefix(key, ckey):
            continue                    # this whole subtree was finished in an earlier run
        if not store.acquire(conn, repo_id, lock_timeout):
            raise RuntimeError('library %s is busy' % repo_id)
        try:
            r = sync._catch_up_locked(conn, backend, repo_id, None)
            if r.status == 'missing':
                return {'repo_id': repo_id, 'done': False, 'created': created, 'dirs': dirs,
                        'skipped': False, 'missing': True}
            commit_id = store.get_state(conn, repo_id)[0]
            dir_id = backend.get_dir_id(repo_id, commit_id, path)
            if dir_id is None:
                continue                # gone since it was queued
            ents = backend.list_dir(repo_id, dir_id) if dir_id != sync.ZERO_OBJ_ID else []
            if not done_already:
                keys = [(store.join_path(path, e.name), bool(e.is_dir)) for e in ents]
                found = store.lookup_paths(conn, repo_id, keys)
                new = store.insert_rows(conn, repo_id, [k for k in keys if k not in found])
                created += len(new)
                total += len(new)
                _set_progress(conn, repo_id, path, False, total)
                conn.commit()
                dirs += 1
        finally:
            store.release(conn, repo_id)
        for name in sorted((e.name for e in ents if e.is_dir), reverse=True):
            stack.append(store.join_path(path, name))
        seen += len(ents)
        if rate:
            wait = seen / float(rate) - max(clock() - start, slept)
            if wait > 0:
                sleep(wait)
                slept += wait
    _set_progress(conn, repo_id, None, True, total)
    conn.commit()
    return {'repo_id': repo_id, 'done': True, 'created': created, 'dirs': dirs,
            'skipped': False}


def backfill_all(conn, backend, repos, **kw):
    out = []
    for repo in repos:
        if getattr(repo, 'is_virtual', False):
            continue                    # ids live in the origin library
        rid = getattr(repo, 'repo_id', None) or repo.id
        r = backfill_repo(conn, backend, rid, **kw)
        logger.info('file id backfill %s', r)
        out.append(r)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description='Give every existing file and folder an id.')
    ap.add_argument('--repo', action='append', default=[])
    ap.add_argument('--all', action='store_true')
    ap.add_argument('--rate', type=float, default=200, help='items listed per second (0: no limit)')
    ap.add_argument('--restart', action='store_true')
    ap.add_argument('--max-dirs', type=int)
    ap.add_argument('--prune-changes-days', type=int)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')

    from seaserv import seafile_api
    from seafevents.db import create_engine_from_env, Base
    from . import models  # noqa: F401
    from .backend import SeafileBackend, engine_for

    engine = engine_for(create_engine_from_env('seahub'))
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[t] for t in (
        'fileid_change', 'fileid_tombstone', 'fileid_repo_state', 'fileid_backfill')])
    with engine.connect() as conn:
        if args.prune_changes_days is not None:
            n = store.prune_changes(conn, args.prune_changes_days)
            conn.commit()
            print('pruned change log of %d libraries' % n)
            return 0
        backend = SeafileBackend()
        kw = {'rate': args.rate or None, 'restart': args.restart, 'max_dirs': args.max_dirs}
        if args.all:
            repos = seafile_api.get_repo_list(-1, -1)
        else:
            repos = [seafile_api.get_repo(r) for r in args.repo]
            if None in repos:
                print('unknown library', file=sys.stderr)
                return 2
        for r in backfill_all(conn, backend, repos, **kw):
            print(r)
    return 0


if __name__ == '__main__':
    sys.exit(main())
