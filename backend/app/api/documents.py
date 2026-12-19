"""Read public HTTPS documents or a single attachment for preview. Never store originals."""
import base64
import ipaddress
import re
import socket
import ssl
from contextlib import suppress
from threading import Timer
from time import monotonic
from html.parser import HTMLParser
from http.client import HTTPSConnection
from io import BytesIO
from urllib.parse import urljoin, urlsplit, quote
from xml.etree import ElementTree
from zipfile import ZipFile

from fastapi import Depends, HTTPException, Request, Response
from pypdf import PdfReader
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

MAX = 3 * 1024 * 1024


class UnreadablePDF(ValueError):
    pass


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = ""
    name: str = ""
    data: str = ""


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "svg", "noscript", "head"}:
            self.hidden += 1
        elif tag in {"p", "br", "li", "div", "h1", "h2", "h3", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "svg", "noscript", "head"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def public_address(host):
    ips = [ipaddress.ip_address(row[4][0]) for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved or
                      (ip.version == 6 and (ip.sixtofour or ip.teredo or ip.ipv4_mapped))
                      for ip in ips):
        raise ValueError
    return str(ips[0])


class PublicConnection(HTTPSConnection):
    def connect(self):
        # Connect to the checked address, retaining the original host for TLS and Host.
        address = public_address(self.host)
        with socket.create_connection((address, 443), timeout=5) as raw:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)


def stop_read(sock):
    # HTTPResponse can retain the socket after Connection: close.
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def download(url):
    deadline = monotonic() + 15
    for _ in range(4):
        p = urlsplit(url)
        if p.scheme != "https" or not p.hostname or p.port not in (None, 443) or p.username is not None:
            raise ValueError
        host = p.hostname.encode("idna").decode()
        if re.search(r"(^|\.)notion\.(so|site|com)$", host.lower().rstrip(".")):
            raise ValueError("Notion link only")
        if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
            raise ValueError
        if monotonic() >= deadline:
            raise TimeoutError
        conn = PublicConnection(host, timeout=5)
        timer = None
        try:
            path = quote(p.path or "/", safe="/%:@-._~")
            conn.request("GET", path + ("?" + quote(p.query, safe="=&%+/:?") if p.query else ""),
                         headers={"User-Agent": "Proofit"})
            timer = Timer(max(0, deadline - monotonic()), stop_read, args=(conn.sock,))
            timer.start()
            with conn.getresponse() as res:
                if res.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, res.getheader("Location"))
                    continue
                if res.status != 200:
                    raise ValueError
                data = res.read(MAX + 1)
                if monotonic() >= deadline:
                    raise TimeoutError
                return p.path, data, res.headers.get_content_type(), res.headers.get_content_charset()
        finally:
            if timer:
                timer.cancel()
            conn.close()
    raise ValueError


def extract(source):
    if source.url and not source.data:
        name, data, mime, charset = download(source.url.strip())
    elif source.data and not source.url:
        charset = None
        name, data, mime = source.name, base64.b64decode(source.data, validate=True), ""
    else:
        raise ValueError
    if not 0 < len(data) <= MAX:
        raise ValueError
    warning = ""
    korean = {"euc-kr", "ks-c-5601-1987", "cp949", "windows-949"}
    encoding = "cp949" if (charset or "").lower().replace("_", "-") in korean else "utf-8-sig"
    ext = name.lower().split(".")[-1]
    if data.startswith(b"%PDF-"):
        pdf = PdfReader(BytesIO(data))
        if pdf.is_encrypted or len(pdf.pages) > 60:
            raise ValueError
        pages = [page.extract_text().strip() for page in pdf.pages]
        missing = [str(i) for i, page in enumerate(pages, 1) if not page]
        if not any(pages):
            raise UnreadablePDF
        if missing:
            warning = "글자가 추출되지 않은 페이지가 있어요 (" + ", ".join(missing) + "쪽). 이미지와 도표는 분석에서 빠질 수 있어요."
        text = "\n".join(pages)
    elif ext == "docx" or mime.endswith("wordprocessingml.document"):
        with ZipFile(BytesIO(data)) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > 8 * MAX:
                raise ValueError
            xml = z.read(info)
            if b"<!DOCTYPE" in xml.upper():
                raise ValueError
            root = ElementTree.fromstring(xml)
            text = "\n".join("".join(t.text or "" for t in p.iterfind(".//{*}t"))
                             for p in root.iterfind(".//{*}p"))
    elif mime == "text/html":
        page = Page()
        page.feed(data.decode(encoding))
        text = "\n".join(s.strip() for s in "".join(page.parts).splitlines() if s.strip())
        if len(text) < 40:
            raise ValueError
    elif ext in {"txt", "md"} or mime in {"text/plain", "text/markdown"}:
        text = data.decode(encoding)
    else:
        raise ValueError
    if not text.strip() or "\0" in text or len(text) > 30000:
        raise ValueError
    return {"text": text.strip(), **({"warning": warning} if warning else {})}


def install(app):
    # 외부 링크를 최대 15초 받고 PDF를 파싱하므로 세션마다 한 번에 하나만 읽는다(이 서버 인스턴스 기준).
    running: set[str] = set()

    @app.post("/api/tools/document-preview")
    async def preview(request: Request, response: Response, session=Depends(app.state.current_session)):
        response.headers["Cache-Control"] = "no-store"
        if session in running:
            raise HTTPException(429, "이미 자료를 읽고 있어요. 끝난 뒤 다시 시도해 주세요.", headers={"Cache-Control": "no-store"})
        running.add(session)
        try:
            return await read(request)
        finally:
            running.discard(session)

    async def read(request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4 * MAX // 3 + 8192:
                raise HTTPException(413, "3MB 이하의 파일을 선택해 주세요.")
            body.extend(chunk)
        try:
            source = Source.model_validate_json(body)
            return await run_in_threadpool(extract, source)
        except UnreadablePDF:
            raise HTTPException(422, "PDF에 읽을 수 있는 글자가 없어요. 스캔본은 문자 인식(OCR) 후 다시 첨부해 주세요.") from None
        except Exception:
            raise HTTPException(422, "본문을 읽지 못했어요. 공개 여부를 확인하거나 텍스트가 있는 PDF·DOCX·TXT·MD 파일(3MB, 3만 자 이하)을 첨부해 주세요.") from None
