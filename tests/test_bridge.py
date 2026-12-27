import json
import tempfile
import unittest
import sqlite3
from pathlib import Path
from unittest.mock import Mock, patch
import bridge

class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name).resolve()
        self.path=self.root/"book.epub"
        self.path.write_bytes(b"example book content"*100)
        self.book=dict(title="Livro", authors=["Autor"], tags=["Tema"],
                       uuid="a1", source_hash=bridge.partial_md5(str(self.path)))
        self.client=Mock()
        self.client.list_files.return_value=[]
        self.client.get_upload_url.return_value={"uploadUrl":"https://example.invalid/upload"}

    def tearDown(self):
        self.temp.cleanup()

    def row(self, **changes):
        row=dict(book_hash=self.book["source_hash"], meta_hash="abc", title="Livro",
                 author="Autor", tags=["Tema"],
                 metadata=bridge.build_wire_book(self.book,self.book["source_hash"],"EPUB",1)["metadata"],
                 uploaded_at="2026-01-01T00:00:00Z", progress=0.5, reading_status="reading")
        row.update(changes)
        return row

    def test_dry_run(self):
        self.assertEqual(bridge.push_one(self.client,[],self.book,"EPUB",self.path,None), "new")
        self.client.push_books.assert_not_called()
        self.client.put_file.assert_not_called()

    def test_upload(self):
        self.assertEqual(bridge.push_one(self.client,[],self.book,"EPUB",self.path,None,True), "uploaded")
        self.client.put_file.assert_called_once()
        rec=self.client.push_books.call_args.args[0][0]
        self.assertEqual(rec["hash"],self.book["source_hash"])
        self.assertEqual(rec["metadata"]["identifier"],"urn:uuid:a1")

    def test_metadata_update_preserves_state(self):
        row=self.row(title="Old")
        self.client.list_files.return_value=[{"file_key":"uid/"+bridge.book_file_name(row["book_hash"],"EPUB")}]
        self.assertEqual(bridge.push_one(self.client,[row],self.book,"EPUB",self.path,None,True), "updated")
        self.client.put_file.assert_not_called()
        rec=self.client.push_books.call_args.args[0][0]
        self.assertEqual(rec["progress"],0.5)
        self.assertEqual(rec["readingStatus"],"reading")
    
    def test_deleted_block(self):
        self.assertEqual(bridge.push_one(self.client,[self.row(deleted_at="2026-01-01")],self.book,"EPUB",self.path,None,True),"blocked_deleted")
        self.client.push_books.assert_not_called()

    def test_missing_blob_block(self):
        self.client.list_files.return_value=[]
        self.assertEqual(bridge.push_one(self.client,[self.row()],self.book,"EPUB",self.path,None,True),"blocked_replace")
        self.client.push_books.assert_not_called()

    def test_changed_file_block(self):
        row=self.row(book_hash="different",metadata={"identifier":"urn:uuid:a1","calibreSourceHash":"old"})
        self.assertEqual(bridge.push_one(self.client,[row],self.book,"EPUB",self.path,None,True),"blocked_changed_file")
        self.client.push_books.assert_not_called()

    def test_metadata_rewrite_preserves_identity(self):
        old = "a" * 32
        row = self.row(book_hash=old, metadata={"identifier":"urn:uuid:a1","calibreSourceHash":old})
        self.client.list_files.return_value=[{"file_key":"uid/"+bridge.book_file_name(old,"EPUB")}]
        with patch("bridge.equivalent_epub", return_value=True):
            self.assertIs(bridge.confirmed_row(self.client,[row],self.book,"EPUB",self.path),row)
            self.assertEqual(bridge.push_one(self.client,[row],self.book,"EPUB",self.path,None,True),"updated")
        self.client.put_file.assert_not_called()
        rec=self.client.push_books.call_args.args[0][0]
        self.assertEqual(rec["hash"],old)
        self.assertEqual(rec["metaHash"],"abc")
        self.assertEqual(rec["metadata"]["calibreSourceHash"],old)
        self.assertEqual(rec["progress"],0.5)

    def test_cover_rewrite_real_comparator_preserves_remote_identity(self):
        from epub_identity import CoverGuard
        from test_epub_identity import cover_book
        self.path.write_bytes(cover_book(True).getvalue())
        self.book["source_hash"]=bridge.partial_md5(str(self.path))
        remote=cover_book().getvalue()
        old=bridge.partial_md5_bytes(remote)
        row=self.row(book_hash=old, metadata={"identifier":"urn:uuid:a1","calibreSourceHash":old})
        self.client.list_files.return_value=[{"file_key":"uid/"+bridge.book_file_name(old,"EPUB")}]
        guard=CoverGuard()
        import io
        with patch("epub_identity.fetch_cloud_epub",side_effect=lambda *args:io.BytesIO(remote)):
            self.assertIs(bridge.confirmed_row(self.client,[row],self.book,"EPUB",self.path,guard),row)
            self.assertEqual(guard.spine_count,3)
            self.assertEqual(bridge.push_one(self.client,[row],self.book,"EPUB",self.path,None,True),"updated")
        self.client.put_file.assert_not_called()
        rec=self.client.push_books.call_args.args[0][0]
        self.assertEqual(rec["hash"],old)
        self.assertEqual(rec["metaHash"],"abc")
        self.assertEqual(rec["progress"],0.5)

    def test_legacy_storage_key_metadata_update(self):
        old = "a" * 32
        row = self.row(book_hash=old, metadata={"identifier":"urn:uuid:a1","calibreSourceHash":old})
        self.client.list_files.return_value=[{"file_key":"uid/legacy/original.epub","book_hash":old}]
        with patch("bridge.equivalent_epub", return_value=True):
            self.assertEqual(bridge.push_one(self.client,[row],self.book,"EPUB",self.path,None,True),"updated")
        self.client.put_file.assert_not_called()
        self.assertEqual(self.client.push_books.call_args.args[0][0]["hash"],old)

    def test_metadata_rewrite_different_content_blocked(self):
        old = "a" * 32
        row = self.row(book_hash=old, metadata={"identifier":"urn:uuid:a1","calibreSourceHash":old})
        self.client.list_files.return_value=[{"file_key":"uid/"+bridge.book_file_name(old,"EPUB")}]
        with patch("bridge.equivalent_epub", return_value=False):
            self.assertEqual(bridge.push_one(self.client,[row],self.book,"EPUB",self.path,None,True),"blocked_changed_file")
            with self.assertRaises(bridge.SyncError):
                bridge.confirmed_row(self.client,[row],self.book,"EPUB",self.path)
        self.client.push_books.assert_not_called()

    def test_snapshot(self):
        self.client._api.side_effect=[{"configs":[{"progress":0.5}]},{"notes":[{"id":"1","text":"trecho"}]}]
        result=bridge.pull_snapshot(self.client,self.row())
        self.assertEqual(result["notes"][0]["text"],"trecho")
        self.assertEqual(result["configs"][0]["progress"],0.5)

    def test_reject_outside_path(self):
        with self.assertRaises((ValueError,FileNotFoundError)):
            bridge.safe_path(self.root,"../../etc/passwd")

    def test_private_json(self):
        f=self.root/"private.json"
        bridge.private_json(f,{"x":1})
        self.assertEqual(json.loads(f.read_text()),{"x":1})
        self.assertEqual(f.stat().st_mode & 0o777,0o600)

    def test_catalog(self):
        db=sqlite3.connect(self.root/"metadata.db")
        db.executescript("""
        CREATE TABLE books(id INTEGER, title TEXT,uuid TEXT,path TEXT,pubdate TEXT,series_index REAL);
        INSERT INTO books VALUES(1,'Livro','a1','.', '0101-01-01', 1);
        CREATE TABLE data(book INTEGER, format TEXT, name TEXT);
        INSERT INTO data VALUES(1,'EPUB','book');
        CREATE TABLE comments(book INTEGER,text TEXT);
        CREATE TABLE identifiers(book INTEGER,type TEXT,val TEXT);
        """)
        for table, fk, field in [("authors","author","name"),("tags","tag","name"),
                ("languages","lang_code","lang_code"),("publishers","publisher","name"),
                ("series","series","name")]:
            db.executescript(f"CREATE TABLE {table}(id INTEGER,{field} TEXT); CREATE TABLE books_{table}_link(book INTEGER,{fk} INTEGER);")
        db.executescript("INSERT INTO authors VALUES(1,'Autor'); INSERT INTO books_authors_link VALUES(1,1);")
        db.commit(); db.close()
        cat=bridge.Catalog(self.root)
        try:
            book,fmt,path,cover=cat.book(1)
            self.assertEqual(book["authors"],["Autor"])
            self.assertEqual(fmt,"EPUB")
            self.assertIsNone(book["pubdate"])
            with self.assertRaises(sqlite3.OperationalError):
                cat.db.execute("DELETE FROM books")
        finally:
            cat.close()

if __name__ == "__main__":
    unittest.main()
