# -*- coding: utf-8 -*-
"""The upstream rename/move tracking of tags_fileuuidmap (events/change_file_path.py), which
still runs when the file id engine is off.

Upstream issued one UPDATE (and one COMMIT) per descendant row, matched on the unindexed
parent_path, and its updates compared paths with the table's case-insensitive collation, so
renaming /Pictures also moved the rows of a sibling /pictures.
"""
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker

from seafevents.events.change_file_path import ChangeFilePathHandler
from seafevents.file_id import store

REPO = '11111111-2222-3333-4444-555555555555'


def _rows(conn):
    return sorted((r[0], r[1]) for r in conn.execute(
        text('SELECT parent_path, filename FROM tags_fileuuidmap')))


def _seed(conn, paths):
    store.insert_rows(conn, REPO, paths)
    conn.commit()


def test_folder_rename_moves_descendants_only(engine, conn):
    _seed(conn, [('/Pictures', True), ('/Pictures/a.jpg', False), ('/Pictures/x/b.jpg', False),
                 ('/pictures', True), ('/pictures/c.jpg', False), ('/Pictures_1/d.jpg', False),
                 ('/PicturesX/e.jpg', False)])
    session = sessionmaker(bind=engine)()
    ChangeFilePathHandler(session).change_file_uuid_map(REPO, '/Pictures', '/Photos', 1)
    session.close()
    assert _rows(conn) == sorted([
        ('/', 'Photos'), ('/Photos', 'a.jpg'), ('/Photos/x', 'b.jpg'),
        ('/', 'pictures'), ('/pictures', 'c.jpg'), ('/Pictures_1', 'd.jpg'),
        ('/PicturesX', 'e.jpg')])
    found = store.lookup_paths(conn, REPO, [('/Photos/x/b.jpg', False)])
    assert found, 'md5 column must follow the new parent path'


def test_file_rename_exact_name(engine, conn):
    _seed(conn, [('/d/Report.txt', False), ('/d/report.txt', False)])
    session = sessionmaker(bind=engine)()
    ChangeFilePathHandler(session).change_file_uuid_map(REPO, '/d/report.txt', '/d/new.txt', 0)
    session.close()
    assert _rows(conn) == sorted([('/d', 'Report.txt'), ('/d', 'new.txt')])


def test_folder_rename_statement_count(engine, conn):
    paths = [('/big', True)]
    for j in range(10):
        for i in range(50):
            paths.append(('/big/d%d/f%d' % (j, i), False))
    _seed(conn, paths)
    statements = []

    def count(c, cursor, statement, *a):
        statements.append(statement.split()[0].upper())
    event.listen(engine, 'before_cursor_execute', count)
    session = sessionmaker(bind=engine)()
    try:
        ChangeFilePathHandler(session).change_file_uuid_map(REPO, '/big', '/moved', 1)
    finally:
        session.close()
        event.remove(engine, 'before_cursor_execute', count)
    assert len(store.lookup_paths(conn, REPO, [('/moved/d3/f7', False)])) == 1
    assert statements.count('UPDATE') <= 3, statements


def test_uuid_map_left_to_file_id_engine_when_enabled(engine, conn):
    _seed(conn, [('/a.txt', False)])
    session = sessionmaker(bind=engine)()
    ChangeFilePathHandler(session, update_uuid_map=False).update_db_records(
        REPO, '/a.txt', '/b.txt', 0)
    session.close()
    assert _rows(conn) == [('/', 'a.txt')]
