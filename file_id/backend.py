# -*- coding: utf-8 -*-
"""The file id engine's view of a real Seafile server (seaserv RPC + seafobj fs objects)."""
from sqlalchemy import create_engine

from .differ import DirEntry, ZERO_OBJ_ID

_engines = {}


def engine_for(bind):
    """An engine on the same database as `bind` (a seafevents or Seahub engine) that speaks
    utf8mb4, so that names outside the BMP reach MySQL intact."""
    url = bind.url
    if url.get_backend_name() == 'mysql':
        url = url.update_query_dict({'charset': 'utf8mb4'})
    key = url.render_as_string(hide_password=False)
    if key not in _engines:
        _engines[key] = create_engine(url, pool_recycle=300, pool_pre_ping=True)
    return _engines[key]


class SeafileBackend(object):

    def __init__(self):
        from seaserv import seafile_api
        from seafobj import commit_mgr, fs_mgr
        self.api, self.commits, self.fs = seafile_api, commit_mgr, fs_mgr
        self._versions = {}

    def _version(self, repo_id):
        if repo_id not in self._versions:
            repo = self.api.get_repo(repo_id)
            self._versions[repo_id] = repo.version if repo else 1
        return self._versions[repo_id]

    def _commit(self, repo_id, commit_id):
        try:
            return self.commits.load_commit(repo_id, self._version(repo_id), commit_id)
        except Exception:
            return None

    def get_head(self, repo_id):
        repo = self.api.get_repo(repo_id)
        return repo.head_cmmt_id if repo else None

    def get_root(self, repo_id, commit_id):
        c = self._commit(repo_id, commit_id)
        return c.root_id if c else None

    def get_parent_root(self, repo_id, commit_id):
        c = self._commit(repo_id, commit_id)
        if c is None:
            return None
        if not c.parent_id:
            return ZERO_OBJ_ID
        return self.get_root(repo_id, c.parent_id)

    def list_dir(self, repo_id, dir_id):
        d = self.fs.load_seafdir(repo_id, self._version(repo_id), dir_id)
        out = [DirEntry(e.name, e.id, False, e.size, e.mtime) for e in d.get_files_list()]
        out += [DirEntry(e.name, e.id, True, 0, e.mtime) for e in d.get_subdirs_list()]
        return out

    def get_dir_id(self, repo_id, commit_id, path):
        try:
            return self.api.get_dir_id_by_commit_and_path(repo_id, commit_id, path)
        except Exception:
            return None
