"""Corrupt offsets, legacy output encodings, snippets and local server startup."""

import io
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from xray_docx import __version__, server
from xray_docx.models import DocxError
from xray_docx.service import inspect_docx

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = (ROOT / "public/sample.docx").read_bytes()
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def with_document(xml):
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(SAMPLE)) as source, zipfile.ZipFile(output, "w") as target:
        for entry in source.infolist():
            target.writestr(entry.filename, xml if entry.filename == "word/document.xml" else source.read(entry))
    return output.getvalue()


class RobustnessTests(unittest.TestCase):
    def cli(self, *args, encoding="cp1252"):
        env = {**os.environ, "PYTHONIOENCODING": encoding}
        return subprocess.run([sys.executable, "-m", "xray_docx", *args], cwd=ROOT, env=env, capture_output=True)

    def test_corrupt_central_directory_offset_is_a_document_error(self):
        data = bytearray(SAMPLE)
        end = data.rfind(b"PK\x05\x06")
        # An inflated directory offset makes zipfile compute negative entry offsets.
        offset = struct.unpack_from("<I", data, end + 16)[0]
        struct.pack_into("<I", data, end + 16, offset + 0x1000000)
        with self.assertRaises(DocxError):
            inspect_docx(bytes(data))

    def test_redirected_part_output_is_utf8_on_legacy_code_pages(self):
        run = self.cli("public/sample.docx", "--part", "word/document.xml")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("ಕನ್ನಡ", run.stdout.decode("utf-8"))

    @unittest.skipIf(sys.getfilesystemencoding() == "ascii", "The file system encoding cannot name the fixture.")
    def test_unicode_filename_does_not_crash_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ಕನ್ನಡ.docx"
            path.write_bytes(SAMPLE)
            run = self.cli(str(path))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(b"paragraphs:", run.stdout)

    def test_undecodable_filename_is_not_reported_as_a_corrupt_archive(self):
        # Python represents such bytes as lone surrogates.
        result = inspect_docx(SAMPLE, "report-\udce0.docx")
        self.assertEqual(result["filename"], "report-\udce0.docx")

    def test_view_options_conflict_and_version(self):
        self.assertEqual(self.cli("public/sample.docx", "--json", "--part", "word/document.xml").returncode, 2)
        self.assertIn(__version__, self.cli("--version").stdout.decode())

    def test_snippets_keep_word_prefix_and_exclude_following_text(self):
        xml = f'<w:document xmlns:w="{W}"><w:body><w:p><w:ins w:id="1"/>\n  </w:p>\n  <w:p/></w:body></w:document>'
        result = inspect_docx(with_document(xml))
        self.assertTrue(result["paragraphs"][0]["xml"].startswith("<w:p "))
        self.assertTrue(result["paragraphs"][0]["xml"].endswith("</w:p>"))
        self.assertTrue(result["revisions"][0]["xml"].endswith("/>"))

    def test_server_serves_javascript_type_and_reports_missing_build(self):
        self.assertEqual(server.LocalHandler.extensions_map[".js"], "text/javascript")
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(server, "PUBLIC", Path(directory)),
            mock.patch.object(sys, "argv", ["server"]),
            mock.patch("sys.stderr", io.StringIO()) as stderr,
            self.assertRaises(SystemExit),
        ):
            server.main()
        self.assertIn("npm run build", stderr.getvalue())
