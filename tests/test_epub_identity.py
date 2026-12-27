import io
import unittest
import zipfile
from epub_identity import epub_parts, SyncError

def epub(title="Original", chapter="Texto de leitura", spine="c", compression=zipfile.ZIP_STORED, duplicate=False, properties='calibre:title-page svg', href='chapter.xhtml'):
    result=io.BytesIO()
    with zipfile.ZipFile(result,"w",compression=compression) as z:
        z.writestr("mimetype","application/epub+zip")
        z.writestr("META-INF/container.xml",'<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>')
        z.writestr("book.opf",f'<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="u"><metadata><title>{title}</title><identifier id="u">uuid</identifier></metadata><manifest><item id="c" href="{href}" media-type="application/xhtml+xml" properties="{properties}"/></manifest><spine><itemref idref="{spine}"/></spine></package>')
        z.writestr("chapter.xhtml",f"<html><body><p>{chapter}</p></body></html>")
        if duplicate:
            z.writestr("chapter.xhtml","duplicate")
    result.seek(0)
    return result

class IdentityTest(unittest.TestCase):
    def test_metadata_only(self):
        self.assertEqual(epub_parts(epub()),epub_parts(epub(title="Nova tag",compression=zipfile.ZIP_DEFLATED)))
    def test_chapter_changed(self):
        self.assertNotEqual(epub_parts(epub()),epub_parts(epub(chapter="Texto modificado")))
    def test_spine_changed(self):
        self.assertNotEqual(epub_parts(epub()),epub_parts(epub(spine="changed")))
    def test_manifest_properties_reorder(self):
        self.assertEqual(epub_parts(epub()), epub_parts(epub(properties="svg calibre:title-page")))
    def test_manifest_properties_added(self):
        self.assertNotEqual(epub_parts(epub()), epub_parts(epub(properties="svg calibre:title-page scripted")))
    def test_manifest_properties_removed(self):
        self.assertNotEqual(epub_parts(epub()), epub_parts(epub(properties="svg")))
    def test_manifest_href_changed(self):
        self.assertNotEqual(epub_parts(epub()), epub_parts(epub(href="other.xhtml")))
    def test_invalid_zip(self):
        with self.assertRaises(SyncError):
            epub_parts(io.BytesIO(b"invalid"))

class StorageKeysTest(unittest.TestCase):
    def setUp(self):
        self.h = "a"*32
        self.canonical = {"file_key":f"user/Readest/Books/{self.h}/{self.h}.epub","book_hash":self.h}
        self.alt = {"file_key":f"user/Readest/Books/{self.h}/original-name.epub","book_hash":self.h}
    def test_canonical(self):
        from epub_identity import cloud_epub_candidates
        self.assertEqual(cloud_epub_candidates(self.h,[self.canonical,self.alt]),[self.canonical])
    def test_alternative(self):
        from epub_identity import cloud_epub_candidates
        self.assertEqual(cloud_epub_candidates(self.h,[self.alt]),[self.alt])
    def test_wrong_hash_and_cover_and_replica(self):
        from epub_identity import cloud_epub_candidates
        self.assertEqual(cloud_epub_candidates(self.h,[
            dict(self.alt,book_hash="b"*32),
            dict(self.alt,replica_kind="dictionary"),
            dict(self.alt,file_key="user/cover.png"),
            dict(self.alt,book_hash=None)
        ]),[])
    def test_ambiguous(self):
        from epub_identity import cloud_epub_candidates
        self.assertEqual(len(cloud_epub_candidates(self.h,[self.alt,dict(self.alt,file_key="user/other.epub")])),2)
    def test_download_alternative_verifies_checksum(self):
        import api
        from unittest.mock import Mock, patch
        from epub_identity import fetch_cloud_epub
        content = epub().getvalue()
        h=api.partial_md5_bytes(content)
        row={"book_hash":h}
        entry={"file_key":"user/other-name.epub","book_hash":h,"file_size":len(content)}
        cli=Mock()
        cli._api.return_value={"downloadUrls":{entry["file_key"]:"https://example.invalid/download"}}
        opener=Mock()
        opener.open.side_effect=lambda *a, **kw: io.BytesIO(content)
        with patch("epub_identity.urllib.request.build_opener",return_value=opener):
            with fetch_cloud_epub(cli,row,[entry]) as f:
                self.assertEqual(f.read(),content)
            cli._api.assert_called_with("POST","/storage/download",body={"fileKeys":[entry["file_key"]]})
            with self.assertRaises(SyncError):
                fetch_cloud_epub(cli,{"book_hash":"b"*32},[dict(entry,book_hash="b"*32)])

# Synthetic Calibre cover; no personal book, text, metadata or hashes.
def cover_book(rewritten=False, *, chapter="Text", image=b"image", css="body {margin:0}",
               cover_extra="", cover_attrs="", cover_href="image/cover.jpg",
               marked=True, first=True, duplicate_id=False, manifest_reorder=None,
               second_chapter="Second", omit_chapter=False, linear=True):
    order = rewritten if manifest_reorder is None else manifest_reorder
    marker = 'calibre:title-page svg' if marked else 'svg'
    items = [
        f'<item id="coverpage" href="titlepage.xhtml" media-type="application/xhtml+xml" properties="{marker}"/>',
        '<item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>',
        '<item id="second" href="second.xhtml" media-type="application/xhtml+xml"/>',
        '<item id="coverimg" href="image/cover.jpg" media-type="image/jpeg" properties="cover-image"/>',
    ]
    if duplicate_id:
        items.append('<item id="chapter" href="other.xhtml" media-type="application/xhtml+xml"/>')
    if order:
        items.reverse()
    chapter_ref = '<itemref idref="chapter"/>' if linear else '<itemref idref="chapter" linear="no"/>'
    refs = ['<itemref idref="coverpage"/>', chapter_ref, '<itemref idref="second"/>']
    if not first:
        refs[:2] = refs[1::-1]
    title = "A synthetic book" if rewritten else "Cover"
    lang = 'xml:lang="pt-BR" lang="pt-BR"' if rewritten else 'xml:lang="en"'
    charset = '<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>'
    head = ['<meta name="calibre:cover" content="true"/>', f'<title>{title}</title>',
            f'<style type="text/css" title="override_css">{css}</style>']
    head.insert(3 if rewritten else 0, charset)
    svg_title = '<title>A synthetic book</title>' if rewritten else ''
    cover = (f'<html xmlns="http://www.w3.org/1999/xhtml" {lang} {cover_attrs}>'
             '<head>'+''.join(head)+'</head><body><div>'
             '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
             'version="1.1" width="100%" height="100%" viewBox="0 0 100 200" preserveAspectRatio="none">'
             f'{svg_title}<image width="100" height="200" xlink:href="{cover_href}"/>'
             f'{cover_extra}</svg></div></body></html>')
    bio=io.BytesIO()
    with zipfile.ZipFile(bio, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>')
        z.writestr("book.opf", '<package xmlns="http://www.idpf.org/2007/opf"><metadata>'
                   f'<title>{title}</title></metadata><manifest>'+''.join(items)+
                   '</manifest><spine>'+''.join(refs)+'</spine></package>')
        z.writestr("titlepage.xhtml", cover)
        if not omit_chapter:
            z.writestr("chapter.xhtml", f'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>{chapter}</p></body></html>')
        z.writestr("second.xhtml", f'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>{second_chapter}</p></body></html>')
        z.writestr("image/cover.jpg", image)
    bio.seek(0)
    return bio

class CoverRewriteTest(unittest.TestCase):
    def compare(self, original=None, modified=None, allow=True):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from epub_identity import CoverGuard, equivalent_epub
        original = original or cover_book()
        modified = modified or cover_book(True)
        with TemporaryDirectory() as t:
            path=Path(t)/"test.epub"
            path.write_bytes(modified.getvalue())
            guard=CoverGuard() if allow else None
            with patch("epub_identity.fetch_cloud_epub", return_value=original):
                result=equivalent_epub(None, {}, path, [], guard)
        return result, guard

    def test_metadata_cover_and_manifest_rewrite(self):
        result, guard=self.compare()
        self.assertTrue(result)
        self.assertEqual(guard.spine_count, 3)
        self.assertTrue(guard.permits("/body/DocFragment[2]/body/p[1]/text().2"))
        self.assertTrue(guard.permits("/body/DocFragment[3]/body[1]/p[1]/text()[1].2"))
        for anchor in (None, "/body/DocFragment[1]/body/div/svg/image.0",
                       "/body/DocFragment/body/p/text().1",
                       "/body/DocFragment[4]/body/p/text().1",
                       "/body/DocFragment[2]/body/../text().1",
                       "/body/DocFragment[2]/body/p", "/body/DocFragment[0]/body/p/text().1"):
            self.assertFalse(guard.permits(anchor), anchor)

    def test_manifest_order_only_no_cover_guard(self):
        result, guard=self.compare(modified=cover_book(False, manifest_reorder=True))
        self.assertTrue(result)
        self.assertEqual(guard.spine_count, 0)

    def test_strict_removal_unchanged(self):
        self.assertFalse(self.compare(allow=False)[0])
        self.assertFalse(self.compare(modified=cover_book(False, manifest_reorder=True), allow=False)[0])

    def test_chapter_changed_blocks(self):
        self.assertFalse(self.compare(modified=cover_book(True, chapter="Changed text"))[0])

    def test_image_css_or_href_changes_block(self):
        for kwargs in (dict(image=b"new"), dict(css="body {margin:2px}"),
                       dict(cover_href="elsewhere.jpg")):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.compare(modified=cover_book(True, **kwargs))[0])

    def test_unknown_cover_geometry_or_extra_elements_block(self):
        for kwargs in (dict(cover_extra="<text>New text</text>"),
                       dict(cover_extra="<script/>"),
                       dict(cover_extra="<!-- unexpected -->"),
                       dict(cover_attrs='onclick="x()"')):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.compare(modified=cover_book(True, **kwargs))[0])

    def test_spine_order_change_blocks(self):
        self.assertFalse(self.compare(modified=cover_book(True, first=False))[0])

    def test_nonfirst_cover_not_relaxed(self):
        self.assertFalse(self.compare(cover_book(first=False), cover_book(True, first=False))[0])

    def test_unmarked_cover_not_relaxed(self):
        self.assertFalse(self.compare(cover_book(marked=False), cover_book(True, marked=False))[0])

    def test_duplicate_ids_and_nonlinear_spine_and_missing_resource_not_relaxed(self):
        for kw in (dict(duplicate_id=True), dict(linear=False), dict(omit_chapter=True)):
            with self.subTest(kw=kw):
                self.assertFalse(self.compare(cover_book(**kw), cover_book(True, **kw))[0])

    def test_local_rewrite_during_comparison_fails_closed(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from epub_identity import CoverGuard, equivalent_epub
        with TemporaryDirectory() as t:
            path=Path(t)/"book.epub"; path.write_bytes(cover_book(True).getvalue())
            guard=CoverGuard()
            def fetch(*args):
                path.write_bytes(cover_book(True, image=b"changed").getvalue())
                return cover_book()
            with patch("epub_identity.fetch_cloud_epub", side_effect=fetch):
                with self.assertRaises(SyncError): equivalent_epub(None, {}, path, [], guard)
            self.assertEqual(guard.spine_count, 0)
