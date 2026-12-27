"""CWNG–Readest bridge v0.4.4; mounted library stays read-only."""
import argparse
import fcntl
import hashlib
import base64
import getpass
import io
import json
import os
import sqlite3
import tempfile
import time
import urllib.parse
from pathlib import Path
from contextlib import closing

from reading_sync import (CWNG, SyncError, make_plan, next_ledger, to_c, to_r, progress_plan, content_r, content_c, signature_r, signature_c, index, readest_progress)
from epub_identity import CoverGuard, equivalent_epub, cloud_epub_candidates, fetch_cloud_epub, cloud_format_candidates, fetch_cloud_file
from api import ReadestClient, ReadestAPIError, partial_md5, partial_md5_bytes
from wire import (EXTS, book_file_name, cover_file_name, build_wire_book,
                  merge_for_push, pick_format,
                  plan_push, row_source_hash, cloud_book_hashes, metadata_uuid)

def private_json(path, data):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def safe_path(root, *parts):
    resolved = root.joinpath(*parts).resolve(strict=True)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError("Arquivo fora da biblioteca ou não regular")
    return resolved

class Catalog:
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        db = safe_path(self.root, "metadata.db")
        self.db = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA query_only = ON")

    def close(self):
        self.db.close()

    def ids(self):
        return [r[0] for r in self.db.execute("SELECT id FROM books ORDER BY id")]

    def tagged_ids(self):
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT b.id FROM books b JOIN books_tags_link l ON l.book=b.id "
            "JOIN tags t ON t.id=l.tag WHERE t.name=? COLLATE BINARY ORDER BY b.id",
            ("@readest",))]

    def relation(self, book_id, table, fk, field):
        # Identifiers are fixed call-site constants, never user input.
        sql = (f"SELECT t.{field} FROM {table} t JOIN books_{table}_link l "
               f"ON t.id=l.{fk} WHERE l.book=? ORDER BY l.rowid")
        return [r[0] for r in self.db.execute(sql, (book_id,))]

    def book(self, book_id):
        r = self.db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not r:
            raise ValueError(f"Livro {book_id} não encontrado")
        formats = {a["format"].upper(): a["name"] for a in self.db.execute(
            "SELECT format,name FROM data WHERE book=?", (book_id,))}
        fmt = pick_format(formats)
        if not fmt:
            raise ValueError(f"Livro {book_id}: sem formato compatível")
        path = safe_path(self.root, r["path"], formats[fmt] + "." + EXTS[fmt])
        def first(table, fk, field):
            return next(iter(self.relation(book_id, table, fk, field)), None)
        def scalar(sql):
            row = self.db.execute(sql, (book_id,)).fetchone()
            return row[0] if row else None
        pubdate = r["pubdate"]
        if pubdate and pubdate[:4].isdigit() and int(pubdate[:4]) < 1000:
            pubdate = None
        uuid = r["uuid"]
        if not uuid:
            raise ValueError("Livro sem UUID Calibre")
        raw_hash = partial_md5(str(path))
        book = dict(title=r["title"], authors=self.relation(book_id, "authors", "author", "name"),
                    languages=self.relation(book_id, "languages", "lang_code", "lang_code"),
                    publisher=first("publishers", "publisher", "name"), pubdate=pubdate,
                    comments=scalar("SELECT text FROM comments WHERE book=?"),
                    tags=sorted(self.relation(book_id, "tags", "tag", "name")),
                    series=first("series", "series", "name"), series_index=r["series_index"],
                    uuid=uuid, isbn=scalar("SELECT val FROM identifiers WHERE book=? AND lower(type)='isbn'"),
                    source_hash=raw_hash)
        try:
            cover = safe_path(self.root, r["path"], "cover.jpg").read_bytes()
        except FileNotFoundError:
            cover = None
        return book, fmt, path, cover

def match(rows, book):
    # Fail closed if multiple live candidates disagree, or a prior deletion exists.
    h, uuid = book["source_hash"], book["uuid"].lower()
    def row_uuid(row):
        meta = row.get("metadata") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                return None
        return metadata_uuid(meta)
    candidates = [r for r in rows if r.get("book_hash") == h or row_uuid(r) == uuid]
    live = [r for r in candidates if not r.get("deleted_at")]
    if len({r.get("book_hash") for r in live}) > 1:
        raise ValueError("Identidade ambígua: vários livros ativos correspondem")
    if live:
        if row_uuid(live[0]) not in (None, uuid):
            raise ValueError("Hash coincide, mas UUID diverge")
        return live[0]
    return candidates[0] if candidates else None

def row_uuid_value(row):
    meta = row.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return None
    return metadata_uuid(meta)

def metadata_only_equivalent(client, row, book, fmt, path, files=None, cover_guard=None):
    if (not row or row.get("deleted_at") or fmt != "EPUB" or path is None
            or row_uuid_value(row) != book["uuid"].lower()):
        return False
    h = row["book_hash"]
    files = client.list_files(h) if files is None else files
    if not cloud_epub_candidates(h, files):
        print("Readest: nenhum EPUB original correspondente no armazenamento.")
        return False
    return equivalent_epub(client, row, path, files,
                           cover_guard if cover_guard is not None else CoverGuard())

def cloud_blob_present(h, fmt, files):
    return len(cloud_format_candidates(h, files, fmt)) == 1

def plan(client, rows, book, fmt, cover, path=None, cover_guard=None):
    if cover_guard is not None:
        cover_guard.spine_count = 0
    row = match(rows, book)
    now = int(time.time() * 1000)
    wire = build_wire_book(book, book["source_hash"], fmt, now)
    cover_hash = partial_md5_bytes(cover) if cover else None
    if row and row.get("deleted_at"):
        return "blocked_deleted", row, wire, cover_hash, now
    # Partial hash collision risk: never replace an existing cloud file in this prototype.
    source_hash = book["source_hash"]
    if row and (row_source_hash(row) != source_hash or row["book_hash"] != source_hash):
        if not metadata_only_equivalent(client, row, book, fmt, path, cover_guard=cover_guard):
            return "blocked_changed_file", row, wire, cover_hash, now
        print("EPUB verificado: diferenças do pacote não alteram a estrutura de leitura; mantendo o livro original do Readest.")
        source_hash = row_source_hash(row)
        wire["metadata"]["calibreSourceHash"] = source_hash
        wire["metaHash"] = row.get("meta_hash") or wire["metaHash"]
    action = plan_push(row, wire, cover_hash, source_hash,
                       lambda h: cloud_blob_present(h, fmt, client.list_files(h)))
    if action["action"] == "replace":
        return "blocked_replace", row, wire, cover_hash, now
    return action["action"], row, wire, cover_hash, now

def upload(client, filename, f, size, book_hash):
    target = client.get_upload_url(filename, size, book_hash)
    client.put_file(target["uploadUrl"], f, size)

def push_one(client, rows, book, fmt, path, cover, apply=False):
    action, row, wire, cover_hash, now = plan(client, rows, book, fmt, cover, path)
    if not apply or action not in ("new", "update"):
        return action
    if action == "new":
        with path.open("rb") as f:
            size = os.fstat(f.fileno()).st_size
            if partial_md5(f, size) != book["source_hash"]:
                raise ValueError("Arquivo mudou durante a leitura: repetir planejamento")
            f.seek(0)
            upload(client, book_file_name(wire["hash"], fmt), f, size, wire["hash"])
    else:
        wire["hash"] = wire["bookHash"] = row["book_hash"]
        wire["metaHash"] = row.get("meta_hash") or wire["metaHash"]
    changed_cover = cover and (not row or cover_hash != row.get("cover_hash"))
    if changed_cover:
        upload(client, cover_file_name(wire["hash"]), io.BytesIO(cover), len(cover), wire["hash"])
    record = merge_for_push(wire, row, now, uploaded_at_ms=now if action=="new" else None,
                            cover_hash=cover_hash if changed_cover else None)
    client.push_books([record])
    return "uploaded" if action=="new" else "updated"

def pull_snapshot(client, row):
    h = row["book_hash"]
    q = urllib.parse.urlencode({"since": 0, "book": h, "meta_hash": row.get("meta_hash") or ""})
    # Use per-book queries. Keep raw timestamps, deleted_at and locations unmodified.
    result = {}
    for lane in ("configs", "notes"):
        payload = client._api("GET", f"/sync?type={lane}&{q}")
        if not isinstance(payload, dict) or payload.get("error") or payload.get("errors") or lane not in payload or not isinstance(payload[lane], list):
            raise ValueError("Resposta da API incompleta: " + lane)
        result[lane] = payload[lane]
    return {"book": row, **result}

def cwng_password():
    # Optional Podman secret file, never a password argument or an environment
    # variable containing the password. Interactive runs continue to prompt.
    supplied = os.environ.get("CWNG_PASSWORD_FILE")
    if not supplied:
        return getpass.getpass("Senha CWNG: ")
    path = Path(supplied)
    if not path.is_file() or not path.resolve().is_relative_to(Path("/run/secrets")):
        raise SyncError("CWNG_PASSWORD_FILE deve indicar um arquivo em /run/secrets.")
    if path.stat().st_mode & 0o077:
        raise SyncError("Arquivo de senha CWNG tem permissões excessivas.")
    password = path.read_text(encoding="utf-8").rstrip("\r\n")
    if not password:
        raise SyncError("Arquivo de senha CWNG vazio.")
    return password

def cwng_client(state):
    path = state / "cwng.json"
    if not path.exists():
        raise SyncError("Execute cwng-setup primeiro.")
    conf = json.loads(path.read_text())
    client = CWNG(conf["url"], conf["username"], cwng_password())
    client.auth()
    return client, conf


def confirmed_row(client, rows, book, fmt=None, path=None, cover_guard=None):
    if cover_guard is not None:
        cover_guard.spine_count = 0
    row = match(rows, book)
    if not row or row.get("deleted_at") or not row.get("meta_hash"):
        raise SyncError("Readest: livro ativo correspondente não encontrado.")
    h = row["book_hash"]
    files = client.list_files(h)
    if not cloud_blob_present(h, fmt or "EPUB", files):
        raise SyncError("Readest: arquivo na nuvem ausente ou ambíguo.")
    if row_source_hash(row) != book["source_hash"] or h != book["source_hash"]:
        if not metadata_only_equivalent(client, row, book, fmt, path, files, cover_guard):
            raise SyncError("Readest: conteúdo do EPUB mudou ou não pode ser confirmado; nenhum dado foi escrito.")
        print("EPUB verificado: conteúdo de leitura preservado; mantendo hash original do Readest.")
    return row


def exact_snapshot(client, row):
    snap = pull_snapshot(client, row)
    for lane in ("notes", "configs"):
        # Other copies with same meta_hash must not be replayed onto this file.
        snap[lane] = [v for v in snap[lane] if v.get("book_hash") == row["book_hash"]]
    return snap


def account_key(client, conf, row):
    uid = row.get("user_id")
    if not uid:
        try:
            raw = client.tokens["access_token"].split(".")[1]
            uid = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))["sub"]
        except Exception:
            raise SyncError("Não foi possível identificar a conta Readest.")
    key = json.dumps([conf["url"].rstrip("/"), conf["username"].lower(), uid, row["book_hash"]])
    return hashlib.sha256(key.encode()).hexdigest()


def sync_reading(client, cwng, conf, state, book_id, row, apply, progress_direction, tag, local_hash=None, cover_guard=None):
    # CWNG must resolve the current file, Readest must retain its original hash.
    h = local_hash or row["book_hash"]
    snap = exact_snapshot(client, row)
    cs = cwng.annotations(book_id, h)
    if cover_guard is not None and cover_guard.spine_count:
        # Do not apply or even update the ledger for ambiguous ranges.
        # Keep all notes intact on both sides pending manual review. The
        # automatic timer never moves progress; do not enable manual progress
        # for a rewritten cover either (CFI/position might refer to that page).
        if progress_direction != "none":
            raise SyncError("Capa regravada: transferência manual de progresso bloqueada.")
        unsafe = sum(not all(cover_guard.permits(n.get(k)) for k in ("xpointer0", "xpointer1"))
                     for n in snap["notes"] if not n.get("deleted_at"))
        unsafe += sum(not all(cover_guard.permits(n.get(k)) for k in ("start_xpointer", "end_xpointer"))
                      for n in cs if not n.get("hidden"))
        if unsafe:
            print(f"{book_id}: {unsafe} âncoras na capa ou não verificáveis; anotações preservadas sem alterações.")
            return unsafe
    key = account_key(client, conf, row)
    ledger_path = state / "sync-v02" / key / "ledger.json"
    ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
    actions, warnings, _ = make_plan(snap["notes"], cs, ledger)
    print(f"{book_id}: {sum(a[0]=='r2c' for a in actions)} Readest -> CWNG; "
          f"{sum(a[0]=='c2r' for a in actions)} CWNG -> Readest; {len(warnings)} pendências")
    for reason, rid, cid in warnings:
        print(f"  revisão: {reason} ({rid or '-'} / {cid or '-'})")
    pp = None
    remote = {}
    if progress_direction != "none":
        remote = cwng.progress(h)
        pp = progress_plan(progress_direction, snap["configs"], remote, row)
        print("  progresso: " + ("Readest -> CWNG" if pp[0]=="r2c" else "CWNG -> Readest (página aproximada, XPointer exato)"))
    if not apply:
        print("Planejamento: nada enviado nem alterado.")
        return len(warnings)
    # A periodic no-op must not create a new backup on every run.
    if not actions and not pp:
        updated = next_ledger(snap["notes"], cs, ledger)
        if updated != ledger:
            private_json(ledger_path, updated)
        if tag:
            print(f"{book_id}: tag @readest {cwng.add_tag(book_id)}")
        print(f"{book_id}: 0 anotações confirmadas; {len(warnings)} pendências preservadas")
        return len(warnings)
    backup = ledger_path.parent / "backups" / f"{time.time_ns()}.json"
    private_json(backup, {"readest": snap, "cwng": cs, "cwng_progress": remote, "ledger": ledger})
    rmap, cmap = index(snap["notes"], "id"), index(cs, "annotation_id")
    # Never send stale snapshots if something changed between planning and writing.
    if index(exact_snapshot(client, row)["notes"], "id") != index(snap["notes"], "id") or index(cwng.annotations(book_id, h), "annotation_id") != index(cs, "annotation_id"):
        raise SyncError("Anotações mudaram durante o planejamento. Repita com leitores fechados.")
    for direction, rid, cid, is_new in actions:
        if direction == "r2c":
            cwng.push_annotation(book_id, h, to_c(rmap[rid], cid, cmap.get(cid)))
        else:
            result = client._api("POST", "/sync", body={"books": [], "configs": [],
                "notes": [to_r(cmap[cid], rid, row, rmap.get(rid))]})
            if not isinstance(result, dict) or result.get("error"):
                raise SyncError("Readest: falha ao enviar anotação.")
    fresh = exact_snapshot(client, row)
    fresh_c = cwng.annotations(book_id, h)
    rnew, cnew = index(fresh["notes"], "id"), index(fresh_c, "annotation_id")
    for direction, rid, cid, _ in actions:
        if (rid not in rnew or cid not in cnew or rnew[rid].get("deleted_at") or cnew[cid].get("hidden") or content_r(rnew[rid]) != content_c(cnew[cid])
                or (rnew[rid].get("xpointer0"), rnew[rid].get("xpointer1")) != (cnew[cid].get("start_xpointer"), cnew[cid].get("end_xpointer"))):
            raise SyncError("Uma anotação não foi confirmada nas duas APIs. Backup preservado; revise antes de repetir.")
    private_json(ledger_path, next_ledger(fresh["notes"], fresh_c, ledger))
    private_json(state / "reading" / f"{book_id}.json", fresh)
    print(f"{book_id}: {len(actions)} anotações confirmadas; {len(warnings)} pendências preservadas")
    if tag:
        print(f"{book_id}: tag @readest {cwng.add_tag(book_id)}")
    if pp:
        if exact_snapshot(client, row)["configs"] != snap["configs"] or cwng.progress(h) != remote:
            raise SyncError("Progresso mudou durante o planejamento; não foi alterado.")
        if pp[0] == "r2c":
            cwng.push_progress(book_id, h, pp[1], pp[2])
            check = cwng.progress(h)
            if check.get("progress") != pp[1]:
                raise SyncError("CWNG: posição enviada mas não confirmada pelo GET.")
        else:
            client._api("POST", "/sync", body={"books": [], "notes": [], "configs": [pp[1]]})
            check = exact_snapshot(client, row)
            if not any(c.get("xpointer") == pp[1]["xpointer"] for c in check["configs"]):
                raise SyncError("Readest: posição enviada mas não confirmada pelo GET.")
            private_json(state / "reading" / f"{book_id}.json", check)
        print(f"{book_id}: progresso confirmado")
    return len(warnings)


def sync_tagged(cat, client, cwng, conf, state, ids, apply, managed=None):
    """Only exact @readest opt-ins; no deletion, no native progress writes."""
    rows = client.pull_books()
    completed = blocked = pending = skipped = 0
    for book_id in ids:
        try:
            book, fmt, path, cover = cat.book(book_id)
            if "@readest" not in book.get("tags", []):
                print(f"{book_id}: tag removida; ignorado.")
                skipped += 1
                continue
            if fmt != "EPUB" and managed is None:
                print(f"{book_id}: formato não EPUB; ignorado.")
                skipped += 1
                continue
            cover_guard = CoverGuard()
            action, row, _, _, _ = plan(client, rows, book, fmt, cover, path, cover_guard)
            print(f"{book_id}: catálogo: {action}")
            if action == "blocked_deleted" and managed is not None:
                if apply and book_id not in cat.tagged_ids():
                    skipped += 1
                    continue
                reimport_one(client, state, book_id, book, fmt, path, cover, apply)
                if not apply:
                    completed += 1
                    continue
                rows = client.pull_books()
                row = confirmed_row(client, rows, book, fmt, path, cover_guard)
                action = "skip"
            if action not in ("new", "update", "skip"):
                blocked += 1
                continue
            if action == "new" and not apply:
                print(f"{book_id}: envio será realizado somente com --apply.")
                completed += 1
                continue
            if apply and action in ("new", "update"):
                # Recheck opt-in and fetch fresh metadata before writes.
                if book_id not in cat.tagged_ids():
                    print(f"{book_id}: tag removida; ignorado.")
                    skipped += 1
                    continue
                rows = client.pull_books()
                result = push_one(client, rows, book, fmt, path, cover, True)
                print(f"{book_id}: catálogo: {result}")
                if result not in ("uploaded", "updated", "skip"):
                    blocked += 1
                    continue
                rows = client.pull_books()
                row = confirmed_row(client, rows, book, fmt, path, cover_guard)
            # plan already verified the existing identity and storage blob.
            # Do not download the unchanged EPUB a second time on each pass.
            if not row or not row.get("meta_hash"):
                raise SyncError("Readest: identificador de metadados ausente.")
            if managed is not None and apply:
                managed.track(book_id, book, row, fmt)
            if apply and book_id not in cat.tagged_ids():
                print(f"{book_id}: tag removida; anotações ignoradas.")
                skipped += 1
                continue
            if fmt == "EPUB":
                pending += sync_reading(client, cwng, conf, state, book_id, row,
                                        apply, "none", False, book["source_hash"], cover_guard)
            else:
                print(f"{book_id}: {fmt}; anotações não sincronizadas neste formato.")
            completed += 1
        except ReadestAPIError:
            # Authentication, quota or rate-limit failures should stop the batch.
            raise
        except (SyncError, ValueError, OSError) as exc:
            blocked += 1
            # Never log raw paths, signed URLs, tokens or annotation text.
            detail = str(exc) if isinstance(exc, SyncError) else type(exc).__name__
            print(f"{book_id}: bloqueado ({detail})")
    print(f"Resumo: {completed} processados; {skipped} ignorados; {blocked} bloqueados; {pending} pendências de anotação.")
    if not apply:
        print("Planejamento: nenhum livro, metadado ou anotação enviado.")
    if blocked:
        raise SyncError("Há livros bloqueados; revise o relatório. Outros livros podem ter sido processados.")


def reimport_candidates(rows, book):
    h, uuid = book["source_hash"], book["uuid"].lower()
    candidates = [r for r in rows if r.get("book_hash") == h or row_uuid_value(r) == uuid]
    if not candidates:
        raise SyncError("Reimportação exige um registro excluído correspondente; use push para livros novos.")
    if any(not r.get("deleted_at") for r in candidates):
        raise SyncError("Reimportação bloqueada: existe uma cópia ativa.")
    if any(row_uuid_value(r) not in (None, uuid) for r in candidates):
        raise SyncError("Reimportação bloqueada: identidade divergente.")
    if any(not r.get("book_hash") or not r.get("meta_hash") for r in candidates):
        raise SyncError("Reimportação bloqueada: identidade anterior incompleta.")
    exact = [r for r in candidates if r["book_hash"] == h]
    if len(exact) > 1:
        raise SyncError("Reimportação bloqueada: registros excluídos ambíguos.")
    return candidates, exact[0] if exact else None


def file_sha256(stream):
    stream.seek(0)
    digest = hashlib.sha256()
    while chunk := stream.read(1024 * 1024):
        digest.update(chunk)
    stream.seek(0)
    return digest.digest()


def reimport_one(client, state, book_id, book, fmt, path, cover, apply):
    """Explicit recovery of a user-deleted row. Never tombstone a live copy."""
    rows = client.pull_books()
    old, same = reimport_candidates(rows, book)
    h = book["source_hash"]
    snapshots = [exact_snapshot(client, row) for row in old]
    print(f"{book_id}: {len(old)} registros excluídos; "
          f"{sum(len(x['notes']) for x in snapshots)} registros de anotação disponíveis; "
          f"{sum(len(x['configs']) for x in snapshots)} registros de configuração disponíveis.")
    files = client.list_files(h)
    candidates = cloud_format_candidates(h, files, fmt)
    if len(candidates) > 1:
        raise SyncError("Reimportação bloqueada: EPUB de destino ambíguo.")
    with path.open("rb") as f:
        size = os.fstat(f.fileno()).st_size
        if partial_md5(f, size) != h:
            raise SyncError("EPUB local mudou; repita o planejamento.")
        local_digest = file_sha256(f)
        if candidates:
            with (fetch_cloud_epub(client, {"book_hash":h}, files) if fmt=="EPUB" else fetch_cloud_file(client, {"book_hash":h}, files, fmt)) as remote:
                if file_sha256(remote) != local_digest:
                    raise SyncError("Reimportação bloqueada: arquivo remoto de destino difere.")
        mode = "reativar_mesmo_hash" if same else "novo_hash"
        print(f"{book_id}: reimportação {mode}; {fmt} {'já existe, será reutilizado' if candidates else 'será enviado'}.")
        if not apply:
            return
        # Backup every accessible old row and its reading state. Do not replay
        # old locators onto another EPUB. The cloud may already have removed data.
        backup = state / "reimport" / str(book_id) / f"{time.time_ns()}.json"
        private_json(backup, {"old":snapshots, "target_hash":h})
        fresh, fresh_same = reimport_candidates(client.pull_books(), book)
        if fresh != old or fresh_same != same:
            raise SyncError("Registros mudaram durante o planejamento; repita.")
        latest_files = client.list_files(h)
        if latest_files != files:
            raise SyncError("Arquivos remotos mudaram durante o planejamento; repita.")
        if file_sha256(f) != local_digest:
            raise SyncError("EPUB local mudou durante a verificação; repita.")
        now = int(time.time() * 1000)
        wire = build_wire_book(book, h, fmt, now)
        if same:
            wire["metaHash"] = same["meta_hash"]
        if not candidates:
            upload(client, book_file_name(h, fmt), f, size, h)
        # Avoid replacing any previously stored cover during recovery.
        cover_present = any(str(v.get("file_key","")).lower().endswith(("/cover.png","/cover.jpg","/cover.jpeg")) for v in files)
        cover_hash = None
        if cover and not cover_present:
            upload(client, cover_file_name(h), io.BytesIO(cover), len(cover), h)
            cover_hash=partial_md5_bytes(cover)
        record = merge_for_push(wire, same, now, uploaded_at_ms=now, cover_hash=cover_hash)
        client.push_books([record])
    current = match(client.pull_books(), book)
    if not current or current.get("deleted_at") or current["book_hash"] != h:
        raise SyncError("Reimportação não confirmada; backup mantido. Verifique o Readest antes de repetir.")
    verified_files = client.list_files(h)
    if not cloud_blob_present(h, fmt, verified_files):
        raise SyncError("Reimportação não confirmou o EPUB remoto; backup mantido.")
    with (fetch_cloud_epub(client, current, verified_files) if fmt=="EPUB" else fetch_cloud_file(client, current, verified_files, fmt)) as remote:
        if file_sha256(remote) != local_digest:
            raise SyncError("Reimportação não confirmou a integridade do EPUB remoto; backup mantido.")
    print(f"{book_id}: reimportado; backup anterior preservado. Tag não alterada.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--library", default=os.environ.get("CALIBRE_LIBRARY", "/library"))
    p.add_argument("--state", default=os.environ.get("SYNC_STATE", "/state"))
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="Entrar por email/senha, no próprio terminal")
    sub.add_parser("list", help="Listar IDs e títulos locais")
    sub.add_parser("status", help="Consultar últimos relatórios de reconciliação")
    sub.add_parser("cwng-setup", help="Configurar URL e usuário CWNG; senha não é armazenada")
    sp = sub.add_parser("reimport", help="Planejar reimportação explícita de livros já excluídos no Readest")
    sp.add_argument("ids", type=int, nargs="+")
    sp.add_argument("--apply", action="store_true")
    sp = sub.add_parser("reconcile", help="Aplicar estado desejado @readest com remoção protegida")
    sp.add_argument("--apply", action="store_true")
    sp.add_argument("--test-removal", type=int, metavar="ID", help="Teste manual de remoção imediata, apenas para o ID indicado")
    sp = sub.add_parser("sync-tagged", help="Sincronizar EPUBs com a tag exata @readest")
    sp.add_argument("--apply", action="store_true")
    sp = sub.add_parser("sync-reading", help="Planejar/aplicar anotações nos dois sentidos")
    sp.add_argument("ids", type=int, nargs="+")
    sp.add_argument("--apply", action="store_true")
    sp.add_argument("--progress", choices=("none", "readest", "cwng"), default="none",
                    help="Origem do progresso, somente quando escolhida explicitamente")
    sp.add_argument("--no-tag", action="store_true")
    sp = sub.add_parser("tag", help="Adicionar @readest a livros confirmados na nuvem")
    sp.add_argument("ids", type=int, nargs="+")
    sp.add_argument("--apply", action="store_true", required=True)
    for name in ("plan", "push", "pull"):
        sp = sub.add_parser(name)
        sp.add_argument("ids", type=int, nargs="+", help="IDs Calibre selecionados")
        if name == "push":
            sp.add_argument("--apply", action="store_true", required=True, help="Autoriza envio dos IDs escolhidos")
    a = p.parse_args()
    state = Path(a.state).resolve()
    lib = Path(a.library).resolve()
    if state.is_relative_to(lib):
        p.error("Estado gravável deve ficar fora do acervo Calibre")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = open(state / ".sync.lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SyncError("Outra instância do sincronizador está em execução.")
    if a.command == "status":
        from desired import show_status
        show_status(state)
        return
    if a.command == "cwng-setup":
        url = input("URL do CWNG (HTTPS ou http://127.0.0.1:8083): ").strip().rstrip("/")
        username = input("Usuário CWNG: ").strip()
        cwng = CWNG(url, username, cwng_password())
        cwng.auth()
        private_json(state / "cwng.json", {"url": url, "username": username})
        print("CWNG autenticado; URL e usuário salvos. Senha não armazenada.")
        return
    token_path = state / "session.json"
    tokens = json.loads(token_path.read_text()) if token_path.exists() else None
    client = ReadestClient(tokens=tokens, on_tokens=lambda t: private_json(token_path, t))
    if a.command == "login":
        client.sign_in_password(input("Email Readest: ").strip(), getpass.getpass("Senha Readest: "))
        print("Sessão salva localmente.")
        return
    with closing(Catalog(lib)) as cat:
        if a.command == "list":
            for row in cat.db.execute("SELECT id,title FROM books ORDER BY id"):
                print(f"{row[0]}\t{row[1]}")
            return
        if a.command == "reconcile":
            from desired import reconcile, report_run
            def run_reconcile():
                cwng, conf = cwng_client(state)
                reconcile(cat, client, cwng, conf, state, a.apply, a.test_removal)
            report_run(state,a.apply,run_reconcile)
            return
        if a.command == "sync-tagged":
            ids = cat.tagged_ids()
            print(f"{len(ids)} livros com @readest.")
            if ids:
                cwng, conf = cwng_client(state)
                sync_tagged(cat, client, cwng, conf, state, ids, a.apply)
            return
        if len(set(a.ids)) != len(a.ids):
            p.error("IDs repetidos")
        rows = client.pull_books()
        cwng = conf = None
        if a.command in ("sync-reading", "tag") or (a.command == "push" and (state / "cwng.json").exists()):
            cwng, conf = cwng_client(state)
        for book_id in a.ids:
            book, fmt, path, cover = cat.book(book_id)
            if a.command == "reimport":
                reimport_one(client, state, book_id, book, fmt, path, cover, a.apply)
            elif a.command in ("sync-reading", "tag"):
                cover_guard = CoverGuard()
                row = confirmed_row(client, rows, book, fmt, path, cover_guard)
                if a.command == "tag":
                    cwng.annotations(book_id, book["source_hash"])
                    print(f"{book_id}: tag @readest {cwng.add_tag(book_id)}")
                    continue
                if fmt != "EPUB":
                    raise SyncError("A sincronização de leitura v0.2 é apenas para EPUB.")
                sync_reading(client, cwng, conf, state, book_id, row, a.apply, a.progress, not a.no_tag, book["source_hash"], cover_guard)
            elif a.command == "pull":
                row = match(rows, book)
                if not row or row.get("deleted_at"):
                    print(f"{book_id}: não encontrado no Readest")
                    continue
                snap = pull_snapshot(client, row)
                private_json(state / "reading" / f"{book_id}.json", snap)
                print(f"{book_id}: {len(snap['notes'])} anotações; {len(snap['configs'])} configurações")
            else:
                print(f"{book_id}: {push_one(client, rows, book, fmt, path, cover, a.command=='push')}")
                if a.command == "push":
                    # Re-read for subsequent books to avoid using a stale cloud index.
                    rows = client.pull_books()
                    if cwng:
                        row = confirmed_row(client, rows, book, fmt, path)
                        cwng.annotations(book_id, book["source_hash"])
                        print(f"{book_id}: tag @readest {cwng.add_tag(book_id)}")

if __name__ == "__main__":
    try:
        main()
    except SyncError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f"Falha ({type(exc).__name__}). Confira a sessão, caminhos e conectividade; nenhum detalhe sensível foi registrado.") from None
