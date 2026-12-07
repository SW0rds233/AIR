import sqlite3
from contextlib import closing
from pathlib import Path

from src.publication.review_batches import library_revision


def test_sqlite_readers_keep_revision_but_source_and_vector_writes_invalidate_it(tmp_path, monkeypatch):
    source = tmp_path / "topic.sqlite3"
    vector = tmp_path / "chroma.sqlite3"
    monkeypatch.setattr("src.kb.store.default_db_path", lambda topic: source)
    monkeypatch.setattr("src.rag.vector_store.persist_directory", lambda: str(tmp_path))
    for path in (source, vector):
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE records (value TEXT)")
            db.commit()

    def revision():
        return library_revision(["topic"])

    before = revision()
    for path in (source, vector):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            assert not reader.execute("SELECT * FROM records").fetchall()
            assert revision() == before
        assert revision() == before
        # Hold a reader open so the real write remains in the WAL.
        with closing(sqlite3.connect(path)) as reader, closing(sqlite3.connect(path)) as writer:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM records").fetchall()
            writer.execute("INSERT INTO records VALUES ('new')")
            writer.commit()
            assert Path(str(path) + "-wal").stat().st_size > 32
            assert revision() != before
        assert revision() != before
        before = revision()
