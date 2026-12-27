"""Opt-in, conservative bridge via CWNG KOSync and Readest sync APIs."""
import base64
import hashlib
import http.cookiejar
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request

class SyncError(Exception):
    """Safe diagnostic (no private content, URLs or credentials)."""

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class CWNG:
    def __init__(self, url, username, password):
        u = urllib.parse.urlsplit(url)
        # Plain HTTP is allowed only on this container's loopback interface;
        # use Podman's --network container:cwng to share the CWNG network namespace.
        # No proxy and no redirects: credentials cannot travel to an external host.
        local = u.scheme == "http" and u.netloc == "127.0.0.1:8083" and u.path in ("", "/")
        if ((u.scheme != "https" and not local) or not u.hostname or u.username
                or u.password or u.query or u.fragment):
            raise SyncError("Use HTTPS ou http://127.0.0.1:8083 na rede compartilhada do CWNG.")
        self.url = url.rstrip("/")
        self.origin = u.scheme + "://" + u.netloc
        self.user, self.password = username, password
        self.basic = "Basic " + base64.b64encode(
            (username + ":" + password).encode()).decode()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}) if local else urllib.request.ProxyHandler(), NoRedirect(),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf = None
        self.logged_in = False

    def request(self, method, path, body=None, *, session=False):
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if not session:
            headers["Authorization"] = self.basic
        else:
            headers["Origin"] = self.origin
            if self.csrf:
                headers["X-CSRFToken"] = self.csrf
        req = urllib.request.Request(self.url + path, method=method, headers=headers,
            data=None if body is None else json.dumps(body).encode())
        try:
            with self.opener.open(req, timeout=45) as res:
                data = json.load(res)
        except urllib.error.HTTPError as e:
            raise SyncError(f"CWNG {method}: HTTP {e.code}. Verifique acesso, permissões e KOSync.") from None
        except (OSError, ValueError):
            raise SyncError("CWNG: conexão ou resposta JSON inválida.") from None
        if not isinstance(data, dict) or data.get("error"):
            raise SyncError("CWNG: resposta inesperada.")
        return data

    def auth(self):
        a = self.request("GET", "/kosync/users/auth")
        if a.get("authorized") != "OK":
            raise SyncError("CWNG: autenticação KOSync não confirmada.")

    def annotations(self, book_id, h):
        data = self.request("GET", "/kosync/syncs/annotations/" + h + "?text_quote=1")
        if data.get("book_known") is not True or data.get("calibre_book_id") != book_id:
            raise SyncError("CWNG não reconheceu o checksum deste EPUB; nenhum dado será escrito.")
        if not isinstance(data.get("annotations"), list):
            raise SyncError("CWNG: lista de anotações inválida.")
        return data["annotations"]

    def push_annotation(self, book_id, h, payload):
        data = self.request("PUT", "/kosync/syncs/annotations",
                            {"document": h, "annotations": [payload]})
        if (data.get("matched") is not True or data.get("calibre_book_id") != book_id
                or data.get("skipped", 0) or not any(data.get(k, 0) for k in ("created", "updated", "unchanged"))):
            raise SyncError("CWNG: gravação da anotação não confirmada.")

    def progress(self, h):
        return self.request("GET", "/kosync/syncs/progress/" + h + "?position_kinds=locator,percentage")

    def push_progress(self, book_id, h, xp, fraction):
        result = self.request("PUT", "/kosync/syncs/progress", {
            "document": h, "progress": xp, "percentage": fraction,
            "device": "CWNG-Readest Sync", "device_id": "cwng-readest-bridge-v02"})
        if result.get("calibre_book_id") != book_id:
            raise SyncError("CWNG: progresso não confirmado para o livro esperado.")

    def login_session(self):
        if self.logged_in:
            return
        self.csrf = self.request("GET", "/api/v1/auth/csrf", session=True).get("csrf_token")
        me = self.request("POST", "/api/v1/auth/login", {
            "username": self.user, "password": self.password, "remember": False}, session=True)
        if (str(me.get("name", "")).lower() != self.user.lower()
                or not me.get("role", {}).get("edit")):
            raise SyncError("CWNG: sessão de editor não confirmada; a tag não foi alterada.")
        self.csrf = self.request("GET", "/api/v1/auth/csrf", session=True).get("csrf_token")

        self.logged_in = True

    def add_tag(self, book_id):
        self.login_session()
        path = f"/api/v1/books/{book_id}/metadata"
        before = self.request("GET", path, session=True)
        if before.get("id") != book_id:
            raise SyncError("CWNG: metadados não correspondem ao livro.")
        tags = [s.strip() for s in before.get("tags", "").split(",") if s.strip()]
        if "@readest" in tags:
            return "já presente"
        result = self.request("POST", path, {"tags": "@readest", "list_mode": "add"}, session=True)
        after = [s.strip() for s in result.get("tags", "").split(",") if s.strip()]
        if result.get("id") != book_id or result.get("errors") or "@readest" not in after or not set(tags).issubset(after):
            raise SyncError("CWNG: inclusão da tag não confirmada; verifique os metadados.")
        return "adicionada"

def digest(prefix, value):
    return prefix + hashlib.sha256(value.encode()).hexdigest()[:32]

def c_id(rid):
    return digest("readest-", rid)

def r_id(cid):
    return digest("cwng-", cid)

def xp(value):
    return isinstance(value, str) and value.startswith("/body/") and len(value) <= 255

def content_r(r):
    return (r.get("text") or "", r.get("note") or "", r.get("color") or "")

def content_c(c):
    return (c.get("highlighted_text") or "", c.get("note_text") or "", c.get("color") or "")

def signature_r(r):
    return [*content_r(r), r.get("xpointer0"), r.get("xpointer1"), bool(r.get("deleted_at")),
            r.get("style"), bool(r.get("global")), bool(r.get("ink"))]

def signature_c(c):
    return [*content_c(c), c.get("start_xpointer"), c.get("end_xpointer"), bool(c.get("hidden")), c.get("type")]

def supported_r(r):
    return (r.get("type") == "annotation" and r.get("style") in (None, "highlight")
            and not r.get("global") and not r.get("ink") and bool(r.get("text"))
            and r.get("color") in ("yellow", "red", "green", "blue")
            and xp(r.get("xpointer0")) and xp(r.get("xpointer1")))

def supported_c(c):
    return (c.get("type") in (None, "highlight") and bool(c.get("highlighted_text"))
            and c.get("color") in ("yellow", "red", "green", "blue")
            and xp(c.get("start_xpointer")) and xp(c.get("end_xpointer")))

def to_c(r, cid, existing=None):
    if existing:
        # Existing web-reader anchors and provenance remain untouched.
        return {"annotation_id": cid, "note_text": r.get("note") or "", "color": r.get("color")}
    return {"annotation_id": cid, "source": "koreader", "type": "highlight",
            "position_type": "koreader_xpointer", "start_xpointer": r["xpointer0"],
            "end_xpointer": r["xpointer1"], "highlighted_text": r["text"],
            "note_text": r.get("note") or "", "color": r.get("color")}

def to_r(c, rid, row, existing=None):
    # XPointer-only notes are the contract used by the official KOReader plugin.
    # Preserve the CFI and other fields if the range is unchanged.
    now = int(time.time() * 1000)
    d = {"id": rid, "bookHash": row["book_hash"], "metaHash": row["meta_hash"],
         "type": "annotation", "style": "highlight", "text": c["highlighted_text"],
         "note": c.get("note_text") or "", "color": c.get("color"),
         "xpointer0": c["start_xpointer"], "xpointer1": c["end_xpointer"],
         "createdAt": existing.get("created_at") if existing else now, "updatedAt": now}
    if existing:
        if (existing.get("xpointer0"), existing.get("xpointer1")) == (d["xpointer0"], d["xpointer1"]):
            for key in ("cfi", "page", "crosspoint"):
                if existing.get(key) is not None:
                    d[key] = existing[key]
        else:
            raise SyncError("Alteração de intervalo: revisão manual necessária.")
    return d

def index(rows, key):
    result = {}
    for row in rows:
        k = row.get(key)
        if not isinstance(k, str) or not k or k in result:
            raise SyncError("Identidade de anotação ausente ou duplicada; sincronização bloqueada.")
        result[k] = row
    return result

def make_plan(rs, cs, ledger):
    """Plan read-only; no delete or automatic conflict overwrite."""
    rmap, cmap = index(rs, "id"), index(cs, "annotation_id")
    pairs = {}
    # Deterministic mirror identifiers allow safe retry after a partial commit.
    for rid, r in rmap.items():
        if c_id(rid) in cmap:
            pairs[rid] = c_id(rid)
    for cid, c in cmap.items():
        rid = r_id(cid)
        if rid in rmap:
            if rid in pairs and pairs[rid] != cid:
                raise SyncError("Mapeamento de notas ambíguo.")
            pairs[rid] = cid
    if len(set(pairs.values())) != len(pairs):
        raise SyncError("Mapeamento de notas ambíguo.")
    actions, warnings = [], []
    used = set(pairs.values())
    for rid, cid in pairs.items():
        r, c = rmap[rid], cmap[cid]
        if r.get("deleted_at") or c.get("hidden"):
            warnings.append(("exclusão não propagada", rid, cid))
            continue
        if not supported_r(r) or not supported_c(c):
            warnings.append(("tipo ou âncora incompatível", rid, cid))
            continue
        sr, sc = signature_r(r), signature_c(c)
        old = ledger.get(rid)
        if content_r(r) == content_c(c):
            if (r["xpointer0"], r["xpointer1"]) != (c["start_xpointer"], c["end_xpointer"]):
                warnings.append(("âncoras divergentes", rid, cid))
            continue
        if not old or old.get("cid") != cid:
            warnings.append(("divergência sem histórico", rid, cid))
            continue
        r_changed, c_changed = sr != old.get("r"), sc != old.get("c")
        if r_changed == c_changed:
            warnings.append(("conflito", rid, cid))
            continue
        # Range changes are intentionally not replayed because each reader
        # may retain engine-specific anchors; note/color edits are supported.
        if sr[3:5] != old["r"][3:5] or sc[3:5] != old["c"][3:5] or sr[0] != sc[0]:
            warnings.append(("intervalo/texto alterado", rid, cid))
            continue
        actions.append(("r2c" if r_changed else "c2r", rid, cid, False))
    for rid, r in rmap.items():
        if rid in pairs or r.get("deleted_at"):
            continue
        if rid.startswith("cwng-") or rid in ledger:
            warnings.append(("espelho sem original", rid, "")); continue
        if not supported_r(r):
            warnings.append(("Readest: tipo ou âncora incompatível", rid, "")); continue
        if any(not c.get("hidden") and (c.get("highlighted_text") or "") == r.get("text") for c in cs):
            warnings.append(("possível duplicidade por texto", rid, "")); continue
        actions.append(("r2c", rid, c_id(rid), True))
    for cid, c in cmap.items():
        if cid in used or c.get("hidden"):
            continue
        if cid.startswith("readest-") or any(v.get("cid") == cid for v in ledger.values()):
            warnings.append(("espelho sem original", "", cid)); continue
        if not supported_c(c):
            warnings.append(("CWNG: tipo ou âncora incompatível", "", cid)); continue
        if any(not r.get("deleted_at") and (r.get("text") or "") == c.get("highlighted_text") for r in rs):
            warnings.append(("possível duplicidade por texto", "", cid)); continue
        actions.append(("c2r", r_id(cid), cid, True))
    return actions, warnings, pairs

def next_ledger(rs, cs, old):
    rmap, cmap = index(rs, "id"), index(cs, "annotation_id")
    _, _, pairs = make_plan(rs, cs, old)
    result = dict(old)
    for rid, cid in pairs.items():
        r, c = rmap[rid], cmap[cid]
        if (not r.get("deleted_at") and not c.get("hidden") and content_r(r) == content_c(c)
                and supported_r(r) and supported_c(c)
                and (r["xpointer0"], r["xpointer1"]) == (c["start_xpointer"], c["end_xpointer"])):
            result[rid] = {"cid": cid, "r": signature_r(r), "c": signature_c(c)}
    return result

def readest_progress(configs):
    live = [c for c in configs if not c.get("deleted_at")]
    if len(live) != 1:
        return None
    c = live[0]
    try:
        p = json.loads(c["progress"]) if isinstance(c["progress"], str) else c["progress"]
        a, b = p
        if not (type(a) in (int, float) and type(b) in (int, float) and 0 <= a <= b and b > 0):
            return None
        if not xp(c.get("xpointer")):
            return None
        return c, a / b, b
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None

def progress_plan(direction, configs, remote, row):
    if direction == "none":
        return None
    rp = readest_progress(configs)
    if direction == "readest":
        if not rp:
            raise SyncError("Readest: progresso sem XPointer ou fração válida.")
        c, ratio, _ = rp
        return ("r2c", c["xpointer"], ratio)
    fraction = remote.get("percentage")
    if (not rp or not xp(remote.get("progress")) or type(fraction) not in (float, int)
            or not math.isfinite(fraction) or not 0 <= fraction <= 1):
        raise SyncError("CWNG: posição exata indisponível ou Readest sem escala de páginas conhecida.")
    c, _, total = rp
    # Retain preferences, but clear stale CFI so the new XPointer can win.
    payload = {"bookHash": row["book_hash"], "metaHash": row["meta_hash"],
               "location": None, "xpointer": remote["progress"],
               "progress": [round(fraction * total), total], "updatedAt": int(time.time()*1000)}
    for source, target in (("search_config","searchConfig"),("view_settings","viewSettings"),
                            ("rsvp_position","rsvpPosition"), ("tts_packs","ttsPacks")):
        if c.get(source) is not None:
            payload[target] = json.loads(c[source]) if isinstance(c[source], str) else c[source]
    return ("c2r", payload)
