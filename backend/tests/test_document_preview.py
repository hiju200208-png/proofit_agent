import base64
from io import BytesIO
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from backend.app.api import documents as docs


def attachment(name, data):
    return docs.Source(name=name, data=base64.b64encode(data).decode())


class DocumentsTest(unittest.TestCase):
    def test_text_and_docx(self):
        self.assertEqual(docs.extract(attachment("intro.md", "경험".encode())), {"text": "경험"})
        file = BytesIO()
        with ZipFile(file, "w") as z:
            z.writestr("word/document.xml", '<w:document xmlns:w="word"><w:p><w:r><w:t>직무</w:t></w:r></w:p></w:document>')
        self.assertEqual(docs.extract(attachment("cv.docx", file.getvalue())), {"text": "직무"})

    def test_pdf_body_and_empty_pages(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, NameObject, DictionaryObject
        writer = PdfWriter()
        page = writer.add_blank_page(width=300, height=300)
        file = BytesIO()
        writer.write(file)
        with self.assertRaises(docs.UnreadablePDF):
            docs.extract(attachment("scan.pdf", file.getvalue()))
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica")})})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 10 200 Td (Backend API) Tj ET")
        page[NameObject("/Contents")] = stream
        writer.add_blank_page(width=300, height=300)
        file = BytesIO()
        writer.write(file)
        result = docs.extract(attachment("resume.pdf", file.getvalue()))
        self.assertEqual(result["text"], "Backend API")
        self.assertIn("2쪽", result["warning"])

    def test_private_and_redirect(self):
        for url in ("http://example.org", "https://127.0.0.1", "https://user:pass@example.org", "https://169.254.169.254"):
            with self.assertRaises(ValueError):
                docs.download(url)
        with patch.object(docs, "PublicConnection") as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = "http://localhost"
            with self.assertRaises(ValueError):
                docs.download("https://example.org")

    def test_preview_skips_script(self):
        html = "<head><title>skip</title></head><script>bad</script><p>" + "본문 " * 30 + "</p>"
        with patch.object(docs, "download", return_value=("/", html.encode(), "text/html", None)):
            self.assertEqual(docs.extract(docs.Source(url="https://example.org"))["text"], ("본문 " * 30).strip())

    @patch.object(docs, "PublicConnection")
    def test_link_charset_and_deadline(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.headers.get_content_type.return_value = "text/html"
        response.headers.get_content_charset.return_value = "EUC-KR"
        body = "한글 자료" * 12
        response.read.return_value = body.encode("euc-kr")
        source = docs.Source(url="https://example.org")
        self.assertEqual(docs.extract(source)["text"], body)
        self.assertEqual(conn.request.call_args.kwargs["headers"]["User-Agent"], "Proofit")
        with patch.object(docs, "monotonic", side_effect=[0, 1, 2, 16]):
            with self.assertRaises(TimeoutError):
                docs.download(source.url)

    @patch.object(docs, "PublicConnection")
    def test_notion_is_never_fetched(self, connection):
        with self.assertRaises(ValueError):
            docs.download("https://example.notion.site/page")
        connection.assert_not_called()

    def test_api_no_echo(self):
        app = FastAPI()
        app.state.current_session = lambda: "session"
        docs.install(app)
        with TestClient(app) as client:
            url = "/api/tools/document-preview"
            good = client.post(url, json=attachment("cv.txt", b"hello").model_dump())
            self.assertEqual(good.json(), {"text": "hello"})
            self.assertEqual(good.headers["cache-control"], "no-store")
            bad = client.post(url, json={"data": "private-text"})
            self.assertEqual(bad.status_code, 422)
            self.assertNotIn("private-text", bad.text)

    def test_api_one_read_per_session(self):
        app = FastAPI()
        app.state.current_session = lambda: "session"
        docs.install(app)
        url = "/api/tools/document-preview"
        body = attachment("cv.txt", b"hello").model_dump()
        with TestClient(app) as client:
            def busy(source):
                # 첫 요청을 읽는 동안 같은 세션의 두 번째 요청은 바로 거절된다.
                second = client.post(url, json=body)
                self.assertEqual(second.status_code, 429)
                self.assertEqual(second.headers["cache-control"], "no-store")
                return {"text": "hello"}
            with patch.object(docs, "extract", side_effect=busy):
                self.assertEqual(client.post(url, json=body).json(), {"text": "hello"})
            self.assertEqual(client.post(url, json=body).status_code, 200)
