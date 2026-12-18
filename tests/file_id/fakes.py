# -*- coding: utf-8 -*-
"""In-memory, content-addressed stand-in for a Seafile library, for the file id tests.

Object ids follow Seafile's rules where they matter here: a file id depends only on its
content, a directory id only on its entries, and the empty file and the empty directory both
have the all-zero id. That is enough to reproduce the ambiguities the real server has
(identical files, empty files, folders with identical content).
"""
import hashlib
import posixpath

from seafevents.file_id.differ import ZERO_OBJ_ID, DirEntry


def _sha1(s):
    return hashlib.sha1(s.encode('utf-8')).hexdigest()


class FakeLibrary(object):
    """One library: a chain of commits over nested dict trees.

    A tree is a dict: name -> str (file content) or dict (sub-folder).
    """

    def __init__(self, repo_id='11111111-2222-3333-4444-555555555555'):
        self.repo_id = repo_id
        self.dirs = {ZERO_OBJ_ID: []}
        self.commits = {}       # commit_id -> (root_id, parent_commit_id)
        self.head = None
        self.virtual = {}       # virtual repo id -> (origin repo id, origin path)
        self._n = 0

    def _store(self, tree):
        entries = []
        for name in sorted(tree):
            v = tree[name]
            if isinstance(v, dict):
                obj_id = self._store(v)
                entries.append(DirEntry(name, obj_id, True, 0, 0))
            else:
                obj_id = ZERO_OBJ_ID if v == '' else _sha1('f' + v)
                entries.append(DirEntry(name, obj_id, False, len(v), 1700000000))
        if not entries:
            return ZERO_OBJ_ID
        dir_id = _sha1('d' + repr([(e.name, e.obj_id, e.is_dir) for e in entries]))
        self.dirs[dir_id] = entries
        return dir_id

    def commit(self, tree, parent=None):
        """Commit `tree` on top of HEAD (or `parent`), return the commit id."""
        self._n += 1
        root = self._store(tree)
        parent = self.head if parent is None else parent
        commit_id = _sha1('c%d' % self._n)
        self.commits[commit_id] = (root, parent)
        self.head = commit_id
        return commit_id

    def forget_commit(self, commit_id):
        """Simulate history GC: the commit object is gone."""
        del self.commits[commit_id]


class FakeBackend(object):
    """The backend interface seafevents.file_id.sync expects, over FakeLibrary objects."""

    def __init__(self, *libs):
        self.libs = {lib.repo_id: lib for lib in libs}
        self.list_calls = 0

    def get_head(self, repo_id):
        lib = self.libs.get(repo_id)
        return lib.head if lib else None

    def get_root(self, repo_id, commit_id):
        c = self.libs[repo_id].commits.get(commit_id)
        return c[0] if c else None

    def get_parent_root(self, repo_id, commit_id):
        c = self.libs[repo_id].commits.get(commit_id)
        if c is None:
            return None
        if c[1] is None:
            return ZERO_OBJ_ID
        p = self.libs[repo_id].commits.get(c[1])
        return p[0] if p else None

    def list_dir(self, repo_id, dir_id):
        self.list_calls += 1
        return list(self.libs[repo_id].dirs[dir_id])

    def get_dir_id(self, repo_id, commit_id, path):
        root = self.get_root(repo_id, commit_id)
        if root is None:
            return None
        cur = root
        for part in [p for p in path.split('/') if p]:
            nxt = None
            for e in self.libs[repo_id].dirs[cur]:
                if e.name == part and e.is_dir:
                    nxt = e.obj_id
            if nxt is None:
                return None
            cur = nxt
        return cur


def tree_paths(tree, prefix='/'):
    """All (path, is_dir) in a nested dict tree."""
    out = []
    for name, v in tree.items():
        p = posixpath.join(prefix, name)
        out.append((p, isinstance(v, dict)))
        if isinstance(v, dict):
            out.extend(tree_paths(v, p))
    return out
