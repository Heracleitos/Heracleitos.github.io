"""Check the published site's internal destinations and report where each link occurs."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from html import escape
from http.client import HTTPException
from io import BytesIO
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import Request, build_opener

from document_links import document_links
from verify_public_files import NoRedirect, ORIGIN, Target, compare_body, targets
from web_links import parse_web


SITE_HOSTS = {"www.hcsl.com", "hcsl.com", "heracleitos.github.io"}
DOWNLOAD_TYPES = {".pdf", ".nb", ".zip"}
REDIRECTS = {301, 302, 303, 307, 308}
IMAGE_EXTENSIONS = {".svg", ".png", ".ico", ".jpg", ".jpeg", ".gif", ".webp", ".avif"}
MAX_EXTRA_BYTES = 100 * 1024 * 1024
MARGIN = 4 * 1024 * 1024


@dataclass(frozen=True)
class Link:
    source: str
    where: str
    url: str
    fragment: str


@dataclass
class Response:
    url: str
    status: int = 0
    mime: str = ""
    location: str = ""
    anchors: set[str] = field(default_factory=set)
    image: bool = False
    embedded_images: int = 0
    links: list[Link] = field(default_factory=list)
    problem: str = ""


def internal_url(base, raw):
    """Resolve as a web link, preserving path case, query and fragment."""
    value = raw.strip().replace("\r", "").replace("\n", "").replace("\t", "")
    value = urlsplit(urljoin(base, value.replace("\\", "/")))
    if value.scheme not in ("http", "https") or value.hostname not in SITE_HOSTS:
        return None
    if value.username is not None or value.password is not None or value.port not in (None, 80, 443):
        raise ValueError("unexpected credentials or port in an internal URL")
    host = value.hostname
    if value.port is not None and value.port != (443 if value.scheme == "https" else 80):
        host = f"{host}:{value.port}"
    path = quote(value.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(value.query, safe="/%?:@!$&'()*+,;=-._~[]")
    return urlunsplit((value.scheme, host, path, query, "")), unquote(value.fragment)


def read_response(url, accept, limit):
    request = Request(url, headers={
        "User-Agent": "HCSL-Deployment-Verification",
        "Accept-Encoding": "identity",
        "Accept": accept,
    })
    for attempt in range(3):
        try:
            try:
                response = build_opener(NoRedirect).open(request, timeout=30)
            except HTTPError as exc:
                response = exc
            with response:
                status, headers = response.status, response.headers
                if (status < 500 and status not in (408, 429)) or attempt == 2:
                    body = response.read(limit + 1) if status == 200 else b""
                    if len(body) > limit:
                        raise ValueError(f"response exceeds {limit:,} bytes")
                    return status, headers, body
        except (URLError, OSError, HTTPException):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)


def inspect(request, extract=True):
    url, accept, expected = request
    result = Response(url)
    try:
        # A Git blob gives a tighter bound than the general download limit.
        limit = expected.blob.size + MARGIN if expected else MAX_EXTRA_BYTES
        result.status, headers, body = read_response(url, accept, limit)
        result.location = headers.get("Location", "")
        result.mime = headers.get_content_type()
        if result.status != 200:
            return result
        if expected:
            if accept in ("text/html", "text/markdown") and result.mime != accept:
                raise ValueError(f"expected {accept}, received {result.mime}")
            stream = BytesIO(body)
            stream.headers = headers
            difference = compare_body(stream, expected)
            if difference:
                raise ValueError(difference)

        path = unquote(urlsplit(url).path)
        if path.endswith("/"):
            path += "index.html"
        if accept == "text/markdown" and url in (ORIGIN + "/", ORIGIN + "/index.html"):
            path = "/index.md"
        suffix = Path(path).suffix.lower()
        base = url
        if suffix in DOWNLOAD_TYPES:
            if result.mime == "text/html":
                raise ValueError(f"{suffix} download returned an HTML page")
            refs = document_links(path.lstrip("/"), body) if extract else []
        else:
            page = parse_web(path.lstrip("/"), body, result.mime)
            result.anchors, result.image = page.anchors, page.is_image
            result.embedded_images = page.embedded_images
            if suffix in IMAGE_EXTENSIONS and not result.image:
                raise ValueError(f"invalid image or incorrect media type ({result.mime})")
            if extract:
                base = urljoin(url, page.base)
            refs = page.links if extract else []
            if not expected and path != "/404.html" and re.search(r"\b404\b|page not found", page.title, re.I):
                raise ValueError("HTTP 200 with a not-found page")
        if extract:
            for target, where in refs:
                dest = internal_url(base, target)
                if dest:
                    result.links.append(Link(url, where, *dest))
            for header in headers.get_all("Link", []):
                for raw in re.findall(r"<([^>]*)>", header):
                    dest = internal_url(url, raw)
                    if dest:
                        result.links.append(Link(url, "HTTP Link header", *dest))
    except Exception as exc:
        # Preserve the source when a network response or downloadable document fails.
        result.problem = f"{type(exc).__name__}: {exc}"
    return result


def redirect_destination(response):
    if not response.location:
        raise ValueError("redirect without a Location header")
    return internal_url(response.url, response.location)


def fetch_destinations(pool, states, urls):
    pending = set(urls)
    visited = set()
    for _ in range(11):
        current = pending - visited
        if not current:
            return
        visited.update(current)
        requests = [(url, "text/html" if urlsplit(url).path.endswith(("/", ".html", ".htm")) else "*/*", None)
                    for url in sorted(current - states.keys())]
        for response in pool.map(partial(inspect, extract=False), requests):
            states[response.url] = response
        # Resolve redirects explicitly to keep network requests on the public site.
        pending = set()
        for url in current:
            response = states[url]
            if response.status in REDIRECTS and not response.problem:
                try:
                    dest = redirect_destination(response)
                    if dest:
                        pending.add(dest[0])
                except ValueError as exc:
                    response.problem = str(exc)


def check(link, states):
    url, fragment = link.url, link.fragment
    visited = set()
    image_link = link.where.startswith("image:") or Path(urlsplit(url).path).suffix.lower() in IMAGE_EXTENSIONS
    while True:
        response = states.get(url)
        if not response:
            return "redirect limit exceeded"
        if response.problem:
            return response.problem
        if response.status not in REDIRECTS:
            break
        if url in visited:
            return "redirect loop"
        visited.add(url)
        dest = redirect_destination(response)
        if not dest:
            return "image redirects outside the site" if image_link else None
        url, new_fragment = dest
        if "#" in response.location:
            fragment = new_fragment

    if response.status != 200:
        return f"HTTP {response.status}"
    if image_link and not response.image:
        return f"expected an image, received {response.mime}"
    # Browser text directives may accompany a conventional HTML anchor.
    if response.mime == "text/html":
        fragment = fragment.partition(":~:")[0]
        if fragment.lower() == "top":
            return None
    if response.mime == "image/svg+xml" and fragment.startswith("svgView("):
        return None
    if fragment and (response.mime in {"text/html", "image/svg+xml", "application/xhtml+xml", "text/markdown"}
                     or urlsplit(url).path.lower().endswith(".md")) and fragment not in response.anchors:
        return f"missing anchor #{fragment}"
    return None


def audit():
    sources = targets(None)
    by_url = {t.url: t for t in sources}
    requests = [(t.url, "text/html" if t.html else "*/*", t) for t in sources]
    # The Worker can also serve the homepage as Markdown at both ordinary URLs.
    markdown = by_url.get(ORIGIN + "/index.md")
    if markdown:
        for home in (ORIGIN + "/", ORIGIN + "/index.html"):
            if home in by_url:
                requests.append((home, "text/markdown", Target(home, markdown.blob, False)))

    failures = set()
    links = set()
    states = {}
    downloads = Counter()
    embedded_images = 0
    print(f"Reading {len(sources)} public URLs and {len(requests) - len(sources)} alternate representations.",
          flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for request, response in zip(requests, pool.map(inspect, requests)):
            if request[1] != "text/markdown":
                states[response.url] = response
            if response.problem or response.status != 200:
                reason = response.problem or f"HTTP {response.status}"
                failures.add((response.url, request[1], response.url, reason))
            else:
                downloads[Path(urlsplit(response.url).path).suffix.lower()] += 1
                embedded_images += response.embedded_images
            links.update(response.links)
        # Work with unique destinations, keeping all referrers for error reporting.
        urls = {link.url for link in links}
        print(f"Checking {len(urls)} distinct internal destination URLs.", flush=True)
        fetch_destinations(pool, states, urls)
    for link in links:
        error = check(link, states)
        if error:
            destination = link.url + ("#" + link.fragment if link.fragment else "")
            failures.add((link.source, link.where, destination, error))

    distinct = len({(link.url, link.fragment) for link in links})
    counts = (f"{len(sources)} public URLs; {len(urls)} distinct linked URLs "
              f"({distinct} destinations including fragments); {len(failures)} problems.")
    coverage = (f"Scanned {downloads['.pdf']} PDFs, {downloads['.nb']} notebooks, and {downloads['.zip']} "
                f"ZIP files, including their contents. Validated {sum(r.image for r in states.values())} "
                f"image files and {embedded_images} embedded images.")
    print(counts, coverage, sep="\n")
    for source, where, destination, error in sorted(failures):
        print(f"  {source} ({where}) -> {destination}: {error}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as out:
            print("\n### Internal link check\n\n" + counts + "\n\n" + coverage, file=out)
            for source, where, destination, error in sorted(failures)[:50]:
                print(f"\n- <code>{escape(source)}</code> ({escape(where)}) → "
                      f"<code>{escape(destination)}</code> — {escape(error)}", file=out)
            if len(failures) > 50:
                print("\nSee the job log for all affected sources.", file=out)
    return bool(failures)


if __name__ == "__main__":
    sys.exit(audit())
