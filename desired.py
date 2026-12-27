"""Desired-state reconciliation; destructive operations require explicit apply.

Only books verified while tagged are managed, scoped to a Readest account,
CWNG account and library mount. No local files are deleted.
"""
import base64
import hashlib
import json
import math
import os
import tempfile
import time
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

from bridge import (SyncError, private_json, sync_tagged, sync_reading, confirmed_row,
                    exact_snapshot, account_key, match, row_uuid_value, readest_progress,
                    build_wire_book, merge_for_push, index, make_plan, cloud_epub_candidates,
                    file_sha256, fetch_cloud_epub, equivalent_epub, cloud_format_candidates, fetch_cloud_file)

GRACE_SECONDS = 0

class Managed:
    def __init__(self, path, uid, apply):
        self.path, self.uid, self.apply = Path(path), uid, apply
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}
        if not isinstance(self.data, dict):
            raise SyncError("Inventário inválido; nenhuma exclusão.")
        for k,v in self.data.items():
            if (not isinstance(v,dict) or not isinstance(v.get("id"),int)
                    or not isinstance(v.get("hash"),str)
                    or v.get("uuid") != k):
                raise SyncError("Inventário inválido; nenhuma exclusão.")

    def save(self):
        if self.apply:
            private_json(self.path, self.data)

    def track(self, book_id, book, row, fmt="EPUB"):
        if row.get("user_id") != self.uid or row_uuid_value(row) != book["uuid"].lower():
            raise SyncError("Não foi possível confirmar a identidade para o inventário.")
        u = book["uuid"].lower()
        self.data[u] = {"id":book_id,"uuid":u,"hash":row["book_hash"],"format":fmt}
        self.save()

def account_uid(client):
    client.ensure_fresh_token()
    try:
        raw=client.tokens["access_token"].split(".")[1]
        uid=json.loads(base64.urlsafe_b64decode(raw+"="*(-len(raw)%4)))["sub"]
        if not isinstance(uid,str) or not uid:
            raise ValueError()
        return uid
    except Exception:
        raise SyncError("Conta Readest não identificada; nenhuma exclusão.") from None

def removal_progress(cwng, book_id, h, snap):
    configs = [c for c in snap["configs"] if not c.get("deleted_at")]
    # A preference-only row does not hold a reading position.
    located = [c for c in configs if c.get("progress") is not None or c.get("location") or c.get("xpointer")]
    if not located:
        if snap["book"].get("progress") not in (None, 0, 0.0):
            raise SyncError("Progresso Readest sem localizador confirmado; remoção bloqueada.")
        return None
    rp=readest_progress(located)
    if not rp:
        raise SyncError("Posição Readest não verificável; remoção bloqueada.")
    cfg, ratio, _ = rp
    if ratio == 0 and not cfg.get("xpointer"):
        return None
    remote=cwng.progress(h)
    if (remote.get("calibre_book_id") != book_id or remote.get("progress") != cfg.get("xpointer")
            or type(remote.get("percentage")) not in (float,int)
            or not math.isfinite(remote["percentage"])
            or abs(remote["percentage"]-ratio)>0.01):
        raise SyncError("Salve a mesma posição no CWNG via KOSync antes de remover.")
    return remote

def removal_record(book, row, fmt="EPUB"):
    now=int(time.time()*1000)
    wire=build_wire_book(book,row["book_hash"],fmt,now)
    wire["metaHash"]=row["meta_hash"]
    wire["title"]=row.get("title") or ""
    wire["author"]=row.get("author") or ""
    wire["tags"]=row.get("tags") or []
    raw=row.get("metadata")
    wire["metadata"]=json.loads(raw) if isinstance(raw,str) else raw
    if not isinstance(wire["metadata"],dict):
        raise SyncError("Metadados remotos inválidos; remoção bloqueada.")
    wire["sourceTitle"]=row.get("source_title") or wire["title"]
    record=merge_for_push(wire,row,now)
    record["deletedAt"]=now
    return record

def assert_untagged(cat, entry, book):
    current, fmt, path, _ = cat.book(entry["id"])
    if (current["uuid"].lower()!=entry["uuid"] or "@readest" in current.get("tags",[])
            or current["source_hash"]!=book["source_hash"] or fmt!=entry.get("format","EPUB")):
        raise SyncError("Livro ou tag mudou durante a remoção; operação interrompida.")

def cleanup(cat, client, managed, entry, book):
    """Only after our confirmed tombstone and backup; retry after partial failure."""
    assert_untagged(cat,entry,book)
    h=entry["hash"]
    # Ensure the tombstone is still current and nobody reactivated the book.
    rows=client.pull_books()
    old=[r for r in rows if r.get("book_hash")==h and r.get("user_id")==managed.uid]
    if len(old)!=1 or not old[0].get("deleted_at") or row_uuid_value(old[0])!=entry["uuid"]:
        raise SyncError("Exclusão remota não confirmada; arquivos preservados.")
    if any(not r.get("deleted_at") and (row_uuid_value(r)==entry["uuid"] or r.get("book_hash")==h) for r in rows):
        raise SyncError("Há uma cópia ativa; arquivos preservados.")
    # Only exact keys verified before tombstoning; never delete a new object.
    for key, record in entry.get("cleanup",{}).items():
        assert_untagged(cat,entry,book)
        if any(not r.get("deleted_at") and (row_uuid_value(r)==entry["uuid"] or r.get("book_hash")==h)
               for r in client.pull_books()):
            raise SyncError("Cópia reativada; limpeza interrompida.")
        hits=[f for f in client.list_files(h) if f.get("file_key")==key]
        if not hits:
            continue
        if len(hits)!=1 or hits[0]!=record:
            raise SyncError("Arquivo remoto mudou; limpeza bloqueada.")
        client.delete_file(key)
        if any(f.get("file_key")==key for f in client.list_files(h)):
            raise SyncError("Limpeza de arquivo remoto não confirmada.")
    managed.data.pop(entry["uuid"],None)
    managed.save()
    print(f"{entry['id']}: removido do Readest; CWNG preservado.")

def archive_remote(client,row,files,fmt,target):
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd,"wb") as out, fetch_cloud_file(client,row,files,fmt) as remote:
            digest=hashlib.sha256()
            while chunk:=remote.read(1024*1024):
                out.write(chunk)
                digest.update(chunk)
            out.flush()
            os.fsync(out.fileno())
        with open(tmp,"rb") as saved:
            if file_sha256(saved)!=digest.digest():
                raise SyncError("Backup integral não confirmado; remoção bloqueada.")
        os.replace(tmp,target)
        return digest.hexdigest()
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def remove_managed(cat, client, cwng, conf, state, managed, entry, apply, now, grace=GRACE_SECONDS):
    bid=entry["id"]
    book, fmt, path, _=cat.book(bid)
    if book["uuid"].lower()!=entry["uuid"] or fmt!=entry.get("format","EPUB"):
        raise SyncError("Identidade local mudou; remoção bloqueada.")
    if "@readest" in book.get("tags",[]):
        if apply and ("missing_since" in entry or "cleanup" in entry):
            entry.pop("missing_since",None); entry.pop("cleanup",None); managed.save()
        return
    # Removal is evaluated immediately on the next reconciliation. Keep
    # the first observation only for recovery/cancellation of partial cleanup.
    if "missing_since" not in entry:
        print(f"{bid}: sem @readest; verificando remoção imediata.")
        if apply:
            entry["missing_since"]=now; managed.save()
    rows=client.pull_books()
    row=match(rows,book)
    if row and row.get("deleted_at") and "cleanup" in entry:
        if apply:
            cleanup(cat,client,managed,entry,book)
        else:
            print(f"{bid}: limpeza de arquivos remotos pendente.")
        return
    if not row or row.get("deleted_at"):
        # An external deletion must not authorize storage cleanup.
        if apply:
            managed.data.pop(entry["uuid"],None); managed.save()
        print(f"{bid}: já ausente no Readest.")
        return
    if (row.get("book_hash")!=entry["hash"] or row.get("user_id")!=managed.uid
            or row_uuid_value(row)!=entry["uuid"]):
        raise SyncError("Cópia remota diferente do inventário; remoção bloqueada.")
    if not row.get("meta_hash"):
        raise SyncError("Identidade remota incompleta; remoção bloqueada.")
    files=client.list_files(row["book_hash"])
    candidates=cloud_format_candidates(row["book_hash"],files,fmt)
    if len(candidates)!=1:
        raise SyncError("Arquivo remoto ambíguo; remoção bloqueada.")
    if fmt=="EPUB":
        equivalent=equivalent_epub(client,row,path,files)
    else:
        with path.open("rb") as local, fetch_cloud_file(client,row,files,fmt) as remote:
            equivalent=file_sha256(local)==file_sha256(remote)
    # A changed local file is not a reason to replay foreign locators.
    # If the tracked remote copy has no reading data, however, removal is
    # safe after saving the entire remote file. No equivalence bypass for
    # annotation sync, metadata updates or uploads.
    check_reading = fmt=="EPUB" and equivalent
    if check_reading:
        pending=sync_reading(client,cwng,conf,state,bid,row,apply,"none",False,book["source_hash"])
        if pending:
            raise SyncError("Existem pendências de anotação; remoção bloqueada.")
        snap=exact_snapshot(client,row)
        cs=cwng.annotations(bid,book["source_hash"])
        ledger_path=state/"sync-v02"/account_key(client,conf,row)/"ledger.json"
        ledger=json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
        actions,warnings,_=make_plan(snap["notes"],cs,ledger)
        if actions or warnings:
            raise SyncError("Anotações ainda não confirmadas; remoção bloqueada.")
        progress=removal_progress(cwng,bid,book["source_hash"],snap)
    else:
        snap=exact_snapshot(client,row)
        cs=[]
        progress=None
        if (any(not n.get("deleted_at") for n in snap["notes"])
                or any(not c.get("deleted_at") for c in snap["configs"])
                or row.get("progress") not in (None,0,0.0)):
            raise SyncError("Cópia divergente ou formato sem sincronização de leitura e com dados de leitura; remoção bloqueada.")
        if not equivalent:
            print(f"{bid}: cópia divergente sem dados de leitura ativos; remoção exige backup integral do arquivo remoto.")
    # Preserve only exact book file and recognized cover in the same group.
    keys={candidates[0]["file_key"]:candidates[0]}
    for f in files:
        key=f.get("file_key","")
        if (f.get("book_hash")==row["book_hash"] and not f.get("replica_kind")
                and not f.get("replica_id") and key.lower().endswith("/cover.png")):
            keys[key]=f
    print(f"{bid}: elegível para remoção segura do Readest.")
    if not apply:
        return
    # Revalidate all evidence and store the full available backup.
    assert_untagged(cat,entry,book)
    fresh=client.pull_books()
    if match(fresh,book)!=row or exact_snapshot(client,row)!=snap or (check_reading and cwng.annotations(bid,book["source_hash"])!=cs):
        raise SyncError("Dados mudaram durante a remoção; repita.")
    if (check_reading and removal_progress(cwng,bid,book["source_hash"],snap)!=progress) or client.list_files(row["book_hash"])!=files:
        raise SyncError("Posição ou arquivos mudaram durante a remoção; repita.")
    backup=state/"removal"/str(bid)/f"{time.time_ns()}.json"
    backup_info={"readest":snap,"cwng":cs,"progress":progress,"files":files}
    if not equivalent:
        # No destructive request until the original remote file is durably saved.
        from wire import EXTS
        binary=backup.with_suffix("."+EXTS[fmt])
        digest=archive_remote(client,row,files,fmt,binary)
        backup_info["remote_backup"]={"filename":binary.name,"sha256":digest}
        assert_untagged(cat,entry,book)
        if (match(client.pull_books(),book)!=row or exact_snapshot(client,row)!=snap
                or client.list_files(row["book_hash"])!=files):
            raise SyncError("Dados remotos mudaram durante o backup; remoção bloqueada.")
    private_json(backup,backup_info)
    entry["cleanup"]=keys
    managed.save()
    client.push_books([removal_record(book,row,fmt)])
    cleanup(cat,client,managed,entry,book)

def reconcile(cat,client,cwng,conf,state,apply,test_removal=None):
    uid=account_uid(client)
    scope=hashlib.sha256(json.dumps([uid,conf["url"],conf["username"].lower(),str(cat.root)]).encode()).hexdigest()
    managed=Managed(state/"managed-v04"/(scope+".json"),uid,apply)
    ids=cat.tagged_ids()
    if test_removal is not None:
        selected=[v for v in managed.data.values() if v["id"]==test_removal]
        if len(selected)!=1 or test_removal in ids:
            raise SyncError("Teste exige um livro único já gerenciado e sem @readest.")
        print(f"Teste de remoção: somente o livro {test_removal}, sem período de espera. Outros livros não serão excluídos nesta execução.")
    print(f"{len(ids)} livros com @readest; {len(managed.data)} livros gerenciados.")
    # Seeing a tag again cancels removal, even if that book's sync fails.
    # A pending cleanup is cancelled; reimport will recover the tagged book.
    for v in managed.data.values():
        if v["id"] in ids and ("missing_since" in v or "cleanup" in v):
            v.pop("missing_since",None)
            v.pop("cleanup",None)
            managed.save()
    # First process every desired book; any failure prevents this cycle's deletions.
    if ids:
        sync_tagged(cat,client,cwng,conf,state,ids,apply,managed)
    # No absent book is inferred from an empty remote listing. Each removal
    # verifies live local identity and its exact tracked remote row.
    now=time.time()
    blocked=0
    for entry in list(managed.data.values()):
        if test_removal is not None and entry["id"] != test_removal:
            continue
        try:
            remove_managed(cat,client,cwng,conf,state,managed,entry,apply,now,
                           GRACE_SECONDS)
        except (SyncError,ValueError,OSError) as exc:
            blocked+=1
            print(f"{entry['id']}: remoção bloqueada ({str(exc) if isinstance(exc,SyncError) else type(exc).__name__}).")
    if not apply:
        print("Planejamento: nenhuma exclusão, upload ou alteração remota executada.")
    if blocked:
        raise SyncError("Há remoções bloqueadas; revise o relatório.")


class ReportOutput:
    def __init__(self, original):
        self.original=original
        self.buffer=io.StringIO()
    def write(self, text):
        self.original.write(text)
        self.buffer.write(text)
        return len(text)
    def flush(self):
        self.original.flush()

def report_run(state, apply, operation):
    output=ReportOutput(sys.stdout)
    outcome="concluído"
    try:
        with redirect_stdout(output):
            operation()
    except Exception as exc:
        outcome="bloqueado ou incompleto"
        with redirect_stdout(output):
            print(str(exc) if isinstance(exc,SyncError) else f"Falha ({type(exc).__name__}).")
        raise
    finally:
        private_json(state/("reconcile-apply.json" if apply else "reconcile-plan.json"),
                     {"at":int(time.time()),"outcome":outcome,"report":output.buffer.getvalue()})

def show_status(state):
    from datetime import datetime
    for mode in ("apply","plan"):
        path=state/("reconcile-"+mode+".json")
        if not path.exists():
            print(f"{mode}: nenhuma execução registrada.")
            continue
        report=json.loads(path.read_text())
        when=datetime.fromtimestamp(report["at"]).astimezone().isoformat()
        print(f"--- {mode}: {when} — {report['outcome']} ---")
        print(report["report"].rstrip())
