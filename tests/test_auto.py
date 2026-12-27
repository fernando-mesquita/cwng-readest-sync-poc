import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from bridge import Catalog, sync_tagged, SyncError

class TaggedTest(unittest.TestCase):
    def setUp(self):
        self.cat=Mock()
        self.client=Mock()
        self.cwng=Mock()
        self.state=Path("/unused")
        self.conf={"url":"https://example.invalid","username":"u"}
        self.row={"book_hash":"a"*32,"meta_hash":"b"*32}
        self.book={"tags":["@readest"],"source_hash":"a"*32}
        self.cat.book.return_value=(self.book,"EPUB",Path("/unused/book.epub"),None)
        self.cat.tagged_ids.return_value=[101]
    def call(self, apply=False, ids=(101,)):
        return sync_tagged(self.cat,self.client,self.cwng,self.conf,self.state,ids,apply)
    def test_exact_tag_selection(self):
        cat=Catalog.__new__(Catalog)
        cat.db=sqlite3.connect(":memory:")
        cat.db.executescript("""
        create table books(id integer); insert into books values(1),(2),(3),(4),(5);
        create table tags(id integer,name text collate nocase);
        insert into tags values(1,'@readest'),(2,'@readest-extra'),(3,'@READEST'),(4,'other');
        create table books_tags_link(book integer,tag integer);
        insert into books_tags_link values(1,1),(1,4),(2,2),(3,3),(4,4),(5,1),(5,1);
        """)
        self.assertEqual(cat.tagged_ids(),[1,5])
        cat.close()
    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.plan")
    def test_cover_guard_reaches_reading_sync(self, plan, reading):
        def verify(*args):
            guard=args[-1]
            guard.spine_count=12
            return "skip", self.row, {}, None, 0
        plan.side_effect=verify
        self.call(True)
        self.assertEqual(reading.call_args.args[-1].spine_count,12)

    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.confirmed_row")
    @patch("bridge.push_one",return_value="updated")
    @patch("bridge.plan")
    def test_cover_guard_revalidated_after_catalog_update(self, plan, push, confirm, reading):
        plan.return_value=("update",self.row,{},None,0)
        def reverify(*args):
            args[-1].spine_count=12
            return self.row
        confirm.side_effect=reverify
        self.call(True)
        self.assertEqual(reading.call_args.args[-1].spine_count,12)

    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.push_one")
    @patch("bridge.plan")
    def test_new_dry_run(self,plan,push,reading):
        plan.return_value=("new",None,{},None,0)
        self.call()
        push.assert_not_called(); reading.assert_not_called()
    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.push_one")
    @patch("bridge.plan")
    def test_existing_dry_run(self,plan,push,reading):
        plan.return_value=("update",self.row,{},None,0)
        self.call()
        push.assert_not_called()
        self.assertEqual(reading.call_args.args[6:9],(False,"none",False))
    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.confirmed_row")
    @patch("bridge.push_one",return_value="uploaded")
    @patch("bridge.plan")
    def test_new_apply(self,plan,push,confirm,reading):
        plan.return_value=("new",None,{},None,0)
        confirm.return_value=self.row
        self.call(True)
        push.assert_called_once()
        self.assertEqual(reading.call_args.args[6:9],(True,"none",False))
    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.push_one")
    @patch("bridge.plan")
    def test_removed_tag(self,plan,push,reading):
        plan.return_value=("update",self.row,{},None,0)
        self.cat.tagged_ids.return_value=[]
        self.call(True)
        push.assert_not_called(); reading.assert_not_called()
    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.push_one")
    @patch("bridge.plan")
    def test_blocked_file_does_not_abort_other_books(self,plan,push,reading):
        self.cat.tagged_ids.return_value=[101,102]
        plan.side_effect=[("blocked_changed_file",self.row,{},None,0),("skip",self.row,{},None,0)]
        with self.assertRaises(SyncError):
            self.call(True,(101,102))
        push.assert_not_called()
        self.assertEqual(reading.call_args.args[4],102)
    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.push_one")
    @patch("bridge.plan")
    def test_non_epub_skip(self,plan,push,reading):
        self.cat.book.return_value=(self.book,"PDF",Path("/unused"),None)
        self.call(True)
        plan.assert_not_called(); push.assert_not_called(); reading.assert_not_called()

    @patch("bridge.sync_reading",return_value=0)
    @patch("bridge.confirmed_row")
    @patch("bridge.reimport_one")
    @patch("bridge.plan")
    def test_desired_reimports_deleted(self,plan,reimport,confirm,reading):
        plan.return_value=("blocked_deleted",self.row,{},None,0)
        confirm.return_value=self.row
        managed=Mock()
        sync_tagged(self.cat,self.client,self.cwng,self.conf,self.state,[101],True,managed)
        reimport.assert_called_once()
        managed.track.assert_called_once_with(101,self.book,self.row,"EPUB")
        self.assertEqual(reading.call_args.args[6:9],(True,"none",False))

    @patch("bridge.sync_reading")
    @patch("bridge.plan")
    def test_desired_non_epub_tracks_no_notes_sync(self,plan,reading):
        self.cat.book.return_value=(self.book,"PDF",Path("/unused"),None)
        plan.return_value=("skip",self.row,{},None,0)
        managed=Mock()
        sync_tagged(self.cat,self.client,self.cwng,self.conf,self.state,[101],True,managed)
        managed.track.assert_called_once_with(101,self.book,self.row,"PDF")
        reading.assert_not_called()
