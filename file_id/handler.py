# -*- coding: utf-8 -*-
"""seafevents hook: keep ids current on every repo-update event, and the entry points Seahub
calls through seafevents_api."""
import json
import logging
import os

from . import sync
from .backend import SeafileBackend, engine_for
from .differ import BudgetExceeded

logger = logging.getLogger(__name__)

_backend = None


def _get_backend():
    global _backend
    if _backend is None:
        _backend = SeafileBackend()
    return _backend


def file_id_enabled(config=None):
    """On with `[FILE ID] enabled = true` in seafevents.conf or ENABLE_FILE_ID=true."""
    if os.environ.get('ENABLE_FILE_ID', '').strip().lower() in ('1', 'true', 'yes'):
        return True
    if config is not None and config.has_option('FILE ID', 'enabled'):
        try:
            return config.getboolean('FILE ID', 'enabled')
        except ValueError:
            return False
    return False


def _origin(repo_id):
    """(origin repo id, path prefix) for a shared sub-folder, else (repo_id, None)."""
    repo = _get_backend().api.get_repo(repo_id)
    if repo is None:
        return None, None
    if repo.is_virtual:
        return repo.origin_repo_id, repo.origin_path.rstrip('/') or '/'
    return repo_id, None


def FileIdRepoUpdateHandler(config, session, msg):
    if not file_id_enabled(config):
        return
    try:
        repo_id = json.loads(msg['content']).get('repo_id')
    except Exception:
        return
    if not repo_id:
        return
    origin, _ = _origin(repo_id)
    if origin is None:
        return
    with engine_for(session.get_bind()).connect() as conn:
        r = sync.catch_up(conn, _get_backend(), origin, lock_timeout=120)
    if r.status == 'busy':
        logger.warning('file id: library %s busy, will catch up on the next event', origin)
    elif r.status not in ('current',):
        logger.debug('file id: %s %s %s changes', origin, r.status, r.changes)


# ---------------------------------------------------------------- seafevents_api

def _conn(session):
    return engine_for(session.get_bind()).connect()


def _with_origin(repo_id, parent_dir):
    origin, prefix = _origin(repo_id)
    if origin is None:
        return None, None
    if prefix and prefix != '/':
        parent_dir = prefix + (parent_dir if parent_dir != '/' else '')
    return origin, parent_dir


def file_id_lookup(session, repo_id, parent_dir, entries):
    """{(name, is_dir): uuid} for entries of a folder that already have an id."""
    origin, parent = _with_origin(repo_id, parent_dir)
    if origin is None:
        return {}
    with _conn(session) as conn:
        return sync.lookup(conn, origin, parent, entries)


def file_id_ensure(session, repo_id, parent_dir, entries, budget=2000, lock_timeout=2):
    """Ids for entries of a folder, created on read where possible: (map, complete)."""
    origin, parent = _with_origin(repo_id, parent_dir)
    if origin is None:
        return {}, False
    with _conn(session) as conn:
        return sync.ensure(conn, _get_backend(), origin, parent, entries, budget=budget,
                           lock_timeout=lock_timeout)


def file_id_changes(session, repo_id, since=None, limit=sync.DEFAULT_LIMIT):
    origin, prefix = _origin(repo_id)
    if origin is None:
        return None
    with _conn(session) as conn:
        return sync.changes(conn, _get_backend(), origin, since=since, limit=limit,
                            path_prefix=prefix)


def file_id_resolve(session, file_uuid, catch_up=True):
    with _conn(session) as conn:
        r = sync.resolve(conn, file_uuid)
        if r and catch_up:
            try:
                if sync.catch_up(conn, _get_backend(), r['repo_id'], budget=2000,
                                 lock_timeout=1).status == 'processed':
                    r = sync.resolve(conn, file_uuid)
            except BudgetExceeded:
                pass
        return r
