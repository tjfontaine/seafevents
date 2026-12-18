# -*- coding: utf-8 -*-
"""Tables of the file id engine. seafevents creates them at start-up (Base.metadata.create_all).

The id itself lives in Seahub's tags_fileuuidmap (uuid <-> current repo/path), the table
upstream already uses for comments, tags and smart links. These tables only add what that
table lacks: how far each library has been processed, an ordered change log, and tombstones
for deleted items so that a restore can give the old id back.

Rollback: stop using the fork; these tables are then unused. To remove them:
    DROP TABLE fileid_change, fileid_tombstone, fileid_repo_state, fileid_backfill;
"""
from sqlalchemy.orm import mapped_column
from sqlalchemy.sql.schema import Index
from sqlalchemy.sql.sqltypes import Integer, String, DateTime, Text, BigInteger, Boolean

from seafevents.db import Base

# Own tables are always utf8mb4 with a binary collation: paths are compared exactly and may
# hold any Unicode (the database default may be utf8mb3).
MYSQL_OPTS = {'mysql_charset': 'utf8mb4', 'mysql_collate': 'utf8mb4_bin'}


class FileIdRepoState(Base):
    """The commit up to which a library's ids are current."""
    __tablename__ = 'fileid_repo_state'
    __table_args__ = (MYSQL_OPTS,)

    repo_id = mapped_column(String(36), primary_key=True)
    commit_id = mapped_column(String(40), nullable=False)
    pruned_seq = mapped_column(BigInteger, nullable=False, default=0)
    updated_at = mapped_column(DateTime, nullable=False)


class FileIdChange(Base):
    """Ordered id-level change log; `id` is the cursor clients page with."""
    __tablename__ = 'fileid_change'
    __table_args__ = (Index('idx_fileid_change_repo_id', 'repo_id', 'id'),
                      Index('idx_fileid_change_created', 'created_at'), MYSQL_OPTS)

    id = mapped_column(BigInteger().with_variant(Integer, 'sqlite'), primary_key=True,
                       autoincrement=True)
    repo_id = mapped_column(String(36), nullable=False)
    commit_id = mapped_column(String(40), nullable=False)
    op = mapped_column(String(16), nullable=False)      # add modify move delete reset
    uuid = mapped_column(String(32))
    is_dir = mapped_column(Boolean, nullable=False, default=False)
    path = mapped_column(Text)
    old_path = mapped_column(Text)
    obj_id = mapped_column(String(40))
    size = mapped_column(BigInteger)
    mtime = mapped_column(BigInteger)
    reason = mapped_column(String(16))
    created_at = mapped_column(DateTime, nullable=False)


class FileIdTombstone(Base):
    """A deleted (or superseded) item whose tags_fileuuidmap rows were parked."""
    __tablename__ = 'fileid_tombstone'
    __table_args__ = (Index('idx_fileid_tombstone_path', 'repo_id', 'path_md5'), MYSQL_OPTS)

    id = mapped_column(BigInteger().with_variant(Integer, 'sqlite'), primary_key=True,
                       autoincrement=True)
    repo_id = mapped_column(String(36), nullable=False)
    path = mapped_column(Text, nullable=False)
    path_md5 = mapped_column(String(32), nullable=False)
    is_dir = mapped_column(Boolean, nullable=False)
    obj_id = mapped_column(String(40))
    uuid = mapped_column(String(32))
    park_token = mapped_column(String(32), nullable=False, unique=True)
    reason = mapped_column(String(16), nullable=False)  # deleted superseded
    commit_id = mapped_column(String(40))
    created_at = mapped_column(DateTime, nullable=False)


class FileIdBackfill(Base):
    """Progress of the one-off backfill, per library (resumable)."""
    __tablename__ = 'fileid_backfill'
    __table_args__ = (MYSQL_OPTS,)

    repo_id = mapped_column(String(36), primary_key=True)
    last_path = mapped_column(Text)        # last folder finished (resume point)
    done = mapped_column(Boolean, nullable=False, default=False)
    items = mapped_column(BigInteger, nullable=False, default=0)
    updated_at = mapped_column(DateTime, nullable=False)
