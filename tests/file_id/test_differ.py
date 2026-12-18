# -*- coding: utf-8 -*-
import pytest

from seafevents.file_id.differ import diff_trees, BudgetExceeded, ZERO_OBJ_ID
from seafevents.tests.file_id.fakes import FakeLibrary, FakeBackend


def _diff(lib, c1, c2, budget=None):
    b = FakeBackend(lib)
    r1 = b.get_root(lib.repo_id, c1) if c1 else ZERO_OBJ_ID
    r2 = b.get_root(lib.repo_id, c2)
    return diff_trees(lambda d: b.list_dir(lib.repo_id, d), r1, r2, budget=budget)


def _paths(entries):
    return sorted(e.path for e in entries)


def test_identical_roots_no_changes():
    lib = FakeLibrary()
    c1 = lib.commit({'a': 'x'})
    d, a, m = _diff(lib, c1, c1)
    assert (d, a, m) == ([], [], [])


def test_added_folder_is_unfolded():
    lib = FakeLibrary()
    c1 = lib.commit({})
    c2 = lib.commit({'d': {'e': {'f.txt': '1'}, 'g.txt': '2'}})
    d, a, m = _diff(lib, c1, c2)
    assert d == [] and m == []
    assert _paths(a) == ['/d', '/d/e', '/d/e/f.txt', '/d/g.txt']
    assert {e.path: e.is_dir for e in a}['/d/e'] is True


def test_deleted_folder_is_unfolded_and_modified_file():
    lib = FakeLibrary()
    c1 = lib.commit({'d': {'f.txt': '1'}, 'k.txt': 'a'})
    c2 = lib.commit({'k.txt': 'b'})
    d, a, m = _diff(lib, c1, c2)
    assert _paths(d) == ['/d', '/d/f.txt']
    assert _paths(m) == ['/k.txt']
    assert a == []


def test_identical_files_both_reported_deleted():
    # seafobj's CommitDiffer(handle_rename=True) drops one of two deleted files that share
    # content; the file id differ must report both.
    lib = FakeLibrary()
    c1 = lib.commit({'a.txt': 'same', 'b.txt': 'same', 'c.txt': 'other'})
    c2 = lib.commit({'c.txt': 'other'})
    d, a, m = _diff(lib, c1, c2)
    assert _paths(d) == ['/a.txt', '/b.txt']


def test_type_change_is_delete_plus_add():
    lib = FakeLibrary()
    c1 = lib.commit({'x': 'file'})
    c2 = lib.commit({'x': {'y': '1'}})
    d, a, m = _diff(lib, c1, c2)
    assert [(e.path, e.is_dir) for e in d] == [('/x', False)]
    assert sorted((e.path, e.is_dir) for e in a) == [('/x', True), ('/x/y', False)]


def test_budget_exceeded():
    lib = FakeLibrary()
    c1 = lib.commit({})
    c2 = lib.commit({'d': {('f%d' % i): str(i) for i in range(50)}})
    with pytest.raises(BudgetExceeded):
        _diff(lib, c1, c2, budget=10)
    d, a, m = _diff(lib, c1, c2, budget=100)
    assert len(a) == 51
