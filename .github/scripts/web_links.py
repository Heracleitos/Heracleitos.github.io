"""Extract web links and fragment destinations without making network requests."""

from dataclasses import dataclass, field
import base64
import binascii
import hashlib
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
from urllib.parse import unquote_to_bytes, urljoin
from xml.etree import ElementTree as ET


@dataclass
class WebPage:
    links: list[tuple[str, str]] = field(default_factory=list)
    anchors: set[str] = field(default_factory=set)
    base: str = ""
    is_image: bool = False
    title: str = ""
    embedded_images: int = 0
    _source: str = field(default="", repr=False)

    def link(self, target, detail, image=False):
        target = target.strip()
        if target[:5].lower() == "data:":
            if image:
                try:
                    check_embedded_image(target)
                except (ValueError, ET.ParseError) as exc:
                    raise ValueError(f"{self._source}: {detail}: invalid embedded image ({exc})") from exc
                self.embedded_images += 1
            return
        if not target or target.lower().startswith(("mailto:", "tel:", "javascript:", "blob:")):
            return
        if re.fullmatch(r"(?:https?://(?:www\.)?hcsl\.com)?/cdn-cgi/l/email-protection(?:#[0-9a-fA-F]+)?", target):
            return
        self.links.append((target, ("image: " if image else "") + detail))


# Match comments/quoted CSS strings as tokens, so examples inside them are not
# mistaken for resource fetches. @import also accepts a quoted string directly.
CSS_REF = re.compile(r'''/\*.*?\*/|@import\s+(?:"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)')'''
                     r'''|url\(\s*(?:"((?:\\.|[^"\\])*)"|'((?:\\.|[^'\\])*)'|((?:\\.|[^()\\])*?))\s*\)'''
                     r'''|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*' ''', re.I | re.S | re.X)
CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})\s?|(\r\n|[\n\r\f])|(.))", re.S)
PRESENTATION = {"clip-path", "cursor", "fill", "filter", "marker", "marker-end", "marker-mid",
                "marker-start", "mask", "stroke", "color-profile", "shape-inside", "shape-subtract"}


def css_links(page, value, detail, base=""):
    def css_char(match):
        if match[1]:
            code = int(match[1], 16)
            return chr(code) if 0 < code <= 0x10ffff else "\ufffd"
        return match[3] or ""

    for token in CSS_REF.finditer(value):
        target = next((v for v in token.groups() if v is not None), None)
        if target is not None:
            url = CSS_ESCAPE.sub(css_char, target.strip())
            page.link(urljoin(base, url) if base else url, detail, url[:11].lower() == "data:image/")


def srcset_urls(value):
    # Commas are allowed inside a URL (including a data URL). Only trailing
    # commas or commas after descriptors end a candidate.
    tokens = re.compile(r"[\s,]*([^\s]+)(\s*)")
    pos = 0
    while match := tokens.match(value, pos):
        candidate = match[1]
        yield candidate.rstrip(",")
        pos = match.end()
        if not candidate.endswith(","):
            comma = value.find(",", pos)
            if comma < 0:
                return
            pos = comma + 1


JSON_LINKS = {"url", "href", "uri", "endpoint", "websiteUrl", "sameAs", "contentUrl",
              "embedUrl", "downloadUrl", "mainEntityOfPage", "item", "license",
              "resource", "resource_documentation", "authorization_servers", "anchor",
              "homepage", "claim_uri", "revocation_uri", "register_uri", "skill",
              "start_url", "scope", "action", "src", "target", "urlTemplate"}
IMAGE_KEYS = {"image", "logo", "thumbnailUrl", "screenshot"}
HEADER_LINK = re.compile(r"<([^<>\s]+)>\s*;\s*rel\s*=", re.I)
JS_LINK = re.compile(r'''(?:\b(?:fetch|import|new\s+URL)\s*\(\s*|\b(?:src|href|url|endpoint)\s*[:=]\s*|\blocation\s*=\s*'''
                     r'''|\b(?:import|from)\s+)(["'])([^"'\n]+)\1''')
RAW_SITE = re.compile(r'''(?<![\w:])(?:https?:)?//(?:www\.)?hcsl\.com\b(?::\d+)?(?:[/#?][^\s<>"'\x60\]\)]*)?''', re.I)


def json_links(page, data, detail, key="", image=False):
    if isinstance(data, dict):
        for name, val in data.items():
            if name in {"@context", "@id", "$schema", "identifier"}:
                continue
            if key == "paths" and name.startswith("/") and "{" not in name:
                page.link(name, detail + " OpenAPI endpoint")
            image_value = name in IMAGE_KEYS or ((image or key in {"icons", "screenshots"}) and
                                                 name in {"url", "contentUrl", "src"})
            if isinstance(val, str) and key == "endpoints":
                page.link(val, detail)
            else:
                json_links(page, val, detail, name, image_value)
    elif isinstance(data, list):
        for item in data:
            json_links(page, item, detail, key, image)
    elif isinstance(data, str) and (image or key in JSON_LINKS):
        # Exclude machine identifiers, templated search actions and license names.
        if key in {"item", "license", "target", "scope", "action", "skill"}:
            if not re.search(r"[/#.]", data) or any(c.isspace() for c in data):
                return
        if "{" not in data and "}" not in data:
            page.link(data, detail + " " + key, image)


def script_links(page, script, detail):
    for line in script.splitlines():
        # First-party WebMCP navigation is a list of concrete URL properties.
        if line.lstrip().startswith(("//", "/*", "*")):
            continue
        for match in JS_LINK.finditer(line):
            val = match[2].replace(r"\/", "/")
            if not any(c in val for c in ("{", "}", "*")):
                page.link(val, detail)
        for match in HEADER_LINK.finditer(line):
            page.link(match[1], detail + " Link header")
        for match in RAW_SITE.finditer(line):
            target = match[0].rstrip(".,;:")
            if "*" not in target and "{" not in target:
                page.link(target, detail)


META_LINK = {"og:url", "og:image", "og:image:url", "og:image:secure_url", "og:video",
             "og:video:url", "og:audio", "twitter:image", "twitter:image:src", "twitter:player",
             "msapplication-tileimage"}
SRC_TAGS = {"img", "script", "iframe", "frame", "source", "audio", "video", "track", "embed", "input"}
HREF_TAGS = {"a", "area", "link", "use", "image", "pattern", "lineargradient", "radialgradient",
             "textpath", "mpath", "feimage", "filter", "animate", "set"}


class HtmlLinks(HTMLParser):
    def __init__(self, page):
        super().__init__(convert_charrefs=True)
        self.page = page
        self.script = ""
        self.in_style = False
        self.in_title = False
        self.seen_base = False

    def handle_starttag(self, tag, attrs):
        a = dict((k, v or "") for k, v in attrs)
        page = self.page
        detail = f"line {self.getpos()[0]} <{tag}>"
        if a.get("id"):
            page.anchors.add(a["id"])
        if tag in {"a", "map"} and a.get("name"):
            page.anchors.add(a["name"])
        if tag == "base" and "href" in a and not self.seen_base:
            page.base = a["href"]
            self.seen_base = True
        if tag == "style":
            self.in_style = True
        if tag == "title":
            self.in_title = True
        if tag == "script":
            self.script = a.get("type") or "javascript"
        for key, value in a.items():
            if key in {"href", "xlink:href"} and tag in HREF_TAGS:
                roles = a.get("rel", "").lower().split()
                is_image = tag in {"image", "feimage"} or (tag == "link" and
                           (a.get("as") == "image" or any("icon" in role for role in roles)))
                page.link(value, detail + " " + key, is_image)
            elif key == "src" and tag in SRC_TAGS:
                page.link(value, detail + " src", tag == "img" or (tag == "input" and a.get("type") == "image"))
            elif key in {"srcset", "imagesrcset"}:
                for url in srcset_urls(value):
                    page.link(url, detail + " " + key, True)
            elif (key, tag) in {("action", "form"), ("data", "object"), ("poster", "video"),
                                 ("formaction", "button"), ("formaction", "input"),
                                 ("usemap", "img"), ("usemap", "object"), ("longdesc", "img"),
                                 ("cite", "q"), ("cite", "blockquote"), ("cite", "ins"), ("cite", "del")}:
                page.link(value, detail + " " + key, key == "poster")
            elif key == "background" and tag in {"body", "table", "tr", "td", "th"}:
                page.link(value, detail + " background", True)
            elif key == "style" or key in PRESENTATION:
                css_links(page, value, detail + " " + key)
        if tag == "meta" and "content" in a:
            key = (a.get("property") or a.get("name") or "").lower()
            if key in META_LINK:
                page.link(a["content"], detail + " " + key, "image" in key)
            if a.get("http-equiv", "").lower() == "refresh":
                match = re.search(r";\s*(?:url\s*=\s*)?(.+)", a["content"], re.I)
                if match:
                    page.link(match[1].strip(" '\""), detail + " refresh")

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = ""
        elif tag == "style":
            self.in_style = False
        elif tag == "title":
            self.in_title = False

    def handle_data(self, data):
        detail = f"line {self.getpos()[0]}"
        if self.in_title:
            self.page.title += data
        elif self.in_style:
            css_links(self.page, data, detail + " style")
        elif self.script:
            if self.script.lower().split(";")[0] in {"application/ld+json", "application/json"}:
                if data.strip():
                    json_links(self.page, json.loads(data), detail + " JSON")
            else:
                script_links(self.page, data, detail + " script")


SVG_NS = "http://www.w3.org/2000/svg"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
XLINK = "{http://www.w3.org/1999/xlink}href"


def xml_page(page, data, mime):
    root = ET.fromstring(data)
    if root.tag != "{" + SVG_NS + "}svg":
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] == "loc" and element.text:
                page.link(element.text, "sitemap loc")
        return
    page.is_image = mime == "image/svg+xml"
    pending = [(root, "")]
    while pending:
        element, inherited = pending.pop()
        base = urljoin(inherited, element.get(XML_BASE, ""))
        tag = element.tag.rsplit("}", 1)[-1]
        anchor = element.get("id")
        if anchor:
            page.anchors.add(anchor)
        for name, value in element.attrib.items():
            if name in {"href", XLINK}:
                page.link(urljoin(base, value) if base else value, "SVG " + tag + " href", tag in {"image", "feImage"})
            elif name == "style" or name in PRESENTATION:
                css_links(page, value, "SVG " + tag + " " + name, base)
        if tag == "style" and element.text:
            css_links(page, element.text, "SVG style", base)
        pending.extend((child, base) for child in reversed(element))


MD_LINK = re.compile(r'''(!?)\[(?:\\.|[^\]]|\[[^\]]*\])*\]\(\s*(?:<([^>\n]*)>|((?:\\.|[^\s()]|\([^()\n]*\))+))'''
                     r'''(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)''')
MD_DEFINITION = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*(?:<([^>]+)>|(\S+))")
MD_HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)\s*#*\s*$")
FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})\s*([\w+-]*)")
CODE_SPAN = re.compile(r"(\x60+)(?!\x60).*?(?<!\x60)\1(?!\x60)")
MD_ENDPOINT = re.compile(r'''(?:\x60(?:GET |HEAD )?|"endpoint"\s*:\s*"|endpoint="|key65000=")(/[^\s\x60"<>]+)''')


def text_links(page, text, markdown):
    fence = ""
    counts = {}
    for number, line in enumerate(text.splitlines(), 1):
        detail = f"line {number}"
        marker = FENCE.match(line) if markdown else None
        if marker:
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence):
                fence = ""
            continue
        if not fence and markdown:
            prose = CODE_SPAN.sub("", line)
            heading = MD_HEADING.match(line)
            if heading:
                # Heading fragments used by this site's Markdown agents and renderers.
                slug = re.sub(r"[^\w -]", "", heading[1].lower()).replace(" ", "-")
                count = counts.get(slug, 0)
                counts[slug] = count + 1
                page.anchors.add(f"{slug}-{count}" if count else slug)
            for match in MD_LINK.finditer(prose):
                target = match[2] if match[2] is not None else match[3]
                page.link(unescape(target), detail + " Markdown", bool(match[1]))
            definition = MD_DEFINITION.match(prose)
            if definition:
                page.link(definition[2] or definition[3], detail + " Markdown definition")
            if re.search(r"<(?:a|img|source|video|link)\b", prose, re.I):
                HtmlLinks(page).feed(prose)
        # Concrete endpoint addresses also occur in discovery docs and sample
        # HTTP headers. Deployment wildcard patterns are configuration, not URLs.
        for match in HEADER_LINK.finditer(line):
            page.link(match[1], detail + " Link header")
        for match in MD_ENDPOINT.finditer(line):
            if "*" not in match[1] and "{" not in match[1]:
                page.link(match[1], detail + " endpoint")
        for match in RAW_SITE.finditer(line):
            value = match[0].rstrip(".,;:")
            if not any(ch in value for ch in "*{}"):
                page.link(value, detail + " URL")


def raster_image(data, mime):
    from PIL import Image, UnidentifiedImageError

    try:
        # Pillow may treat MIME aliases differently from the web server.
        aliases = {"image/x-icon": "image/vnd.microsoft.icon", "image/jpg": "image/jpeg"}
        with Image.open(BytesIO(data)) as image:
            if aliases.get(image.get_format_mimetype(), image.get_format_mimetype()) != aliases.get(mime, mime):
                return False
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
        return True
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        return False


EMBEDDED_IMAGE_LIMIT = 12 * 1024 * 1024
_checked_images = set()


def check_embedded_image(uri):
    # Bound both the encoded input and decoded bytes. Cache only digests, so
    # repeated SVG glyphs don't force repeated image decodes or retain payloads.
    if len(uri) > 2 * EMBEDDED_IMAGE_LIMIT:
        raise ValueError("encoded image exceeds size limit")
    header, separator, content = uri[5:].partition(",")
    params = header.lower().split(";")
    mime = params[0]
    if not separator or not mime.startswith("image/"):
        raise ValueError("expected an image data URL")
    data = unquote_to_bytes(content)
    if "base64" in params[1:]:
        try:
            data = base64.b64decode(b"".join(data.split()), validate=True)
        except binascii.Error as exc:
            raise ValueError("invalid base64") from exc
    if not data or len(data) > EMBEDDED_IMAGE_LIMIT:
        raise ValueError("empty image or decoded image exceeds size limit")
    key = mime, hashlib.sha256(data).digest()
    if key in _checked_images:
        return
    if mime == "image/svg+xml":
        valid = ET.fromstring(data).tag == f"{{{SVG_NS}}}svg"
    else:
        valid = raster_image(data, mime)
    if not valid:
        raise ValueError(f"unreadable image or data does not match {mime}")
    if len(_checked_images) >= 1024:
        _checked_images.clear()
    _checked_images.add(key)


def parse_web(path: str, data: bytes, mime: str) -> WebPage:
    """Parse one public representation. Network access and same-site policy belong to the caller."""
    page = WebPage(_source=path)
    mime = mime.partition(";")[0].strip().lower()
    suffix = PurePosixPath(path).suffix.lower()
    name = PurePosixPath(path).name
    if suffix in {".woff", ".woff2", ".ttf", ".otf", ".eot"} or mime.startswith("font/"):
        return page
    if mime == "text/html" or suffix in {".html", ".htm"} and mime != "text/markdown":
        parser = HtmlLinks(page)
        parser.feed(data.decode("utf-8-sig"))
        parser.close()
        page.title = " ".join(page.title.split())
    elif mime == "image/svg+xml" or suffix in {".svg", ".xml"} or mime in {"text/xml", "application/xml"}:
        xml_page(page, data, mime)
    elif mime.startswith("image/") or suffix in {".png", ".ico", ".jpg", ".jpeg", ".gif", ".webp", ".avif"}:
        page.is_image = raster_image(data, mime)
    elif suffix == ".json" or mime == "application/json" or mime.endswith("+json") or name in {"api-catalog", "oauth-protected-resource"}:
        json_links(page, json.loads(data.decode("utf-8-sig")), name)
    elif suffix == ".css" or mime == "text/css":
        css_links(page, data.decode("utf-8-sig"), "CSS")
    elif suffix in {".js", ".mjs"} or mime in {"text/javascript", "application/javascript"}:
        script_links(page, data.decode("utf-8-sig"), "JavaScript")
    elif suffix in {".md", ".txt", ".cff"} or name == "_headers" or mime.startswith("text/") and suffix not in {".nb", ".pdf", ".zip"}:
        text_links(page, data.decode("utf-8-sig"), suffix == ".md" or mime == "text/markdown" or name == "llms.txt")
    return page
