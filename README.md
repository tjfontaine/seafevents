# seafevents (fork)

The events service of Seafile. This fork adds stable file and folder ids (below) on top of
upstream `v13.0.32-server`. Tests for it: `ci/file-id-tests.sh tests/file_id`.

## Stable file ids (this fork)

This fork gives every file and folder of a library a server-side id that stays the same
across renames, moves and edits. seafevents keeps the ids (`seafevents/file_id/`); Seahub
serves them (`seahub/api2/endpoints/file_id.py`). Both parts come from the `house/13.0.32`
branches of the seahub and seafevents forks and are built against Seafile 13.0.32
(`v13.0.32-server`). Stock clients ignore the extra fields.

### Turning it on

- Set `ENABLE_FILE_ID=true` in the environment of the Seafile container. Both Seahub and
  seafevents read it. You can also set `ENABLE_FILE_ID = True` in `seahub_settings.py` and
  `[FILE ID] enabled = true` in `seafevents.conf`.
- seafevents creates its tables on start: `fileid_repo_state`, `fileid_change`,
  `fileid_tombstone` and `fileid_backfill`, all utf8mb4_bin. The ids themselves are the
  `uuid` column of Seahub's existing `tags_fileuuidmap` table, so file tags, comments,
  participants and smart links keep working and keep the same ids.
- To give existing libraries ids, run this once (it is online, rate-limited and
  resumable):
  `./seahub.sh python-env python3 -m seafevents.file_id.backfill --all --rate 200`.
  It also takes `--repo ID`, `--max-dirs N` (stop after N folders; the next run resumes),
  `--restart`, and `--prune-changes-days N` (trim the change log).

### Detecting it

`GET /api2/server-info/` lists `"file-id"` in `features` and returns
`"file_id_version": 1`. Only use the fields below when the feature is listed.

### Ids

- An id is 32 lowercase hex characters (a UUID without dashes). It is unique across the
  server. Treat it as opaque.
- Files carry `file_uuid` and folders carry `dir_uuid`, in:
  - `GET /api/v2.1/repos/<repo_id>/dir/?p=...`: each dirent (not in `recursive=1` listings);
  - `GET /api2/repos/<repo_id>/dir/?p=...`: each dirent;
  - `GET /api/v2.1/repos/<repo_id>/file/?p=...` and `GET /api2/repos/<repo_id>/file/detail/`:
    `file_uuid`, including the answers to rename and move;
  - `GET /api2/repos/<repo_id>/dir/detail/`: `dir_uuid`.
- The library root has no id; use the repo_id.
- Library ids are stable already. An item's id is only meaningful together with its library.

### What keeps an id, and what gets a new one

| Change | Id |
| --- | --- |
| Rename, or move within a library (web, API or sync client) | kept |
| Edit, including "save to a temp file and rename over" | kept |
| Folder renamed or moved: the folder and everything in it | kept |
| Rename plus edit in one sync upload | kept (paired by folder structure and path) |
| Delete, then restore from trash, or revert the library or a folder to a snapshot | the old id comes back, for the item and its contents, when it comes back at the same path with the same content |
| A new item at a deleted item's path | new id, if the server processed the delete first. A delete and a re-create that land between two processing steps look like an edit, so the id is kept |
| A file renamed and edited, then restored to its old name by a library revert | new id (the server cannot tie the two together) |
| Item restored on its own from inside a deleted folder | new id |
| Copy | the copy gets a new id |
| Move to another library | delete in one, add (new id) in the other |
| Library deleted and restored from the library trash | kept |
| Several empty files or folders renamed at once (they all have the same content) | paired only when unambiguous, otherwise new ids |

The server works out identity from the difference between commits. Merges and uploads
from sync clients are handled like any other commit.

### Lag, and nulls

Ids are created and moved by seafevents after each commit. To avoid most of the lag,
listings and the change log first catch the library up themselves, within a budget (2000
entries, a 1–2 second lock wait). When that is not enough, for example during a large
upload or while another worker holds the library's lock, a field can be `null`. Clients must:

- accept `file_uuid: null` / `dir_uuid: null` and list the folder again later (a few
  seconds; back off). Never invent an id or key an item by path in the meantime;
- treat `caught_up: false` in the change log as "more will follow".

A listing creates missing ids for the entries it returns (for example, for libraries the
backfill has not reached yet).

### Change log

`GET /api/v2.1/repos/<repo_id>/file-ids/changes/?since=<cursor>&limit=<n>`

- Without `since`: no changes, only the current `cursor`. Take it right after a full
  listing, then poll with `since=<cursor>`.
- `limit` defaults to 500 and is capped at 1000. Follow `has_more` and keep passing the
  returned `cursor`.
- The answer is `{repo_id, cursor, has_more, caught_up, reset_required,
  processed_commit_id, head_commit_id, limit, changes: [...]}`.
- Each change is `{seq, commit_id, op, uuid, is_dir, path, old_path, superseded}`. Changes
  to files with `op` `add` or `modify` also carry `obj_id`, `size` and `mtime`.
  - `add`: a new item (`uuid`) at `path`.
  - `modify`: the content of file `uuid` at `path` changed.
  - `move`: item `uuid` moved from `old_path` to `path`, with everything inside it. The
    log does not list the children separately.
  - `delete`: item `uuid` at `path` is gone, with everything inside it. `uuid` can be
    `null` when the server never had an id for it. `superseded: true` means a stale id
    was replaced by the item that arrived at that path; drop the stale id.
  - `reset`: the server could not follow the library's history (for example, after
    garbage collection removed old commits). List the library again.
- Changes that share a `commit_id` are one step: apply them together, keyed by `uuid`.
  Within a step, `move`, `add` and `modify` paths are the paths after the step, while
  `old_path` and the `path` of a `delete` are the paths before it. The order is moves,
  supersedes, deletes, adds (parents first), modifies.
- `reset_required: true`: the cursor is older than the retained log. List the library
  again and restart from the returned `cursor`.
- Permission: you need read access to the library root. Changes inside folders you cannot
  see are left out. A move across the edge of what you can see turns into a `delete` or an
  `add`.
- Errors: 400 for a bad `since` or `limit`; 403 without permission; 404 when the library
  is not found or the feature is off.

### Resolve an id

`GET /api/v2.1/file-ids/<uuid>/[?repo_id=<id>]` (dashes are allowed in the uuid)

- 200 `{file_uuid, repo_id, path, is_dir, deleted: false}`: where the item is now.
- 410 with the same body and `deleted: true`: the item is deleted; `path` is where it was.
- 404: unknown, or not visible to you. Items inside a library shared as a sub-folder
  resolve to their origin library. Pass the shared library's `repo_id` as a hint to get
  that library and its path instead.

### Limits

- `tags_fileuuidmap` is utf8mb3 upstream. Names with characters outside the Basic
  Multilingual Plane (most emoji) cannot be stored there, so those items have no id
  (always `null`) until an administrator converts the table to utf8mb4. That ALTER is
  optional and not done automatically. Names that differ only in case or accents work.
- `.sdoc` and `.exdraw` deletes: upstream Seahub removes their rows itself, so their
  `delete` events carry `uuid: null`.
- Rows of permanently deleted libraries are not cleaned up.
- The change log grows until it is pruned (`--prune-changes-days`).
