"""Conservative EPUB equivalence for metadata-only rewrites.

Archives can differ in compression, timestamps, entry order and package
metadata. All reading resources and the package's manifest/spine must agree.
No archive is extracted and no book is overwritten or uploaded by this check.
"""
import hashlib
import posixpath
from dataclasses import dataclass
import re
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

from api import partial_md5
from reading_sync import SyncError, NoRedirect
from wire import book_file_name, EXTS

MAX_ARCHIVE = 512 * 1024 * 1024
MAX_EXPANDED = 1024 * 1024 * 1024
MAX_ENTRIES = 30000

OPF_NS = "{http://www.idpf.org/2007/opf}"

XHTML = "{http://www.w3.org/1999/xhtml}"
SVG = "{http://www.w3.org/2000/svg}"
XLINK = "{http://www.w3.org/1999/xlink}"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"

@dataclass
class CoverGuard:
    """Set only after a proved first-spine cover rewrite (never persisted)."""
    spine_count: int = 0

    def permits(self, xp):
        # Readest/CREngine DocFragment[N] is the 1-based spine index. Only
        # explicit text anchors in unchanged linear XHTML documents qualify.
        if not isinstance(xp, str) or len(xp) > 255:
            return False
        match = re.fullmatch(
            r"/body/DocFragment\[([1-9][0-9]*)\]/body(?:\[1\])?/"
            r"(?:[A-Za-z_][A-Za-z0-9_:-]*(?:\[[1-9][0-9]*\])?/)*"
            r"text\(\)(?:\[[1-9][0-9]*\])?(?:\.[0-9]+)?", xp)
        return bool(match and 2 <= int(match[1]) <= self.spine_count)

def manifest_items(package):
    manifests = package.findall(OPF_NS + "manifest")
    if len(manifests) != 1:
        return None
    manifest = manifests[0]
    if (manifest.text or "").strip():
        return None
    items = list(manifest)
    if any(i.tag != OPF_NS + "item" or len(i) or (i.text or "").strip()
           or (i.tail or "").strip() or not i.get("id") or not i.get("href")
           for i in items):
        return None
    if len({i.get("id") for i in items}) != len(items) or len({i.get("href") for i in items}) != len(items):
        return None
    return manifest

def generated_cover(z, package, opf, names, manifest):
    """Prove the narrow cover produced by Calibre, not arbitrary XHTML.

    Accept only the first, image-only, explicitly marked cover in a unique
    linear XHTML spine. Preserve all geometry, CSS, hrefs and image bytes.
    The only variable fields are language, invisible titles and XML/charset
    serialization. Return None for any unfamiliar shape.
    """
    if manifest is None:
        return None
    by_id = {i.get("id"): i for i in manifest}
    spines = package.findall(OPF_NS + "spine")
    if len(spines) != 1:
        return None
    spine = spines[0]
    if len(spine) < 2:
        return None
    ids = [r.get("idref") for r in spine]
    if len(set(ids)) != len(ids) or any(
        r.tag != OPF_NS + "itemref" or r.get("linear", "yes") != "yes"
        or set(r.attrib) - {"idref", "linear"} or r.get("idref") not in by_id
        or by_id[r.get("idref")].get("media-type") != "application/xhtml+xml"
        or by_id[r.get("idref")].get("fallback") is not None
        for r in spine):
        return None
    # Require an existing, unambiguous local resource for every spine item.
    # In particular do not infer DocFragment numbers from remote, escaped
    # or fallback references whose reader behavior we have not verified.
    if any("{http://www.w3.org/XML/1998/namespace}base" in e.attrib
           for e in (package, manifest, spine, *spine, *(by_id[i] for i in ids))):
        return None
    for i in ids:
        rel = by_id[i].get("href")
        if (not re.fullmatch(r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.xhtml", rel, re.I)
                or any(part in (".", "..") for part in rel.split("/"))
                or posixpath.join(posixpath.dirname(opf), rel) not in names):
            return None
    first = by_id[ids[0]]
    if (first.get("href") != "titlepage.xhtml"
            or sorted(first.get("properties", "").split()) != ["calibre:title-page", "svg"]):
        return None
    covers = [i for i in manifest if "cover-image" in i.get("properties", "").split()]
    if (len(covers) != 1 or covers[0].get("media-type") != "image/jpeg"
            or "{http://www.w3.org/XML/1998/namespace}base" in covers[0].attrib):
        return None
    href = covers[0].get("href")
    if not re.fullmatch(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.jpe?g", href, re.I):
        return None
    name = posixpath.join(posixpath.dirname(opf), first.get("href"))
    image = posixpath.join(posixpath.dirname(opf), href)
    if name not in names or image not in names or z.getinfo(name).file_size > 65536:
        return None
    # No DTD, entities, processing instructions or comments may disappear
    # in normalization. Only the optional XML declaration is accepted.
    try:
        raw = z.read(name).decode("utf-8").strip()
        raw = re.sub(r"^<\?xml\s+[^?]+\?>", "", raw, count=1)
        if "<!" in raw or "<?" in raw:
            return None
        root = ET.fromstring(raw)
    except (ET.ParseError, UnicodeError):
        return None
    if root.tag != XHTML + "html" or set(root.attrib) - {"lang", XML_LANG}:
        return None
    if any(not re.fullmatch(r"[A-Za-z0-9-]+", lang) for lang in root.attrib.values()):
        return None
    if len(set(root.attrib.values())) > 1:
        return None
    if [e.tag for e in root] != [XHTML + "head", XHTML + "body"]:
        return None
    head, body = root
    if head.attrib or body.attrib or len(head) != 4:
        return None
    charset = [e for e in head if e.tag == XHTML + "meta" and
               e.attrib == {"http-equiv": "Content-Type", "content": e.get("content")} and
               e.get("content", "").lower() == "text/html; charset=utf-8"]
    if len(charset) != 1 or list(head).index(charset[0]) not in (0, 3):
        return None
    rest = [e for e in head if e is not charset[0]]
    if [e.tag for e in rest] != [XHTML + "meta", XHTML + "title", XHTML + "style"]:
        return None
    marker, title, style = rest
    if (marker.attrib != {"name": "calibre:cover", "content": "true"}
            or title.attrib or style.attrib != {"type": "text/css", "title": "override_css"}
            or any(len(e) for e in head)):
        return None
    if len(body) != 1 or body[0].tag != XHTML + "div" or body[0].attrib or len(body[0]) != 1:
        return None
    svg = body[0][0]
    if svg.tag != SVG + "svg" or set(svg.attrib) != {
            "version", "width", "height", "viewBox", "preserveAspectRatio"}:
        return None
    children = list(svg)
    invisible_title = None
    if [e.tag for e in children] == [SVG + "title", SVG + "image"]:
        invisible_title, img = children
        if invisible_title.attrib or len(invisible_title):
            return None
    elif [e.tag for e in children] == [SVG + "image"]:
        img = children[0]
    else:
        return None
    if len(img) or set(img.attrib) != {"width", "height", XLINK + "href"} or img.get(XLINK + "href") != href:
        return None
    for e in root.iter():
        if (e.tail or "").strip() or (e not in (title, style, invisible_title) and (e.text or "").strip()):
            return None
    # Preserve rendering inputs and require the image resource to be byte
    # identical in the ordinary resource comparison below.
    signature = (tuple(sorted(svg.attrib.items())), tuple(sorted(img.attrib.items())),
                 (style.text or "").strip())
    return name, len(spine), signature

def xml_structure(e, parent=None):
    attrs = dict(e.attrib)
    # EPUB 3.3 §5.3.5: properties is a space-separated list of values.
    # Calibre can reorder the tokens during metadata write-back. Normalize
    # only manifest-item properties, not arbitrary XML attributes or child
    # order. Added/removed tokens and duplicate counts remain detectable.
    if (parent == OPF_NS + "manifest" and e.tag == OPF_NS + "item"
            and "properties" in attrs):
        attrs["properties"] = " ".join(sorted(filter(None, re.split(r"[ \t\r\n]+", attrs["properties"]))))
    return (e.tag, tuple(sorted(attrs.items())), (e.text or "").strip(),
            tuple((xml_structure(c, e.tag), (c.tail or "").strip()) for c in e))

def inspect_epub(file, allow_cover=False):
    """Return normalized parts, raw resource hashes and optional cover proof."""
    try:
        with zipfile.ZipFile(file) as z:
            infos = [x for x in z.infolist() if not x.is_dir()]
            if (len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > MAX_EXPANDED
                    or len({i.filename for i in infos}) != len(infos)):
                raise SyncError("EPUB com estrutura ou tamanho não suportado.")
            names = {i.filename for i in infos}
            if any(i.flag_bits & 1 for i in infos):
                raise SyncError("EPUB criptografado não suportado.")
            if "META-INF/container.xml" not in names:
                raise SyncError("EPUB sem arquivo container.xml.")
            container = ET.fromstring(z.read("META-INF/container.xml"))
            roots = [x.attrib.get("full-path") for x in container.iter()
                     if x.tag.split("}")[-1] == "rootfile"]
            if len(roots) != 1 or roots[0] not in names:
                raise SyncError("EPUB com múltiplos pacotes ou pacote ausente.")
            opf = roots[0]
            package = ET.fromstring(z.read(opf))
            metas = [x for x in package if x.tag.split("}")[-1] == "metadata"]
            if len(metas) != 1:
                raise SyncError("EPUB com metadados OPF ambíguos.")
            cover = None
            if allow_cover:
                manifest = manifest_items(package)
                cover = generated_cover(z, package, opf, names, manifest)
                if manifest is not None:
                    # Manifest order is not reading order. Normalize only
                    # a set of unique, ordinary item elements; never spine.
                    manifest[:] = sorted(manifest, key=lambda i: i.get("id"))
            raw = {opf: hashlib.sha256(z.read(opf)).hexdigest()}
            package.remove(metas[0])
            # The OPF identifier points into the excluded metadata element;
            # the attribute itself cannot affect the reading spine or CFI.
            package.attrib.pop("unique-identifier", None)
            result = {opf: hashlib.sha256(repr(xml_structure(package)).encode()).hexdigest()}
            for info in infos:
                if info.filename == opf:
                    continue
                digest = hashlib.sha256()
                with z.open(info) as f:
                    while chunk := f.read(1024*1024):
                        digest.update(chunk)
                result[info.filename] = raw[info.filename] = digest.hexdigest()
            return result, raw, cover
    except (zipfile.BadZipFile, ET.ParseError, KeyError, OSError, RuntimeError) as exc:
        raise SyncError("Não foi possível comparar os EPUBs com segurança.") from None

def epub_parts(file):
    """Original strict removal comparison, unchanged."""
    return inspect_epub(file)[0]

def cloud_format_candidates(h, files, fmt):
    """Prefer the exact native key; otherwise resolve by the API book hash
    and file extension, as Readest does for differing storage layouts.
    Never infer a book from a title or select between ambiguous candidates.
    """
    suffix = "/" + book_file_name(h, fmt)
    exact = []
    alternate = []
    for f in files:
        if not isinstance(f, dict):
            continue
        key = f.get("file_key")
        if (not isinstance(key, str) or not key.lower().endswith("." + EXTS[fmt])
                or f.get("replica_kind") or f.get("replica_id")):
            continue
        if f.get("book_hash") not in (None, h):
            continue
        if key.endswith(suffix) or key == suffix[1:]:
            exact.append(f)
        elif f.get("book_hash") == h:
            alternate.append(f)
    return exact or alternate


def cloud_epub_candidates(h, files):
    return cloud_format_candidates(h, files, "EPUB")

def fetch_cloud_epub(client, row, files):
    return fetch_cloud_file(client, row, files, "EPUB")

def fetch_cloud_file(client, row, files, fmt):
    h = row["book_hash"]
    hits = cloud_format_candidates(h, files, fmt)
    if len(hits) != 1:
        raise SyncError(f"Readest: EPUB original não identificado de forma única ({len(hits)} candidatos).")
    key = hits[0]["file_key"]
    size = hits[0].get("file_size")
    if type(size) is not int or not 0 < size <= MAX_ARCHIVE:
        raise SyncError("Readest: tamanho do EPUB não suportado.")
    signed = client._api("POST", "/storage/download", body={"fileKeys":[key]})
    url = signed.get("downloadUrls", {}).get(key) if isinstance(signed, dict) else None
    if not isinstance(url, str):
        raise SyncError("Readest: URL de verificação indisponível.")
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password:
        raise SyncError("Readest: URL de verificação inválida.")
    opener = urllib.request.build_opener(NoRedirect())
    tmp = tempfile.TemporaryFile()
    try:
        with opener.open(url, timeout=60) as res:
            remaining = size
            while remaining:
                chunk = res.read(min(1024*1024, remaining))
                if not chunk:
                    raise SyncError("Readest: EPUB de verificação incompleto.")
                tmp.write(chunk)
                remaining -= len(chunk)
            if res.read(1):
                raise SyncError("Readest: tamanho do EPUB diverge.")
        if partial_md5(tmp, size) != h:
            raise SyncError("Readest: checksum do EPUB baixado diverge do cadastro.")
        tmp.seek(0)
        return tmp
    except Exception:
        tmp.close()
        raise

def equivalent_epub(client, row, path, files, cover_guard=None):
    """Compare archives; optional cover exception only for catalog/notes.

    Deletion callers deliberately omit cover_guard and retain the exact
    previous equivalence rule. No remote changes are made here.
    """
    if cover_guard is not None:
        cover_guard.spine_count = 0
    with path.open("rb") as local:
        before, raw_before, local_cover = inspect_epub(local, cover_guard is not None)
    with fetch_cloud_epub(client, row, files) as remote:
        cloud, _, cloud_cover = inspect_epub(remote, cover_guard is not None)
    differing = sorted(k for k in before.keys() | cloud.keys()
                       if before.get(k) != cloud.get(k))
    cover_changed = bool(cover_guard is not None and local_cover is not None
                         and local_cover == cloud_cover
                         and differing == [local_cover[0]])
    if differing and not cover_changed:
        extensions = sorted({k.rsplit(".", 1)[-1] if "." in k else "(sem extensão)" for k in differing})
        print("EPUBs divergentes em %d recursos (%s); sincronização bloqueada."
              % (len(differing), ", ".join(extensions[:12])))
        return False
    # Compare raw local entries too, so even another metadata rewrite or
    # cover rewrite during verification requires a new check.
    with path.open("rb") as local:
        if inspect_epub(local, cover_guard is not None)[1] != raw_before:
            raise SyncError("EPUB local mudou durante a verificação. Repita.")
    if cover_changed:
        cover_guard.spine_count = local_cover[1]
        print("EPUB: regravação da capa Calibre confirmada; somente âncoras em capítulos intactos são permitidas.")
    return True
