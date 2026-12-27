import json
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from desired import Managed, GRACE_SECONDS, remove_managed, removal_progress, removal_record, report_run, reconcile
from bridge import SyncError

class DesiredTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.state=Path(self.tmp.name)
        self.m=Managed(self.state/"inventory.json","user",True)
        self.client=Mock(); self.cwng=Mock(); self.cat=Mock()
        self.book={"title":"Livro","authors":["Autor"],"uuid":"uuid1","tags":[],"source_hash":"a"*32}
        self.row={"book_hash":"a"*32,"meta_hash":"b"*32,"format":"EPUB","title":"Livro","author":"Autor","user_id":"user","metadata":{"identifier":"urn:uuid:uuid1"}}
        self.m.track(101,self.book,self.row)
        self.entry=self.m.data["uuid1"]
        self.cat.book.return_value=(self.book,"EPUB",self.state/"book.epub",None)
        self.client.pull_books.return_value=[self.row]
        self.conf={"url":"https://example.invalid","username":"u"}
        self.snap={"book":self.row,"notes":[],"configs":[]}
        self.blob={"file_key":"user/Readest/Books/"+self.row["book_hash"]+"/original.epub","book_hash":self.row["book_hash"]}
        self.client.list_files.return_value=[self.blob]
        self.now=200000
    def tearDown(self): self.tmp.cleanup()
    def call(self,apply=True):
        return remove_managed(self.cat,self.client,self.cwng,self.conf,self.state,self.m,self.entry,apply,self.now)
    def mature(self):
        self.entry["missing_since"]=self.now-GRACE_SECONDS
    @patch("desired.equivalent_epub",return_value=False)
    @patch("desired.exact_snapshot")
    def test_first_missing_dry_run(self,snapshot,equiv):
        snapshot.return_value=self.snap
        self.call(False)
        self.assertNotIn("missing_since",self.entry)
        self.client.push_books.assert_not_called()
        self.client.delete_file.assert_not_called()

    @patch("desired.equivalent_epub",return_value=True)
    @patch("desired.sync_reading",return_value=1)
    def test_immediate_removal_checks_notes(self,sync,equiv):
        self.assertNotIn("missing_since",self.entry)
        with self.assertRaisesRegex(SyncError,"pendências de anotação"):
            self.call(True)
        self.assertEqual(self.entry["missing_since"],self.now)
        sync.assert_called_once()
        self.client.push_books.assert_not_called()
    def test_retag_cancels(self):
        self.mature()
        self.book["tags"]=["@readest"]
        self.call()
        self.assertNotIn("missing_since",self.entry)
        self.client.push_books.assert_not_called()
    def test_identity_changed(self):
        self.book["uuid"]="another"
        with self.assertRaises(SyncError): self.call()
        self.client.push_books.assert_not_called()
    def test_unmanaged_never_tracked_wrong_account(self):
        with self.assertRaises(SyncError): self.m.track(101,self.book,dict(self.row,user_id="another"))
    def test_progress_unconfirmed(self):
        self.snap["configs"]=[{"progress":"[2,10]","xpointer":"/body/DocFragment[1]/body/p/text().2"}]
        self.cwng.progress.return_value={"calibre_book_id":101,"progress":"different","percentage":.2}
        with self.assertRaises(SyncError): removal_progress(self.cwng,101,self.book["source_hash"],self.snap)
    def test_progress_confirmed(self):
        xp="/body/DocFragment[1]/body/p/text().2"
        self.snap["configs"]=[{"progress":"[2,10]","xpointer":xp}]
        self.cwng.progress.return_value={"calibre_book_id":101,"progress":xp,"percentage":.2}
        self.assertEqual(removal_progress(self.cwng,101,self.book["source_hash"],self.snap)["progress"],xp)
    def test_tombstone_keeps_identity(self):
        rec=removal_record(self.book,self.row)
        self.assertEqual(rec["metadata"],self.row["metadata"])
        self.assertEqual(rec["hash"],self.row["book_hash"])
        self.assertGreater(rec["deletedAt"],0)
    @patch("desired.equivalent_epub",return_value=True)
    @patch("desired.sync_reading",return_value=1)
    def test_pending_blocks(self,sync,confirmed):
        self.mature(); confirmed.return_value=self.row
        with self.assertRaises(SyncError): self.call()
        self.client.push_books.assert_not_called()
    @patch("desired.equivalent_epub",return_value=True)
    @patch("desired.make_plan",return_value=([],[],{}))
    @patch("desired.exact_snapshot")
    @patch("desired.confirmed_row")
    @patch("desired.sync_reading",return_value=0)
    def test_removal_apply(self,sync,confirmed,snapshot,plan,equiv):
        self.assertNotIn("missing_since",self.entry)
        confirmed.return_value=self.row; snapshot.return_value=self.snap
        self.cwng.annotations.return_value=[]
        deleted=dict(self.row,deleted_at="2026-12-12T00:00:00Z")
        self.client.pull_books.side_effect=[[self.row],[self.row],[deleted],[deleted]]
        self.client.list_files.side_effect=[[self.blob],[self.blob],[self.blob],[]]
        self.call()
        self.client.push_books.assert_called_once()
        self.client.delete_file.assert_called_once_with(self.blob["file_key"])
        self.assertTrue(list(self.state.rglob("removal/*/*.json")))
        self.assertFalse(self.m.data)
    def test_status_report(self):
        report_run(self.state,False,lambda:print("101: exemplo"))
        d=json.loads((self.state/"reconcile-plan.json").read_text())
        self.assertIn("101: exemplo",d["report"])

    @patch("desired.fetch_cloud_file",return_value=io.BytesIO(b"test"))
    @patch("desired.exact_snapshot")
    def test_pdf_with_notes_blocks_removal(self,snapshot,confirmed):
        self.entry["format"]="PDF"
        path=self.state/"book.pdf"; path.write_bytes(b"test")
        self.cat.book.return_value=(self.book,"PDF",path,None)
        self.client.list_files.return_value=[dict(self.blob,file_key="user/original.pdf")]
        self.mature()
        snapshot.return_value={"book":self.row,"notes":[{"id":"existing"}],"configs":[]}
        with self.assertRaises(SyncError): self.call()
        self.client.push_books.assert_not_called()
        self.client.delete_file.assert_not_called()
    
    def test_missing_catalog_book_blocks(self):
        self.cat.book.side_effect=ValueError("not found")
        with self.assertRaises(ValueError): self.call()
        self.client.push_books.assert_not_called()

    def test_dry_run_does_not_persist_inventory(self):
        m=Managed(self.state/"dry.json","user",False)
        m.track(101,self.book,self.row)
        self.assertFalse(m.path.exists())

    @patch("desired.equivalent_epub",return_value=True)
    @patch("desired.sync_reading",return_value=1)
    def test_previous_wait_record_does_not_delay(self,sync,equiv):
        self.entry["missing_since"]=self.now
        with self.assertRaisesRegex(SyncError,"pendências de anotação"):
            self.call()
        sync.assert_called_once()
        self.client.push_books.assert_not_called()

    @patch("desired.account_uid",return_value="user")
    @patch("desired.Managed")
    @patch("desired.remove_managed")
    def test_targeted_override(self,remove,managed,uid):
        self.cat.root="/library"
        self.cat.tagged_ids.return_value=[]
        managed.return_value.data={"uuid1":self.entry,"uuid2":{"id":102,"uuid":"uuid2","hash":"b"*32}}
        reconcile(self.cat,self.client,self.cwng,self.conf,self.state,False,101)
        remove.assert_called_once()
        self.assertEqual(remove.call_args.args[-3],False)
        self.assertEqual(remove.call_args.args[-1],0)

    @patch("desired.equivalent_epub",return_value=False)
    @patch("desired.exact_snapshot")
    def test_divergent_with_notes_still_blocked(self,snapshot,equiv):
        self.mature()
        snapshot.return_value=dict(self.snap,notes=[{"id":"live"}])
        with self.assertRaisesRegex(SyncError,"dados de leitura"):
            self.call()
        self.client.push_books.assert_not_called()
        self.client.delete_file.assert_not_called()

    @patch("desired.equivalent_epub",return_value=False)
    @patch("desired.exact_snapshot")
    @patch("desired.fetch_cloud_file")
    def test_divergent_empty_archived_then_removed(self,fetch,snapshot,equiv):
        self.mature()
        snapshot.return_value=self.snap
        fetch.side_effect=lambda *a:io.BytesIO(b"old epub bytes")
        deleted=dict(self.row,deleted_at="2026-12-12T00:00:00Z")
        self.client.pull_books.side_effect=[[self.row],[self.row],[self.row],[deleted],[deleted]]
        self.client.list_files.side_effect=[[self.blob],[self.blob],[self.blob],[self.blob],[]]
        self.call()
        backup=next(self.state.rglob("removal/*/*.epub"))
        self.assertEqual(backup.read_bytes(),b"old epub bytes")
        self.assertTrue(list(self.state.rglob("removal/*/*.json")))
        self.client.delete_file.assert_called_once_with(self.blob["file_key"])
        self.cwng.annotations.assert_not_called()

    @patch("desired.equivalent_epub",return_value=False)
    @patch("desired.exact_snapshot")
    @patch("desired.archive_remote",side_effect=OSError("disk error"))
    def test_divergent_backup_failure_blocks(self,archive,snapshot,equiv):
        self.mature(); snapshot.return_value=self.snap
        with self.assertRaises(OSError): self.call()
        self.client.push_books.assert_not_called()
        self.client.delete_file.assert_not_called()
