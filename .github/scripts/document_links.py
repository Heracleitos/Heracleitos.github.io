"""Find website destinations in public downloads without executing their contents."""

import base64
import html
import io
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from pypdf import PdfReader
from pypdf.generic import IndirectObject, StreamObject


HOSTS = {"hcsl.com", "www.hcsl.com", "heracleitos.github.io"}
DOMAIN = r"(?:www\.hcsl\.com|hcsl\.com|heracleitos\.github\.io)"
HOST = re.compile(r"(?<![\w.@/%-])(?:(?:https?:)?//)?" + DOMAIN + r"(?![\w-]|\.\w)", re.I)
URI_CHARS = r"[A-Za-z0-9/!$%&'*+,:;=@_~.?#()-]"
URL_TAIL = re.compile(r"(?:[/?#]" + URI_CHARS + r"*)?")
CONTINUATION = re.compile(r"([ \t\r\n]+)(" + URI_CHARS + r"+)")
FILE_END = re.compile(r"\.[a-z][a-z0-9]{0,7}(?:[?#].*)?$", re.I)
WL_STRING = r'"((?:\\.|[^"\\])*)"'
WL_ACTION = re.compile(
    r"\b(?:URL|URLRead|URLExecute|URLDownload|SystemOpen)\s*\[\s*" + WL_STRING
    + r"|\bHyperlink\s*\[\s*" + WL_STRING + r"\s*,\s*" + WL_STRING
    + r"|\bButtonData\s*(?:->|:>)\s*" + WL_STRING
)
WL_WEB_LITERAL = re.compile(r'"((?:(?:https?:)?//)?' + DOMAIN + r'(?:\\.|[^"\\])*)"', re.I)
WL_BLOCK = re.compile(rb'\bCompressedData\s*\[\s*"([^"]+)"\s*\]')
TEXT_FILES = {".css", ".csv", ".htm", ".html", ".js", ".json", ".m", ".md", ".rels", ".svg", ".txt", ".xml"}
ARCHIVES = {".zip", ".docx", ".pptx", ".xlsx"}
MAX_MEMBER = 64 * 1024 * 1024


@dataclass
class _Budget:
    remaining: int = 256 * 1024 * 1024
    members: int = 10000

    def consume(self, size):
        if size > min(self.remaining, MAX_MEMBER):
            raise ValueError("expanded document exceeds its scanning limit")
        self.remaining -= size

    def inflate(self, block):
        decoder = zlib.decompressobj()
        data = decoder.decompress(block, min(self.remaining, MAX_MEMBER) + 1)
        self.consume(len(data))
        if not decoder.eof:
            raise ValueError("incomplete or oversized compressed document data")
        return data


def _target(value, *, relative=False, base=""):
    value = html.unescape(value).strip().replace("\r", "").replace("\n", "").replace("\t", "")
    if not value or value.startswith("#"):
        return None
    if re.match(DOMAIN + r"(?:[/#?]|$)", value, re.I):
        value = "https://" + value
    elif value.startswith("//"):
        value = "https:" + value
    elif base:
        value = urljoin(base, value)
    parsed = urlsplit(value)
    if parsed.scheme.lower() in {"http", "https"} and parsed.hostname in HOSTS:
        return value
    if relative and not parsed.scheme and not parsed.netloc:
        return value
    return None


def _trim_prose(value):
    value = value.rstrip(".,;:!'")
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1]
    return value


def _printed(text, known=(), *, pdf=False):
    """Keep printed typos, even when the underlying clickable annotation is correct."""
    for host in HOST.finditer(text):
        tail = text[host.end():host.end() + 4096]
        path = URL_TAIL.match(tail).group()
        if pdf and path:
            # A printed URL may break in a filename, or after a slash followed
            # by a path on the next line. Do not join the following prose.
            following = CONTINUATION.match(tail, len(path))
            if following:
                token = _trim_prose(following[2])
                is_path = "/" in token or FILE_END.search(token)
                if is_path and (path.endswith("/") or ("\n" in following[1] and not FILE_END.search(path))):
                    path += token
        url = _target(_trim_prose(host.group() + path))
        if not url:
            continue
        if pdf:
            # Text extraction can also insert spaces in the middle of glyph
            # runs. Corroborate every character with a real annotation.
            folded = re.sub(r"\s+", "", tail)
            for candidate in known:
                end = HOST.match(candidate)
                if candidate.startswith(url) and end and folded.startswith(candidate[end.end():]):
                    url = candidate
                    break
        yield url


def _pdf_actions(reader, *, standalone):
    base = reader.root_object.get("/URI", {})
    base = base.get_object().get("/Base", "") if base else ""
    seen = set()

    def walk(obj, detail, annotation):
        # /P and /Parent point back into the tree; following them from an
        # annotation would attribute actions from unrelated pages to this one.
        pending = [obj]
        while pending:
            obj = pending.pop()
            if isinstance(obj, IndirectObject):
                key = (obj.idnum, obj.generation)
                if key in seen:
                    continue
                seen.add(key)
                obj = obj.get_object()
            if isinstance(obj, list):
                pending.extend(obj)
            elif isinstance(obj, dict):
                action = obj.get("/S")
                if action in ("/URI", "/GoToR", "/Launch"):
                    value = obj.get("/URI" if action == "/URI" else "/F", "")
                    if isinstance(value, IndirectObject):
                        value = value.get_object()
                    if isinstance(value, dict):
                        value = value.get("/UF") or value.get("/F")
                    if isinstance(value, str):
                        url = _target(value, relative=standalone, base=base)
                        if url:
                            yield url, detail + " " + action[1:] + " action"
                elif action == "/JavaScript":
                    script = obj.get("/JS", "")
                    if isinstance(script, IndirectObject):
                        script = script.get_object()
                    if isinstance(script, StreamObject):
                        script = script.get_data().decode("utf-8", "replace")
                    for url in _printed(str(script)):
                        yield url, detail + " JavaScript URL"
                for key, child in obj.items():
                    if not annotation or key not in ("/P", "/Parent", "/Dest", "/AP"):
                        pending.append(child)

    for n, page in enumerate(reader.pages, 1):
        for item in page.get("/Annots", []):
            yield from walk(item, f"PDF page {n}", True)
        if "/AA" in page:
            yield from walk(page["/AA"], f"PDF page {n}", True)
    yield from walk(reader.root_object, "PDF document", False)


def _pdf(data, standalone):
    reader = PdfReader(io.BytesIO(data))
    actions = set(_pdf_actions(reader, standalone=standalone))
    yield from actions
    known = sorted({url for url, _ in actions}, key=len, reverse=True)
    for n, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or "").replace("\u00ad", "").replace("ﬁ", "fi").replace("ﬂ", "fl")
        for url in _printed(text, known, pdf=True):
            yield url, f"PDF page {n} (printed URL)"


def _wl_string(value):
    simple = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
    return re.sub(r'\\([nrt"\\]|:[\da-fA-F]{4})',
                  lambda m: chr(int(m[1][1:], 16)) if m[1].startswith(":") else simple[m[1]], value)


def _notebook(data, standalone, budget):
    text = re.sub(r"\\\r?\n[ \t]*", "", data.decode("utf-8"))
    explicit = set()
    for match in WL_ACTION.finditer(text):
        function, _, hyperlink, button = match.groups()
        value = _wl_string(function or hyperlink or button or "")
        # Plain ButtonData strings also identify notebook cell tags.
        pathlike = not button or value.startswith(("./", "../", "/")) or FILE_END.search(value)
        url = _target(value, relative=standalone and pathlike)
        if url:
            explicit.add(url)
    for url in explicit:
        yield url, "notebook hyperlink"
    # Remove the exact quoted literals already handled as actions, including
    # copies in ButtonNote. A different, shorter URL in prose is still a link.
    def remove_action(match):
        return "" if _target(_wl_string(match[1])) in explicit else match[0]

    for url in _printed(WL_WEB_LITERAL.sub(remove_action, text)):
        yield url, "notebook text URL"
    for block in WL_BLOCK.finditer(data):
        payload = re.sub(rb"\s+", b"", block[1])
        if not payload.startswith(b"1:"):
            raise ValueError("unrecognized Wolfram CompressedData version")
        expanded = budget.inflate(base64.b64decode(payload[2:], validate=True))
        yield from _binary_text(expanded, "compressed notebook URL")


def _binary_text(data, detail):
    if re.search(rb"hcsl\.com|heracleitos\.github\.io", data, re.I):
        for url in _printed(data.decode("latin-1")):
            yield url, detail


class _HtmlLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.base = ""
        self.links = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "base" and not self.base:
            self.base = values.get("href") or ""
        elif tag != "base":
            self.links.extend(value for key, value in attrs if key in {"href", "src", "action"} and value)


def _xml(data):
    root = ElementTree.fromstring(data)
    pending = [(root, "")]
    while pending:
        element, parent_base = pending.pop()
        base = urljoin(parent_base, element.get("{http://www.w3.org/XML/1998/namespace}base", ""))
        for key, value in element.attrib.items():
            if key.rsplit("}", 1)[-1].lower() in {"href", "src", "target"}:
                if url := _target(value, base=base):
                    yield url, "XML link"
        pending.extend((child, base) for child in element)


def _scan(path, data, budget, depth):
    ext = PurePosixPath(path).suffix.lower()
    if ext in ARCHIVES or data.startswith(b"PK\x03\x04"):
        if depth >= 6:
            raise ValueError("nested archive exceeds maximum depth")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            budget.members -= len(members)
            if budget.members < 0:
                raise ValueError("archive exceeds maximum member count")
            for item in members:
                if item.is_dir():
                    continue
                budget.consume(item.file_size)
                try:
                    for url, detail in _scan(item.filename, archive.read(item), budget, depth + 1):
                        yield url, f"{detail} in archive member {item.filename}"
                except Exception as exc:
                    raise ValueError(f"{item.filename}: {exc}") from exc
    elif ext == ".pdf" or data.startswith(b"%PDF-"):
        yield from _pdf(data, standalone=depth == 0)
    elif ext in {".nb", ".wl"}:
        yield from _notebook(data, depth == 0, budget)
    elif ext in TEXT_FILES:
        text = html.unescape(data.decode("utf-8-sig", "replace"))
        if ext in {".html", ".htm"}:
            doc = _HtmlLinks()
            doc.feed(text)
            doc.close()
            for value in doc.links:
                if url := _target(value, base=doc.base):
                    yield url, "HTML link"
        elif ext in {".xml", ".rels", ".svg"}:
            yield from _xml(data)
        for url in _printed(text):
            yield url, "text URL"
    elif ext == ".fig" and data.startswith(b"MATLAB 5.0"):
        order = "<" if data[126:128] == b"IM" else ">"
        offset = 128
        while offset + 8 <= len(data):
            kind, size = struct.unpack_from(order + "II", data, offset)
            if offset + 8 + size > len(data):
                raise ValueError("truncated MATLAB figure data")
            if kind == 15:
                yield from _binary_text(budget.inflate(data[offset + 8:offset + 8 + size]), "figure URL")
            offset += 8 + size
        yield from _binary_text(data, "figure URL")
    else:
        yield from _binary_text(data, "binary document URL")


def document_links(path: str, data: bytes) -> list[tuple[str, str]]:
    """Return unique (target, location) pairs for a live PDF, notebook, or archive."""
    if len(data) > MAX_MEMBER:
        raise ValueError(f"{path}: document exceeds its scanning limit")
    try:
        return sorted(set(_scan(path, data, _Budget(), 0)))
    except Exception as exc:
        raise ValueError(f"incomplete link scan for {path}: {exc}") from exc
