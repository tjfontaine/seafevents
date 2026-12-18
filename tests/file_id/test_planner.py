# -*- coding: utf-8 -*-
from seafevents.file_id.differ import diff_trees, ZERO_OBJ_ID
from seafevents.file_id.planner import plan_changes
from seafevents.tests.file_id.fakes import FakeLibrary, FakeBackend


def _plan(before, after):
    lib = FakeLibrary()
    c1 = lib.commit(before)
    c2 = lib.commit(after)
    b = FakeBackend(lib)
    d, a, m = diff_trees(lambda x: b.list_dir(lib.repo_id, x),
                         b.get_root(lib.repo_id, c1), b.get_root(lib.repo_id, c2))
    return plan_changes(d, a, m)


def _moves(p):
    return sorted((mv.old, mv.new) for mv in p.moves)


def test_rename_file():
    p = _plan({'a.txt': '1'}, {'b.txt': '1'})
    assert _moves(p) == [('/a.txt', '/b.txt')]
    assert p.deletes == [] and p.adds == []


def test_folder_rename_collapses_descendants():
    tree = {'d': {'x': {('f%d' % i): str(i) for i in range(20)}}}
    p = _plan(tree, {'e': tree['d']})
    assert _moves(p) == [('/d', '/e')]
    assert p.adds == [] and p.deletes == [] and p.modifies == []


def test_folder_rename_with_edit_inside_keeps_folder_and_file():
    before = {'P': {'x': {'y.txt': 'old', 'z.txt': 'z'}, 'w.txt': 'w'}}
    after = {'Q': {'x': {'y.txt': 'new', 'z.txt': 'z'}, 'w.txt': 'w'}}
    p = _plan(before, after)
    # /P and /P/x changed content, so they only pair by structure; y.txt pairs by path.
    assert _moves(p) == [('/P', '/Q')]
    assert [e.path for e in p.modifies] == ['/Q/x/y.txt']
    assert p.adds == [] and p.deletes == []


def test_identical_files_prefer_same_name():
    before = {'a': {'LICENSE': 'mit', 'one': '1'}, 'b': {'LICENSE': 'mit', 'two': '2'}}
    after = {'c': {'LICENSE': 'mit', 'one': '1'}, 'b': {'LICENSE': 'mit', 'two': '2'}}
    p = _plan(before, after)
    assert _moves(p) == [('/a', '/c')]


def test_single_empty_file_rename_pairs():
    # all empty files share the zero object id; a one-to-one change is still a rename
    p = _plan({'a.txt': '', 'k': 'k'}, {'b.txt': '', 'k': 'k'})
    assert _moves(p) == [('/a.txt', '/b.txt')]
    p = _plan({'d': {}, 'k': 'k'}, {'e': {}, 'k': 'k'})
    assert _moves(p) == [('/d', '/e')]


def test_ambiguous_empty_files_do_not_pair():
    p = _plan({'a': '', 'b': ''}, {'c': '', 'd': ''})
    assert p.moves == []
    assert sorted(e.path for e in p.deletes) == ['/a', '/b']


def test_empty_files_pair_per_folder_when_unambiguous():
    p = _plan({'x': {'a': ''}, 'y': {'b': ''}}, {'x': {'a2': ''}, 'y': {'b2': ''}})
    assert _moves(p) == [('/x/a', '/x/a2'), ('/y/b', '/y/b2')]


def test_delete_folder_is_top_most_only():
    p = _plan({'d': {'e': {'f': '1'}}, 'k': '2'}, {'k': '2'})
    assert [e.path for e in p.deletes] == ['/d']


def test_move_out_of_deleted_folder():
    p = _plan({'d': {'keep.txt': 'k', 'gone.txt': 'g'}}, {'keep.txt': 'k'})
    assert _moves(p) == [('/d/keep.txt', '/keep.txt')]
    assert [e.path for e in p.deletes] == ['/d']


def test_rename_inside_renamed_folder():
    p = _plan({'a': {'x.txt': 'x', 'o': 'o'}}, {'b': {'y.txt': 'x', 'o': 'o'}})
    assert _moves(p) == [('/a', '/b'), ('/a/x.txt', '/b/y.txt')]


def test_adds_sorted_parents_first():
    p = _plan({}, {'z': {'a': {'b': '1'}}, 'a.txt': '2'})
    paths = [e.path for e in p.adds]
    assert paths.index('/z') < paths.index('/z/a') < paths.index('/z/a/b')
