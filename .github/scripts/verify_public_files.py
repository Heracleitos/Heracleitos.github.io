"""Verify the ordinary public URLs for the checked-out Git revision."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote_from_bytes
from urllib.request import HTTPRedirectHandler, Request, build_opener


ORIGIN = "https://www.hcsl.com"
CHUNK_SIZE = 128 * 1024
HTML_LIMIT = 4 * 1024 * 1024


def git(*args):
    return subprocess.check_output(["git", *args])


@dataclass(frozen=True)
class Blob:
    oid: str
    size: int
    mode: str


@dataclass(frozen=True)
class Target:
    url: str
    blob: Blob | None
    html: bool


def public(path):
    return all(part not in (b".git", b".github") for part in path.split(b"/"))


def targets(base, full=False):
    entries = {}
    for record in git("ls-tree", "-r", "-l", "-z", "--full-tree", "HEAD").split(b"\0"):
        if not record:
            continue
        metadata, path = record.split(b"\t", 1)
        mode, kind, oid, size = metadata.split()
        if kind == b"blob" and public(path):
            entries[path] = Blob(oid.decode(), int(size), mode.decode())

    if base:
        # Accept a commit ID, never a user-supplied git option or revision expression.
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
            raise ValueError("BASE_SHA must be a full Git commit ID")
        git("cat-file", "-e", base + "^{commit}")
        diff_args = ["--diff-filter=D"] if full else []
        changed = git("diff", "--name-only", "--no-renames", "-z", *diff_args, base, "HEAD", "--")
        paths = {path for path in changed.split(b"\0") if path and public(path)}
        if full:
            paths.update(entries)
    else:
        paths = entries

    result = []
    for path in sorted(paths):
        blob = entries.get(path)
        urls = [b"/" + path]
        if path.split(b"/")[-1] == b"index.html":
            urls.append(urls[0][:-len(b"index.html")])
        for url in urls:
            result.append(Target(ORIGIN + quote_from_bytes(url, safe="/"), blob,
                                 path.lower().endswith((b".html", b".htm"))))
    return result


# Cloudflare replaces exactly this Google Fonts request with inline Source Sans Pro
# font faces. Preserve the whitespace where its preconnect tag used to be.
GOOGLE_FONT = re.compile(
    r'<link rel="preconnect" href="https://fonts\.gstatic\.com">(\s*)'
    r'<link href="https://fonts\.googleapis\.com/css2\?family=Source\+Sans\+Pro&display=swap" rel="stylesheet">'
)
EDGE_FONT = re.compile(
    r'''<style type="text/css">(?:\s*@font-face\s*\{\s*font-family:'Source Sans Pro';'''
    r'font-style:normal;font-weight:400;src:url\(/cf-fonts/s/source-sans-pro/[\d.]+/'
    r'[\w-]+/400/normal\.woff2?\);unicode-range:[\da-fA-FU+?,\s-]+;font-display:swap;\s*\}\s*)+</style>'
)
EDGE_SCRIPT = re.compile(
    r'<script src="/cdn-cgi/scripts/[\da-f]+/cloudflare-static/rocket-loader\.min\.js" '
    r'data-cf-settings="[\da-f]{24}-\|[0-9]+" defer></script>'
    r'|<script data-cfasync="false" src="/cdn-cgi/scripts/[\da-f]+/'
    r'cloudflare-static/email-decode\.min\.js"></script>'
)
CHALLENGE_SCRIPT = (
    r"<script>\(function\(\)\{function c\(\)\{var b=a\.contentDocument\|\|"
    r"\(a\.contentWindow&&a\.contentWindow\.document\);[^<]*?window\.__CF\$cv\$params="
    r"[^<]*?/cdn-cgi/challenge-platform/scripts/jsd/main\.js[^<]*?\}\)\(\);</script>"
)
BEACON_SCRIPT = (
    r'''<script type="module" src="https://static\.cloudflareinsights\.com/beacon\.min\.js/v[0-9a-f]+" '''
    r'''integrity="sha512-[A-Za-z0-9+/]{86}==" data-cf-beacon='\{[^'<>\n]*\}' '''
    r'''crossorigin="anonymous"></script>\n'''
)
# Different edges append these scripts in either order. Match at most one of
# each, together with the beacon's added newline, immediately before </body>.
EDGE_TRAILER = re.compile(
    rf"(?:{CHALLENGE_SCRIPT}(?:{BEACON_SCRIPT})?|{BEACON_SCRIPT}(?:{CHALLENGE_SCRIPT})?)(?=</body>)"
)
EDGE_EMAIL_LINK = re.compile(r'href="/cdn-cgi/l/email-protection#([0-9a-f]+)"')
EDGE_EMAIL_TEXT = re.compile(
    r'<span class="__cf_email__" data-cfemail="([0-9a-f]+)">\[email(?:&#160;|&nbsp;|\xa0)protected\]</span>'
)


def equivalent_html(source, served):
    """Undo known delivery transformations; preserve page text, markup and application scripts."""
    expected = source.decode("utf-8-sig").replace("\r\n", "\n")
    actual = served.decode("utf-8-sig").replace("\r\n", "\n")
    expected = GOOGLE_FONT.sub(r"\1<HCSL-GOOGLE-FONT>", expected)
    actual = GOOGLE_FONT.sub(r"\1<HCSL-GOOGLE-FONT>", actual)
    actual = EDGE_FONT.sub("<HCSL-GOOGLE-FONT>", actual)
    actual = EDGE_SCRIPT.sub("", actual)
    if not EDGE_TRAILER.search(expected):
        actual = EDGE_TRAILER.sub("", actual, count=1)
    actual = re.sub(r'(<script\b[^>]*?) type="[0-9a-f]{24}-text/javascript"', r"\1", actual)

    # Match each obfuscated value against a known address in this source page.
    # A stale address must still fail comparison.
    addresses = set(re.findall(r'href="mailto:([^"]+)"', expected))

    def restore_email(match, link):
        try:
            token = bytes.fromhex(match[1])
        except ValueError:
            return match[0]
        if token:
            for address in addresses:
                if bytes(ch ^ token[0] for ch in address.encode()) == token[1:]:
                    return f'href="mailto:{address}"' if link else address
        return match[0]

    actual = EDGE_EMAIL_LINK.sub(lambda m: restore_email(m, True), actual)
    actual = EDGE_EMAIL_TEXT.sub(lambda m: restore_email(m, False), actual)
    return expected == actual


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def compare_body(response, target):
    blob = target.blob
    media = response.headers.get_content_type()
    if target.html and media != "text/html":
        return f"expected text/html, received {media}"
    keep_html = target.html and blob.size <= HTML_LIMIT
    limit = HTML_LIMIT if keep_html else blob.size
    body = bytearray() if keep_html else None
    digest = hashlib.new("sha1" if len(blob.oid) == 40 else "sha256")
    digest.update(f"blob {blob.size}\0".encode())
    received = 0
    while chunk := response.read(CHUNK_SIZE):
        received += len(chunk)
        if received > limit:
            return f"response exceeds comparison limit ({limit:,} bytes)"
        digest.update(chunk)
        if body is not None:
            body.extend(chunk)
    if received == blob.size and digest.hexdigest() == blob.oid:
        return None
    if body is not None and equivalent_html(git("cat-file", "blob", blob.oid), body):
        return None
    return f"content differs from Git blob {blob.oid[:12]} (Git {blob.size:,}, live {received:,} bytes; {media})"


def verify(target):
    if target.blob and target.blob.mode == "120000":
        return "tracked symlink requires a comparison with its published target"
    request = Request(target.url, headers={
        "User-Agent": "HCSL-Deployment-Verification",
        "Accept-Encoding": "identity",
        "Accept": "text/html" if target.html else "*/*",
    })
    try:
        try:
            response = build_opener(NoRedirect).open(request, timeout=30)
        except HTTPError as exc:
            response = exc
        with response:
            expected = 200 if target.blob else 404
            if response.status != expected:
                return f"expected HTTP {expected}, received HTTP {response.status}"
            if target.blob:
                return compare_body(response, target)
    except (OSError, URLError, HTTPException, UnicodeError) as exc:
        return f"request or decoding error: {exc}"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", metavar="BASE_SHA", nargs="?")
    parser.add_argument("--full", action="store_true",
                        help="check all current files plus URLs removed since BASE_SHA")
    args = parser.parse_args()
    checks = targets(args.base, args.full)
    failures = {}
    pending = checks
    with ThreadPoolExecutor(max_workers=4) as pool:
        for pause in (0, 5, 15, 30):
            if not pending:
                break
            if pause:
                print(f"Retrying {len(pending)} ordinary URL(s) in {pause}s", flush=True)
                time.sleep(pause)
            failures = {item: error for item, error in zip(pending, pool.map(verify, pending)) if error}
            pending = list(failures)
    counts = f"{len(checks) - len(failures)} of {len(checks)} public URL checks passed."
    print(counts)
    for target, reason in failures.items():
        print(f"{target.url} — {reason}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as out:
            print("\n### Live file verification\n\n" + counts, file=out)
            for target, reason in list(failures.items())[:20]:
                print(f"\n- {target.url} — {reason}", file=out)
            if len(failures) > 20:
                print("\nSee the job log for the remaining URLs.", file=out)
    return bool(failures)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (subprocess.CalledProcessError, ValueError) as exc:
        sys.exit(str(exc))
