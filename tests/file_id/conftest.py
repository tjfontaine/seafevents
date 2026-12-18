# -*- coding: utf-8 -*-
"""Fixtures for the file id tests.

Every DB test runs on SQLite. Set FILE_ID_TEST_MYSQL_URL (for example
mysql+pymysql://root:pw@127.0.0.1:3306/fileid_test) to run them on MySQL/MariaDB as well; the
tags_fileuuidmap table is created there exactly as upstream Seahub creates it (utf8mb3,
case-insensitive collation), because that is what production has.
"""
import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from seafevents.file_id import models  # noqa: F401  (registers the tables on Base)
from seafevents.db import Base

UPSTREAM_MYSQL_DDL = """
CREATE TABLE `tags_fileuuidmap` (
  `uuid` char(32) NOT NULL,
  `repo_id` varchar(36) NOT NULL,
  `repo_id_parent_path_md5` varchar(100) NOT NULL,
  `parent_path` longtext NOT NULL,
  `filename` varchar(1024) NOT NULL,
  `is_dir` tinyint(1) NOT NULL,
  PRIMARY KEY (`uuid`),
  KEY `tags_fileuuidmap_repo_id_ac67aa33` (`repo_id`),
  KEY `tags_fileuuidmap_repo_id_parent_path_md5_c8bb0860` (`repo_id_parent_path_md5`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb3 COLLATE=utf8mb3_general_ci
"""

SQLITE_DDL = """
CREATE TABLE tags_fileuuidmap (
  uuid char(32) NOT NULL PRIMARY KEY,
  repo_id varchar(36) NOT NULL,
  repo_id_parent_path_md5 varchar(100) NOT NULL,
  parent_path text NOT NULL,
  filename varchar(1024) NOT NULL,
  is_dir bool NOT NULL
)
"""

FILE_ID_TABLES = ['fileid_change', 'fileid_tombstone', 'fileid_repo_state', 'fileid_backfill']


def _engines():
    params = ['sqlite']
    if os.environ.get('FILE_ID_TEST_MYSQL_URL'):
        params.append('mysql')
    return params


@pytest.fixture(params=_engines())
def engine(request):
    if request.param == 'sqlite':
        eng = create_engine('sqlite://', poolclass=StaticPool,
                            connect_args={'check_same_thread': False})
        with eng.begin() as conn:
            conn.execute(text(SQLITE_DDL))
    else:
        eng = create_engine(os.environ['FILE_ID_TEST_MYSQL_URL'])
        with eng.begin() as conn:
            for t in FILE_ID_TABLES + ['tags_fileuuidmap']:
                conn.execute(text('DROP TABLE IF EXISTS %s' % t))
            conn.execute(text(UPSTREAM_MYSQL_DDL))
    tables = [Base.metadata.tables[t] for t in FILE_ID_TABLES]
    Base.metadata.create_all(eng, tables=tables)
    yield eng
    eng.dispose()


@pytest.fixture
def conn(engine):
    c = engine.connect()
    yield c
    c.close()
