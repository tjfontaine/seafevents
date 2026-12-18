# -*- coding: utf-8 -*-
import configparser
import os

import mock
from sqlalchemy import text

from seafevents.file_id import backfill, store, sync
from seafevents.file_id.handler import file_id_enabled
from seafevents.tests.file_id.fakes import FakeLibrary, FakeBackend, tree_paths

REPO = '11111111-2222-3333-4444-555555555555'


def big_tree():
    return {('d%02d' % j): {('s%d' % k): {('f%02d.txt' % i): '%d/%d/%d' % (j, k, i)
                                         for i in range(10)} for k in range(3)}
            for j in range(10)}


def commit_old(lib, tree):
    """A library with history: `tree` was committed before the latest commit, so the first
    catch-up only sees the latest change and everything else is left to the backfill."""
    lib.commit(tree)
    tree = dict(tree, **{'zz_latest.txt': 'latest'})
    lib.commit(tree)
    return tree


def live(conn):
    rows = conn.execute(text('SELECT parent_path, filename, is_dir FROM tags_fileuuidmap')).fetchall()
    return sorted((store.join_path(p, f), bool(d)) for p, f, d in rows if p.startswith('/'))


def test_backfill_assigns_everything_once(conn):
    lib = FakeLibrary(REPO)
    tree = commit_old(lib, big_tree())
    b = FakeBackend(lib)
    r = backfill.backfill_repo(conn, b, REPO, sleep=lambda s: None)
    assert r['done'] and r['created'] == len(tree_paths(tree)) - 1
    assert live(conn) == sorted(tree_paths(tree))
    r = backfill.backfill_repo(conn, b, REPO, sleep=lambda s: None)
    assert r['skipped']


def test_backfill_keeps_existing_ids(conn):
    lib = FakeLibrary(REPO)
    commit_old(lib, {'a': {'b.txt': '1'}})
    b = FakeBackend(lib)
    pre = store.insert_rows(conn, REPO, [('/a/b.txt', False)])
    conn.commit()
    backfill.backfill_repo(conn, b, REPO, sleep=lambda s: None)
    assert store.lookup_paths(conn, REPO, [('/a/b.txt', False)]) == pre


def test_backfill_resumes_and_follows_changes(conn):
    lib = FakeLibrary(REPO)
    tree = commit_old(lib, big_tree())
    b = FakeBackend(lib)
    r = backfill.backfill_repo(conn, b, REPO, max_dirs=7, sleep=lambda s: None)
    assert not r['done']
    first = len(live(conn))
    assert 0 < first < len(tree_paths(tree))
    # the library changes between runs: a folder already done is renamed, one not yet
    # visited is deleted, a new one appears
    tree['renamed'] = tree.pop('d00')
    del tree['d09']
    tree['zz'] = {'new.txt': 'n'}
    lib.commit(tree)
    r = backfill.backfill_repo(conn, b, REPO, sleep=lambda s: None)
    assert r['done']
    assert live(conn) == sorted(tree_paths(tree))


def test_backfill_rate_limit(conn):
    lib = FakeLibrary(REPO)
    commit_old(lib, {('f%03d' % i): str(i) for i in range(99)})
    b = FakeBackend(lib)
    slept = []
    r = backfill.backfill_repo(conn, b, REPO, rate=50, sleep=slept.append,
                               clock=lambda: 0.0)
    assert r['done']
    assert abs(sum(slept) - 100 / 50.0) < 0.01


def test_backfill_all_skips_virtual(conn):
    lib = FakeLibrary(REPO)
    lib.commit({'a': '1'})
    b = FakeBackend(lib)
    repos = [mock.Mock(id=REPO, repo_id=REPO, is_virtual=False),
             mock.Mock(id='v', repo_id='v', is_virtual=True)]
    out = backfill.backfill_all(conn, b, repos, sleep=lambda s: None)
    assert [r['repo_id'] for r in out] == [REPO]


def test_file_id_enabled_by_config_or_env():
    c = configparser.ConfigParser()
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop('ENABLE_FILE_ID', None)
        assert not file_id_enabled(c)
        c.add_section('FILE ID')
        c.set('FILE ID', 'enabled', 'true')
        assert file_id_enabled(c)
    with mock.patch.dict(os.environ, {'ENABLE_FILE_ID': 'true'}):
        assert file_id_enabled(configparser.ConfigParser())
