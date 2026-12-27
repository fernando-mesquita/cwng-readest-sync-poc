import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from bridge import reimport_candidates, reimport_one, SyncError, partial_md5

class ReimportTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.state=Path(self.tmp.name)
        self.path=self.state/"test.epub"
        self.content=b"source book bytes"*100
        self.path.write_bytes(self.content)
        self.h=partial_md5(str(self.path))
        self.book={"title":"Livro","authors":["Autor"],"tags":[],"uuid":"uuid1","source_hash":self.h}
        self.old={"book_hash":"a"*32,"meta_hash":"b"*32,"deleted_at":"2026-01-01T00:00:00Z","metadata":{"identifier":"urn:uuid:uuid1"}}
        self.new=dict(self.old,book_hash=self.h,deleted_at=None)
        self.client=Mock()
        self.client.pull_books.return_value=[self.old]
        self.client.list_files.return_value=[]
        self.blob={"file_key":f"user/Readest/Books/{self.h}/{self.h}.epub","book_hash":self.h,"file_size":len(self.content)}
    def tearDown(self):
        self.tmp.cleanup()
    def call(self, apply=False):
        return reimport_one(self.client,self.state,101,self.book,"EPUB",self.path,None,apply)
    def test_active_blocked(self):
        with self.assertRaises(SyncError):
            reimport_candidates([self.old,self.new],self.book)
    def test_new_not_reimported(self):
        with self.assertRaises(SyncError):
            reimport_candidates([],self.book)
    def test_dry_run(self):
        with patch("bridge.exact_snapshot",return_value={"book":self.old,"notes":[],"configs":[]}):
            self.call()
        self.client.push_books.assert_not_called()
        self.assertFalse(list(self.state.rglob("*.json")))
    @patch("bridge.fetch_cloud_epub")
    @patch("bridge.upload")
    @patch("bridge.exact_snapshot")
    def test_apply_new_hash(self,snapshot,upload,fetch):
        snapshot.return_value={"book":self.old,"notes":[{"id":"old-note"}],"configs":[]}
        fetch.side_effect=lambda *args:io.BytesIO(self.content)
        self.client.pull_books.side_effect=[[self.old],[self.old],[self.old,self.new]]
        self.client.list_files.side_effect=[[],[],[self.blob]]
        self.call(True)
        upload.assert_called_once()
        rec=self.client.push_books.call_args.args[0][0]
        self.assertEqual(rec["hash"],self.h)
        self.assertNotEqual(rec["hash"],self.old["book_hash"])
        saved=json.loads(next(self.state.rglob("*.json")).read_text())
        self.assertEqual(saved["old"][0]["notes"],[{"id":"old-note"}])
    @patch("bridge.fetch_cloud_epub")
    @patch("bridge.upload")
    @patch("bridge.exact_snapshot")
    def test_reactivate_exact_reuses_blob(self,snapshot,upload,fetch):
        old=dict(self.old,book_hash=self.h,progress=0.5)
        self.client.pull_books.side_effect=[[old],[old],[self.new]]
        self.client.list_files.return_value=[self.blob]
        fetch.side_effect=lambda *args:io.BytesIO(self.content)
        snapshot.return_value={"book":old,"notes":[],"configs":[]}
        self.call(True)
        upload.assert_not_called()
        rec=self.client.push_books.call_args.args[0][0]
        self.assertEqual(rec["progress"],0.5)
        self.assertEqual(rec["metaHash"],old["meta_hash"])
        self.assertIsNone(rec["deletedAt"])
    @patch("bridge.fetch_cloud_epub",return_value=io.BytesIO(b"different"))
    @patch("bridge.exact_snapshot",return_value={"notes":[],"configs":[]})
    def test_existing_different_blob_blocks(self,snapshot,fetch):
        self.client.list_files.return_value=[self.blob]
        with self.assertRaises(SyncError):
            self.call(True)
        self.client.push_books.assert_not_called()
