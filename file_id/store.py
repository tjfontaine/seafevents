# -*- coding: utf-8 -*-
"""SQL for the file id engine. Every function takes a SQLAlchemy Connection; the caller owns
the transaction.

tags_fileuuidmap is Seahub's table. Upstream creates it utf8mb3 with a case- and
accent-insensitive collation, so SQL equality on names is only a pre-filter here: every
match is re-checked exactly in Python, and updates are keyed by uuid or by the md5 of the
exact parent path. Rows are never deleted (other Seahub tables point at them); a deleted
item's rows are "parked" under a pseudo parent path that no real path can equal
(`deleted:<token>/item...`, real paths start with '/').
"""
import datetime
import hashlib
import posixpath
import threading
import uuid as uuidlib
from collections import defaultdict

from sqlalchemy import text, bindparam

T = 'tags_fileuuidmap'
CHUNK = 500
PARK_NAME = 'item'


def utcnow():
    return datetime.datetime.utcnow()


def md5_parent(repo_id, parent_path):
    parent_path = parent_path.rstrip('/') if parent_path != '/' else '/'
    return hashlib.md5((repo_id + parent_path).encode('utf-8')).hexdigest()


def md5_path(repo_id, path):
    return hashlib.md5((repo_id + '\0' + path).encode('utf-8')).hexdigest()


def split_path(path):
    return posixpath.dirname(path), posixpath.basename(path)


def join_path(parent, name):
    return posixpath.join(parent, name)


def new_token():
    return uuidlib.uuid4().hex


def park_path(prefix, token):
    return '%s:%s/%s' % (prefix, token, PARK_NAME)


def is_live_parent(parent_path):
    return parent_path.startswith('/')


def _is_mysql(conn):
    return conn.dialect.name == 'mysql'


def _like_prefix(p):
    return p.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '/%'


# ---------------------------------------------------------------- representability

_charset_cache = {}


def supports_4byte(conn):
    """Whether names outside the Basic Multilingual Plane (emoji...) can be stored."""
    if not _is_mysql(conn):
        return True
    key = str(conn.engine.url)
    if key not in _charset_cache:
        cs = conn.execute(text(
            "SELECT CHARACTER_SET_NAME FROM information_schema.COLUMNS WHERE "
            "TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:t AND COLUMN_NAME='filename'"),
            {'t': T}).scalar()
        _charset_cache[key] = (cs or '').lower() == 'utf8mb4'
    return _charset_cache[key]


def representable(conn, path):
    if len(posixpath.basename(path).encode('utf-8')) > 1024:
        return False
    if supports_4byte(conn):
        return True
    return all(ord(c) <= 0xFFFF for c in path)


# ---------------------------------------------------------------- locks

_local_locks = defaultdict(threading.Lock)
_local_guard = threading.Lock()


def lock_name(repo_id):
    return 'seafile-fileid:' + repo_id


def acquire(conn, repo_id, timeout):
    """Per-library lock, shared by seafevents and Seahub (MySQL GET_LOCK)."""
    if _is_mysql(conn):
        r = conn.execute(text('SELECT GET_LOCK(:n, :t)'),
                         {'n': lock_name(repo_id), 't': int(max(0, timeout))}).scalar()
        conn.commit()
        return r == 1
    with _local_guard:
        lk = _local_locks[repo_id]
    return lk.acquire(timeout=max(0, timeout))


def release(conn, repo_id):
    if _is_mysql(conn):
        conn.rollback()
        conn.execute(text('SELECT RELEASE_LOCK(:n)'), {'n': lock_name(repo_id)})
        conn.commit()
    else:
        _local_locks[repo_id].release()


# ---------------------------------------------------------------- tags_fileuuidmap

def lookup_paths(conn, repo_id, items):
    """{(path, is_dir): uuid} for the live rows at these exact paths (smallest uuid if
    upstream left duplicates)."""
    want = defaultdict(set)
    for path, is_dir in items:
        p, n = split_path(path)
        want[md5_parent(repo_id, p)].add((p, n, bool(is_dir)))
    out = {}
    md5s = list(want)
    stmt = text('SELECT uuid, parent_path, filename, is_dir FROM %s '
                'WHERE repo_id_parent_path_md5 IN :m' % T).bindparams(
        bindparam('m', expanding=True))
    for i in range(0, len(md5s), CHUNK):
        for u, pp, fn, isd in conn.execute(stmt, {'m': md5s[i:i + CHUNK]}):
            key = (pp, fn, bool(isd))
            md5 = md5_parent(repo_id, pp)
            if key in want.get(md5, ()):
                path = join_path(pp, fn)
                k = (path, bool(isd))
                if k not in out or u < out[k]:
                    out[k] = u
    return out


def insert_rows(conn, repo_id, items):
    """Create rows for (path, is_dir) items; returns {(path, is_dir): uuid}. Items that
    cannot be stored (see representable) are skipped."""
    out, params = {}, []
    for path, is_dir in items:
        if not representable(conn, path):
            continue
        p, n = split_path(path)
        u = new_token()
        out[(path, bool(is_dir))] = u
        params.append({'u': u, 'r': repo_id, 'm': md5_parent(repo_id, p), 'p': p, 'n': n,
                       'd': bool(is_dir)})
    for i in range(0, len(params), CHUNK):
        conn.execute(text('INSERT INTO %s (uuid, repo_id, repo_id_parent_path_md5, '
                          'parent_path, filename, is_dir) VALUES (:u, :r, :m, :p, :n, :d)' % T),
                     params[i:i + CHUNK])
    return out


def move_item(conn, repo_id, old, new, is_dir):
    """Move the rows of the item at `old` (and, for a folder, of everything under it) to
    `new`. Returns (uuids of the item's own rows, sorted; number of descendant folders
    moved)."""
    op, on = split_path(old)
    np_, nn = split_path(new)
    rows = conn.execute(text('SELECT uuid, parent_path, filename FROM %s WHERE '
                             'repo_id_parent_path_md5=:m AND is_dir=:d AND filename=:n' % T),
                        {'m': md5_parent(repo_id, op), 'd': bool(is_dir), 'n': on}).fetchall()
    own = sorted(u for u, pp, fn in rows if pp == op and fn == on)
    if own:
        stmt = text('UPDATE %s SET parent_path=:p, filename=:n, repo_id_parent_path_md5=:m '
                    'WHERE uuid IN :u' % T).bindparams(bindparam('u', expanding=True))
        conn.execute(stmt, {'p': np_, 'n': nn, 'm': md5_parent(repo_id, np_), 'u': own})
    moved = _move_descendants(conn, repo_id, old, new) if is_dir else 0
    return own, moved


def _move_descendants(conn, repo_id, old, new):
    rows = conn.execute(text("SELECT DISTINCT repo_id_parent_path_md5, parent_path FROM %s "
                             "WHERE repo_id=:r AND (parent_path=:p OR parent_path LIKE :l "
                             "ESCAPE '!')" % T),
                        {'r': repo_id, 'p': old, 'l': _like_prefix(old)}).fetchall()
    params = []
    for m, pp in rows:
        if pp == old or pp.startswith(old + '/'):
            npp = new + pp[len(old):]
            params.append({'om': m, 'p': npp, 'm': md5_parent(repo_id, npp)})
    if params:
        conn.execute(text('UPDATE %s SET parent_path=:p, repo_id_parent_path_md5=:m '
                          'WHERE repo_id_parent_path_md5=:om' % T), params)
    return len(params)


def get_row(conn, file_uuid):
    return conn.execute(text('SELECT repo_id, parent_path, filename, is_dir FROM %s '
                             'WHERE uuid=:u' % T), {'u': file_uuid}).fetchone()


# ---------------------------------------------------------------- tombstones

def add_tombstone(conn, repo_id, path, is_dir, obj_id, file_uuid, token, reason, commit_id):
    conn.execute(text('INSERT INTO fileid_tombstone (repo_id, path, path_md5, is_dir, obj_id, '
                      'uuid, park_token, reason, commit_id, created_at) VALUES (:r, :p, :pm, '
                      ':d, :o, :u, :t, :why, :c, :at)'),
                 {'r': repo_id, 'p': path, 'pm': md5_path(repo_id, path), 'd': bool(is_dir),
                  'o': obj_id, 'u': file_uuid, 't': token, 'why': reason, 'c': commit_id,
                  'at': utcnow()})


def find_tombstone(conn, repo_id, path, is_dir, obj_id):
    """Newest 'deleted' tombstone for this exact path, kind and content."""
    rows = conn.execute(text("SELECT id, path, park_token FROM fileid_tombstone WHERE "
                             "repo_id=:r AND path_md5=:pm AND is_dir=:d AND obj_id=:o AND "
                             "reason='deleted' ORDER BY id DESC"),
                        {'r': repo_id, 'pm': md5_path(repo_id, path), 'd': bool(is_dir),
                         'o': obj_id}).fetchall()
    for tid, p, token in rows:
        if p == path:
            return tid, token
    return None


def tombstone_by_token(conn, token):
    return conn.execute(text('SELECT repo_id, path, is_dir FROM fileid_tombstone '
                             'WHERE park_token=:t'), {'t': token}).fetchone()


def delete_tombstone(conn, tid):
    conn.execute(text('DELETE FROM fileid_tombstone WHERE id=:i'), {'i': tid})


# ---------------------------------------------------------------- state and change log

def get_state(conn, repo_id):
    return conn.execute(text('SELECT commit_id, pruned_seq FROM fileid_repo_state '
                             'WHERE repo_id=:r'), {'r': repo_id}).fetchone()


def set_state(conn, repo_id, commit_id):
    r = conn.execute(text('UPDATE fileid_repo_state SET commit_id=:c, updated_at=:at '
                          'WHERE repo_id=:r'), {'r': repo_id, 'c': commit_id, 'at': utcnow()})
    if r.rowcount == 0:
        conn.execute(text('INSERT INTO fileid_repo_state (repo_id, commit_id, pruned_seq, '
                          'updated_at) VALUES (:r, :c, 0, :at)'),
                     {'r': repo_id, 'c': commit_id, 'at': utcnow()})


CHANGE_COLS = ['op', 'uuid', 'is_dir', 'path', 'old_path', 'obj_id', 'size', 'mtime', 'reason']


def add_changes(conn, repo_id, commit_id, changes):
    if not changes:
        return
    now = utcnow()
    params = []
    for c in changes:
        p = {k: c.get(k) for k in CHANGE_COLS}
        p['is_dir'] = bool(p['is_dir'])
        p.update({'repo_id': repo_id, 'commit_id': commit_id, 'created_at': now})
        params.append(p)
    cols = CHANGE_COLS + ['repo_id', 'commit_id', 'created_at']
    stmt = text('INSERT INTO fileid_change (%s) VALUES (%s)' % (
        ', '.join(cols), ', '.join(':' + c for c in cols)))
    for i in range(0, len(params), CHUNK):
        conn.execute(stmt, params[i:i + CHUNK])


def read_changes(conn, repo_id, since, limit):
    return conn.execute(text('SELECT id, commit_id, op, uuid, is_dir, path, old_path, obj_id, '
                             'size, mtime, reason FROM fileid_change WHERE repo_id=:r AND id>:s '
                             'ORDER BY id LIMIT :l'),
                        {'r': repo_id, 's': since, 'l': limit}).fetchall()


def max_change_id(conn, repo_id):
    return conn.execute(text('SELECT MAX(id) FROM fileid_change WHERE repo_id=:r'),
                        {'r': repo_id}).scalar() or 0


def prune_changes(conn, older_than_days):
    """Drop change-log entries older than N days; clients behind that get reset_required."""
    cut = utcnow() - datetime.timedelta(days=older_than_days)
    rows = conn.execute(text('SELECT repo_id, MAX(id) FROM fileid_change WHERE created_at<:c '
                             'GROUP BY repo_id'), {'c': cut}).fetchall()
    for repo_id, mx in rows:
        conn.execute(text('UPDATE fileid_repo_state SET pruned_seq=:m WHERE repo_id=:r AND '
                          'pruned_seq<:m'), {'m': mx, 'r': repo_id})
    conn.execute(text('DELETE FROM fileid_change WHERE created_at<:c'), {'c': cut})
    return len(rows)
