import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from reading_sync import (CWNG, SyncError, c_id, r_id, make_plan, next_ledger,
                          to_c, to_r, progress_plan)
from bridge import confirmed_row, sync_reading

XP0 = "/body/DocFragment[7]/body/div/p[1]/text().343"
XP1 = "/body/DocFragment[7]/body/div/p[1]/text().381"
ROW = {"book_hash":"a"*32, "meta_hash":"b"*32, "user_id":"user"}
def r(rid="e123", text="Trecho", note="teste"):
    return {"id":rid,"book_hash":ROW["book_hash"],"type":"annotation",
            "text":text,"note":note,"style":"highlight","color":"yellow",
            "xpointer0":XP0,"xpointer1":XP1,"created_at":"2026-12-12T00:39:45Z"}
def c(cid="cw-original", text="Outro texto", note="comentário"):
    return {"annotation_id":cid,"highlighted_text":text,"note_text":note,
            "color":"yellow","type":"highlight","start_xpointer":XP0,"end_xpointer":XP1,
            "source":"webreader","hidden":False}
def mirror(rr):
    return c(c_id(rr["id"]), rr["text"], rr["note"])
class PlannerTest(unittest.TestCase):
    def test_both_new(self):
        actions,warnings,_=make_plan([r()],[c()],{})
        self.assertEqual({a[0] for a in actions},{"r2c","c2r"})
        self.assertFalse(warnings)
    def test_idempotent(self):
        a=r(); b=mirror(a)
        self.assertFalse(make_plan([a],[b],{})[0])
        self.assertIn(a["id"],next_ledger([a],[b],{}))
    def test_readest_edit(self):
        a=r(); b=mirror(a); ledger=next_ledger([a],[b],{})
        a["note"]="revisto"
        self.assertEqual(make_plan([a],[b],ledger)[0],[("r2c",a["id"],b["annotation_id"],False)])
        payload=to_c(a,b["annotation_id"],b)
        self.assertEqual(set(payload),{"annotation_id","note_text","color"})
    def test_cwng_edit(self):
        a=r(); b=mirror(a); ledger=next_ledger([a],[b],{})
        b["note_text"]="revisto"
        self.assertEqual(make_plan([a],[b],ledger)[0][0][0],"c2r")
        a["cfi"]="epubcfi(test)"
        self.assertEqual(to_r(b,a["id"],ROW,a)["cfi"],a["cfi"])
    def test_conflict(self):
        a=r(); b=mirror(a); ledger=next_ledger([a],[b],{})
        a["note"]="um"; b["note_text"]="outro"
        actions,warnings,_=make_plan([a],[b],ledger)
        self.assertFalse(actions); self.assertEqual(warnings[0][0],"conflito")
    def test_tombstone(self):
        a=r(); b=mirror(a); a["deleted_at"]="2026-12-12"
        actions,warnings,_=make_plan([a],[b],{})
        self.assertFalse(actions); self.assertIn("exclusão",warnings[0][0])
    def test_missing_mirror(self):
        a=r(); b=mirror(a); ledger=next_ledger([a],[b],{})
        self.assertFalse(make_plan([a],[],ledger)[0])
    def test_collision(self):
        a=r(); b=c(text="Trecho")
        actions,warnings,_=make_plan([a],[b],{})
        self.assertFalse(actions); self.assertEqual(len(warnings),2)
    def test_unknown_anchor(self):
        a=r(); a["xpointer0"]=None
        self.assertFalse(make_plan([a],[],{})[0])
    def test_tombstone_cwng_original_does_not_recreate(self):
        b=c(); a=r(r_id(b["annotation_id"]), b["highlighted_text"], b["note_text"]); b["hidden"]=True
        self.assertFalse(make_plan([a],[b],{})[0])
    def test_progress(self):
        configs=[{"progress":"[9,261]","xpointer":XP0,"view_settings":"{\"font\":12}"}]
        self.assertAlmostEqual(progress_plan("readest",configs,{},ROW)[2],9/261)
        p=progress_plan("cwng",configs,{"progress":XP1,"percentage":0.5},ROW)[1]
        self.assertEqual(p["xpointer"],XP1); self.assertIsNone(p["location"])
        self.assertEqual(p["viewSettings"],{"font":12})
        with self.assertRaises(SyncError): progress_plan("cwng",configs,{"percentage":0.5},ROW)
    def test_no_http_or_hidden_credentials(self):
        for url in ("http://example.com","https://user@site.test","https://site.test?secret=x"):
            with self.assertRaises(SyncError): CWNG(url,"u","p")
    def test_local_server_only(self):
        x=CWNG("http://127.0.0.1:8083","u","p")
        self.assertEqual(x.url,"http://127.0.0.1:8083")
        for url in ("http://127.0.0.1:8084","http://127.0.0.1:8083/other",
                    "http://127.0.0.1:8083?x=1","http://localhost:8083","http://10.0.0.5:8083"):
            with self.assertRaises(SyncError): CWNG(url,"u","p")
    def test_tag_add_only(self):
        cwng=CWNG("https://example.com","u","p"); cwng.login_session=Mock()
        cwng.request=Mock(side_effect=[{"id":101,"tags":"@example, #sample"},
                                      {"id":101,"tags":"@example, #sample, @readest"}])
        self.assertEqual(cwng.add_tag(101),"adicionada")
        self.assertEqual(cwng.request.call_args.args[2],{"tags":"@readest","list_mode":"add"})
    def test_verified_book_required(self):
        client=Mock(); client.list_files.return_value=[]
        book={"source_hash":ROW["book_hash"],"uuid":"uuid"}
        with self.assertRaises(SyncError): confirmed_row(client,[ROW],book)
    def test_cover_guard_blocks_unknown_or_cover_note_without_writes(self):
        from epub_identity import CoverGuard
        for anchor in ("/body/DocFragment[1]/body/div/text().1", None,
                       "/body/DocFragment[17]/body/p/text().1"):
            for side in ("readest", "cwng"):
                with self.subTest(anchor=anchor, side=side), tempfile.TemporaryDirectory() as t:
                    rr, cc = [r()], [c()]
                    if side == "readest":
                        rr[0]["xpointer0"] = anchor
                    else:
                        cc[0]["end_xpointer"] = anchor
                    client, cwng = Mock(), Mock()
                    cwng.annotations.return_value=cc
                    with patch("bridge.exact_snapshot", return_value={"notes":rr,"configs":[]}):
                        result=sync_reading(client,cwng,{},Path(t),101,ROW,True,"none",False,
                                            "local", CoverGuard(16))
                    self.assertEqual(result, 1)
                    client._api.assert_not_called()
                    cwng.push_annotation.assert_not_called()
                    cwng.push_progress.assert_not_called()
                    self.assertFalse(list(Path(t).iterdir()))

    def test_cover_guard_blocks_manual_progress_before_writes(self):
        from epub_identity import CoverGuard
        client, cwng=Mock(), Mock()
        cwng.annotations.return_value=[]
        with tempfile.TemporaryDirectory() as t, patch("bridge.exact_snapshot", return_value={"notes":[],"configs":[]}):
            with self.assertRaises(SyncError):
                sync_reading(client,cwng,{},Path(t),101,ROW,True,"readest",False,"local",CoverGuard(16))
            self.assertFalse(list(Path(t).iterdir()))
        client._api.assert_not_called()
        cwng.push_annotation.assert_not_called()
        cwng.push_progress.assert_not_called()

    def test_simulated_roundtrip_cover_rewrite(self):
        from epub_identity import CoverGuard
        self.simulated_roundtrip(CoverGuard(16))

    def test_simulated_roundtrip(self):
        self.simulated_roundtrip(None)

    def simulated_roundtrip(self, cover_guard):
        rr=[r()]; cc=[c()]
        client=Mock(); cwng=Mock()
        def snapshot(*a): return {"book":ROW,"notes":copy.deepcopy(rr),"configs":[]}
        cwng.annotations.side_effect=lambda *a:copy.deepcopy(cc)
        def push_c(book_id,h,payload):
            n=copy.deepcopy(payload); n.update(hidden=False)
            cc.append(n)
        cwng.push_annotation.side_effect=push_c
        def push_r(method,path,body):
            for n in body["notes"]:
                rr.append({"id":n["id"],"book_hash":n["bookHash"],"text":n["text"],
                           "note":n["note"],"color":n["color"],"type":n["type"],
                           "style":n["style"],"xpointer0":n["xpointer0"],"xpointer1":n["xpointer1"]})
            return {}
        client._api.side_effect=push_r
        with tempfile.TemporaryDirectory() as t, patch("bridge.exact_snapshot",side_effect=snapshot):
            state=Path(t); conf={"url":"https://example.com","username":"u"}
            sync_reading(client,cwng,conf,state,101,ROW,False,"none",True,cover_guard=cover_guard)
            self.assertEqual((len(rr),len(cc)),(1,1)); cwng.add_tag.assert_not_called()
            sync_reading(client,cwng,conf,state,101,ROW,True,"none",True,cover_guard=cover_guard)
            self.assertEqual((len(rr),len(cc)),(2,2)); cwng.add_tag.assert_called_once()
            sync_reading(client,cwng,conf,state,101,ROW,True,"none",False,cover_guard=cover_guard)
            self.assertEqual((len(rr),len(cc)),(2,2))
            self.assertTrue(list(state.rglob("ledger.json")))
            self.assertTrue(list(state.rglob("backups/*.json")))
if __name__=="__main__": unittest.main()
