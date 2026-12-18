# -*- coding: utf-8 -*-
"""End-to-end behaviour of the file id engine over a fake library and a real SQL database."""
import threading

import pytest
from sqlalchemy import text, event

from seafevents.file_id import store, sync
from seafevents.tests.file_id.fakes import FakeLibrary, FakeBackend, tree_paths

REPO = '11111111-2222-3333-4444-555555555555'


def uid(conn, path, is_dir=False, repo=REPO):
    return store.lookup_paths(conn, repo, [(path, is_dir)]).get((path, is_dir))


def live_rows(conn, repo=REPO):
    rows = conn.execute(text('SELECT parent_path, filename, is_dir FROM tags_fileuuidmap '
                             'WHERE repo_id=:r'), {'r': repo}).fetchall()
    return sorted(store.join_path(r[0], r[1]) for r in rows if r[0].startswith('/'))


def events(conn, since=0, repo=REPO):
    return sync.changes(conn, None, repo, since=since, limit=10000, catch_up_first=False)['changes']


def ops(evs):
    return [(e['op'], e['path']) for e in evs]


@pytest.fixture
def lib():
    return FakeLibrary(REPO)


@pytest.fixture
def backend(lib):
    return FakeBackend(lib)


def test_new_library_assigns_every_item(conn, lib, backend):
    tree = {'a.txt': '1', 'd': {'e': {'f.txt': '2'}, 'g.txt': ''}}
    lib.commit(tree)
    r = sync.catch_up(conn, backend, REPO)
    assert r.status == 'processed'
    for p, is_dir in tree_paths(tree):
        assert uid(conn, p, is_dir), p
    assert sorted(ops(events(conn))) == sorted(('add', p) for p, _ in tree_paths(tree))
    # uuids are 32 hex characters, the tags_fileuuidmap format
    u = uid(conn, '/a.txt')
    assert len(u) == 32 and int(u, 16) >= 0


def test_catch_up_is_idempotent(conn, lib, backend):
    lib.commit({'a.txt': '1'})
    sync.catch_up(conn, backend, REPO)
    n = len(events(conn))
    r = sync.catch_up(conn, backend, REPO)
    assert r.status == 'current'
    assert len(events(conn)) == n


def test_rename_and_move_keep_uuid(conn, lib, backend):
    lib.commit({'a.txt': 'A', 'd': {'k': 'k'}})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/a.txt')
    lib.commit({'b.txt': 'A', 'd': {'k': 'k'}})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/b.txt') == u
    assert uid(conn, '/a.txt') is None
    lib.commit({'d': {'k': 'k', 'b.txt': 'A'}})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/d/b.txt') == u


def test_modify_keeps_uuid(conn, lib, backend):
    lib.commit({'a.txt': '1'})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/a.txt')
    lib.commit({'a.txt': '2'})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/a.txt') == u
    assert ops(events(conn))[-1] == ('modify', '/a.txt')


def test_atomic_save_via_temp_file_keeps_original_uuid(conn, lib, backend):
    lib.commit({'doc.txt': 'v1'})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/doc.txt')
    lib.commit({'doc.txt': 'v1', '.doc.txt.tmp': 'v2'})
    sync.catch_up(conn, backend, REPO)
    lib.commit({'doc.txt': 'v2'})       # temp renamed over the original
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/doc.txt') == u


def test_folder_rename_carries_descendants(conn, lib, backend):
    inner = {'x': {('f%d' % i): str(i) for i in range(30)}, 'top.txt': 't'}
    lib.commit({'d': inner})
    sync.catch_up(conn, backend, REPO)
    before = {p: uid(conn, p, isd) for p, isd in tree_paths(inner, '/d')}
    du = uid(conn, '/d', True)
    lib.commit({'renamed': inner})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/renamed', True) == du
    for p, isd in tree_paths(inner, '/renamed'):
        assert uid(conn, p, isd) == before['/d' + p[len('/renamed'):]]
    assert live_rows(conn) == sorted(['/renamed'] + [p for p, _ in tree_paths(inner, '/renamed')])
    evs = events(conn)
    last = [e for e in evs if e['op'] != 'add']
    assert ops(last) == [('move', '/renamed')]
    assert last[0]['old_path'] == '/d' and last[0]['uuid'] == du and last[0]['is_dir']


def test_folder_rename_with_edit_inside(conn, lib, backend):
    lib.commit({'P': {'x': {'y.txt': 'old', 'z.txt': 'z'}, 'w.txt': 'w'}})
    sync.catch_up(conn, backend, REPO)
    ids = {p: uid(conn, p, d) for p, d in [('/P', True), ('/P/x', True), ('/P/x/y.txt', False)]}
    lib.commit({'Q': {'x': {'y.txt': 'new', 'z.txt': 'z'}, 'w.txt': 'w'}})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/Q', True) == ids['/P']
    assert uid(conn, '/Q/x', True) == ids['/P/x']
    assert uid(conn, '/Q/x/y.txt') == ids['/P/x/y.txt']


def test_delete_then_restore_reattaches_subtree(conn, lib, backend):
    sub = {'e': {'f.txt': 'f'}, 'g.txt': 'g'}
    c1 = lib.commit({'d': sub, 'k': 'k'})
    sync.catch_up(conn, backend, REPO)
    ids = {p: uid(conn, p, d) for p, d in tree_paths(sub, '/d')}
    du = uid(conn, '/d', True)
    lib.commit({'k': 'k'})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/d', True) is None and uid(conn, '/d/g.txt') is None
    dels = [e for e in events(conn) if e['op'] == 'delete']
    assert [(e['path'], e['uuid']) for e in dels] == [('/d', du)]
    # restore from trash: same path, same content
    lib.commit({'d': sub, 'k': 'k'})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/d', True) == du
    for p, d in tree_paths(sub, '/d'):
        assert uid(conn, p, d) == ids[p]


def test_new_file_with_old_name_gets_new_uuid(conn, lib, backend):
    lib.commit({'a.txt': 'one'})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/a.txt')
    lib.commit({})
    sync.catch_up(conn, backend, REPO)
    lib.commit({'a.txt': 'two'})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/a.txt') not in (None, u)


def test_revert_library_to_old_version(conn, lib, backend):
    t1 = {'a.txt': '1', 'd': {'b.txt': '2'}}
    lib.commit(t1)
    sync.catch_up(conn, backend, REPO)
    ids = {p: uid(conn, p, d) for p, d in tree_paths(t1)}
    lib.commit({'c.txt': '3'})          # everything replaced
    sync.catch_up(conn, backend, REPO)
    c_id = uid(conn, '/c.txt')
    lib.commit(t1)                      # "revert library" commits the old root again
    sync.catch_up(conn, backend, REPO)
    for p, d in tree_paths(t1):
        assert uid(conn, p, d) == ids[p]
    assert uid(conn, '/c.txt') is None
    assert c_id in [e['uuid'] for e in events(conn) if e['op'] == 'delete']


def test_identical_files_deleted_together_are_both_parked(conn, lib, backend):
    lib.commit({'a.txt': 'same', 'b.txt': 'same', 'k': 'k'})
    sync.catch_up(conn, backend, REPO)
    lib.commit({'k': 'k'})
    sync.catch_up(conn, backend, REPO)
    assert live_rows(conn) == ['/k']


def test_names_differing_only_in_case_or_accent(conn, lib, backend):
    lib.commit({'Readme.txt': '1', 'readme.txt': '2', 'cafe': '3', 'café': '4'})
    sync.catch_up(conn, backend, REPO)
    ids = {n: uid(conn, '/' + n) for n in ['Readme.txt', 'readme.txt', 'cafe', 'café']}
    assert len(set(ids.values())) == 4
    lib.commit({'README.txt': '1', 'readme.txt': '2', 'cafe': '3', 'café': '4'})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/README.txt') == ids['Readme.txt']
    assert uid(conn, '/readme.txt') == ids['readme.txt']


def test_like_wildcards_in_folder_names(conn, lib, backend):
    lib.commit({'a_b': {'f': '1'}, 'aXb': {'g': '2'}, 'a%': {'h': '3'}})
    sync.catch_up(conn, backend, REPO)
    g = uid(conn, '/aXb/g')
    lib.commit({'renamed': {'f': '1'}, 'aXb': {'g': '2'}, 'a%': {'h': '3'}})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/aXb/g') == g
    assert uid(conn, '/renamed/f')


def test_multiple_commits_in_one_catch_up(conn, lib, backend):
    lib.commit({'a.txt': 'A'})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/a.txt')
    lib.commit({'b.txt': 'A'})
    lib.commit({'d': {'c.txt': 'A'}, 'n.txt': 'new'})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/d/c.txt') == u
    assert uid(conn, '/n.txt')


def test_untracked_library_starts_from_head_parent(conn, lib, backend):
    lib.commit({'old.txt': 'o'})
    lib.commit({'old.txt': 'o', 'new.txt': 'n'})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/new.txt')
    assert uid(conn, '/old.txt') is None      # left to the backfill or create-on-read


def test_lost_history_emits_reset(conn, lib, backend):
    c1 = lib.commit({'a.txt': '1'})
    sync.catch_up(conn, backend, REPO)
    lib.commit({'a.txt': '2'})
    lib.forget_commit(c1)
    r = sync.catch_up(conn, backend, REPO)
    assert r.status == 'reset'
    assert events(conn)[-1]['op'] == 'reset'


def test_move_onto_stale_row_supersedes_it(conn, lib, backend):
    lib.commit({'a.txt': 'A'})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/a.txt')
    # a row created behind our back for the target path (e.g. a smart link made
    # right after the rename, before the event was processed)
    stale = store.insert_rows(conn, REPO, [('/b.txt', False)])[('/b.txt', False)]
    conn.commit()
    lib.commit({'b.txt': 'A'})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/b.txt') == u
    sup = [e for e in events(conn) if e['op'] == 'delete' and e['uuid'] == stale]
    assert sup and sup[0]['superseded']


def test_ensure_fills_missing_rows(conn, lib, backend):
    lib.commit({'old.txt': 'o', 'd': {'x': '1'}})
    lib.commit({'old.txt': 'o', 'd': {'x': '1'}, 'n.txt': 'n'})
    sync.catch_up(conn, backend, REPO)
    m, complete = sync.ensure(conn, backend, REPO, '/', [('old.txt', False), ('d', True), ('n.txt', False)])
    assert complete
    assert m[('old.txt', False)] and m[('d', True)]
    assert m[('n.txt', False)] == uid(conn, '/n.txt')
    # an entry that does not exist at the processed commit is never invented
    m, complete = sync.ensure(conn, backend, REPO, '/', [('ghost.txt', False)])
    assert not complete and ('ghost.txt', False) not in m


def test_ensure_catches_up_first(conn, lib, backend):
    lib.commit({'a.txt': 'A'})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/a.txt')
    lib.commit({'b.txt': 'A'})          # not processed yet
    m, complete = sync.ensure(conn, backend, REPO, '/', [('b.txt', False)])
    assert complete and m[('b.txt', False)] == u


def test_ensure_respects_budget(conn, lib, backend):
    lib.commit({'a.txt': 'A'})
    sync.catch_up(conn, backend, REPO)
    lib.commit({'a.txt': 'A', 'big': {('f%d' % i): str(i) for i in range(100)}})
    m, complete = sync.ensure(conn, backend, REPO, '/', [('big', True)], budget=20)
    assert not complete and m == {}
    r = sync.catch_up(conn, backend, REPO)      # the event handler has no budget
    assert r.status == 'processed' and uid(conn, '/big', True)


def test_changes_pagination_and_cursor(conn, lib, backend):
    lib.commit({('f%02d' % i): str(i) for i in range(25)})
    sync.catch_up(conn, backend, REPO)
    first = sync.changes(conn, backend, REPO, since=None)
    assert first['changes'] == [] and first['cursor'] >= 25
    page = sync.changes(conn, backend, REPO, since=0, limit=10)
    assert len(page['changes']) == 10 and page['has_more']
    seen = list(page['changes'])
    while page['has_more']:
        page = sync.changes(conn, backend, REPO, since=page['cursor'], limit=10)
        seen.extend(page['changes'])
    assert len(seen) == 25
    assert page['caught_up'] and page['processed_commit_id'] == lib.head


def test_changes_limit_is_bounded(conn, lib, backend):
    lib.commit({'a': '1'})
    sync.catch_up(conn, backend, REPO)
    page = sync.changes(conn, backend, REPO, since=0, limit=10 ** 9)
    assert page['limit'] == sync.MAX_CHANGES_LIMIT


def test_changes_reports_lag(conn, lib, backend):
    lib.commit({'a': '1'})
    sync.catch_up(conn, backend, REPO)
    lib.commit({'a': '2'})
    page = sync.changes(conn, backend, REPO, since=0, catch_up_first=False)
    assert not page['caught_up'] and page['head_commit_id'] == lib.head


def test_changes_with_path_prefix_for_shared_subfolders(conn, lib, backend):
    lib.commit({'share': {'in.txt': '1'}, 'out.txt': '2'})
    sync.catch_up(conn, backend, REPO)
    page = sync.changes(conn, backend, REPO, since=0, path_prefix='/share')
    assert sorted(ops(page['changes'])) == [('add', '/in.txt')]
    lib.commit({'share': {}, 'out.txt': '2', 'in.txt': '1'})   # moved out of the share
    sync.catch_up(conn, backend, REPO)
    page = sync.changes(conn, backend, REPO, since=page['cursor'], path_prefix='/share')
    assert ops(page['changes']) == [('delete', '/in.txt')]


def test_pruned_cursor_requires_reset(conn, lib, backend):
    lib.commit({'a': '1'})
    sync.catch_up(conn, backend, REPO)
    lib.commit({'a': '2'})
    sync.catch_up(conn, backend, REPO)
    store.prune_changes(conn, older_than_days=-1)
    conn.commit()
    page = sync.changes(conn, backend, REPO, since=0)
    assert page['reset_required']


def test_resolve(conn, lib, backend):
    lib.commit({'d': {'a.txt': '1'}})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/d/a.txt')
    assert sync.resolve(conn, u) == {'repo_id': REPO, 'path': '/d/a.txt', 'is_dir': False,
                                     'deleted': False}
    lib.commit({})
    sync.catch_up(conn, backend, REPO)
    r = sync.resolve(conn, u)
    assert r['deleted'] and r['repo_id'] == REPO and r['path'] == '/d/a.txt'
    assert sync.resolve(conn, '0' * 32) is None
    assert sync.resolve(conn, 'not-a-uuid') is None


def test_concurrent_catch_up_is_serialised(engine, lib, backend):
    if engine.dialect.name == 'sqlite':
        pytest.skip('lock contention is a MySQL property')
    lib.commit({('f%d' % i): str(i) for i in range(200)})
    errors = []

    def run():
        c = engine.connect()
        try:
            sync.catch_up(c, backend, REPO, lock_timeout=30)
        except Exception as e:  # pragma: no cover
            errors.append(e)
        finally:
            c.close()
    ts = [threading.Thread(target=run) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    with engine.connect() as c:
        n = c.execute(text('SELECT COUNT(*) FROM tags_fileuuidmap')).scalar()
        assert n == 200
        assert len(events(c)) == 200


def test_big_folder_rename_statement_count(engine, lib, backend):
    tree = {'big': {('d%02d' % j): {('f%03d' % i): '%d-%d' % (j, i) for i in range(100)}
                    for j in range(20)}}
    lib.commit(tree)
    with engine.connect() as c:
        sync.catch_up(c, backend, REPO)
    lib.commit({'moved': tree['big']})
    statements = []

    def count(conn, cursor, statement, *a):
        if statement.lstrip().upper().startswith('UPDATE'):
            statements.append(statement)
    event.listen(engine, 'before_cursor_execute', count)
    try:
        with engine.connect() as c:
            sync.catch_up(c, backend, REPO)
            assert uid(c, '/moved/d07/f050')
            assert len(live_rows(c)) == 1 + 20 + 2000
    finally:
        event.remove(engine, 'before_cursor_execute', count)
    # one update per distinct parent folder per phase, not one per file
    assert len(statements) <= 4 * (21 + 2)


def test_names_outside_bmp_do_not_break_processing(conn, lib, backend):
    # Upstream creates tags_fileuuidmap as utf8mb3: emoji names cannot be stored there.
    # Processing must go on; such items simply have no id (and moving an item under such a
    # name counts as deleting it).
    emoji = 'photos \U0001F600'
    lib.commit({'ok.txt': '1', 'd': {'f': 'f'}})
    sync.catch_up(conn, backend, REPO)
    d = uid(conn, '/d', True)
    lib.commit({'ok.txt': '1', emoji: {'f': 'f'}, emoji + '.txt': 'e'})
    r = sync.catch_up(conn, backend, REPO)
    assert r.status == 'processed'
    if store.supports_4byte(conn):
        assert uid(conn, '/' + emoji, True) == d
    else:
        assert uid(conn, '/' + emoji, True) is None
        assert uid(conn, '/' + emoji + '.txt') is None
        assert d in [e['uuid'] for e in events(conn) if e['op'] == 'delete']
    assert uid(conn, '/ok.txt')


def test_move_already_applied_elsewhere_keeps_uuid(conn, lib, backend):
    # e.g. upstream's ChangeFilePathHandler (an older seafevents) moved the row first
    lib.commit({'d': {'a.txt': 'A'}})
    sync.catch_up(conn, backend, REPO)
    u = uid(conn, '/d', True)
    f = uid(conn, '/d/a.txt')
    store.move_item(conn, REPO, '/d', '/e', True)
    conn.commit()
    lib.commit({'e': {'a.txt': 'A'}})
    sync.catch_up(conn, backend, REPO)
    assert uid(conn, '/e', True) == u and uid(conn, '/e/a.txt') == f
    assert not [e for e in events(conn) if e['superseded']]
    mv = [e for e in events(conn) if e['op'] == 'move']
    assert mv and mv[0]['uuid'] == u
