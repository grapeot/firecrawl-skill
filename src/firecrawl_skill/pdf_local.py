"""Local PDF download and text extraction (standard library + the `pdftotext` binary).

Firecrawl bills 1 credit per parsed PDF page. This module lets the CLI pay for one page,
then fetch the original file and extract the full text on this machine. See docs/rfc.md
(D10). URLs come from search results, so the downloader treats them as untrusted: http(s)
only, public addresses only (checked at connect time, so redirects are covered too),
bounded size, bounded time.
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

MAX_PDF_BYTES = 80 * 1024 * 1024
SOCKET_TIMEOUT = 10.0
MIN_CHARS_PER_PAGE = 25
MAX_UNREADABLE_RATIO = 0.1
_CHUNK = 64 * 1024
_READABILITY_SAMPLE = 200_000
_USER_AGENT = "Mozilla/5.0 (compatible; pdf-fetch/1.0)"
# cron and launchd often run with a PATH that misses Homebrew.
_PDFTOTEXT_FALLBACKS = ("/opt/homebrew/bin/pdftotext", "/usr/local/bin/pdftotext", "/usr/bin/pdftotext")


class PdfError(Exception):
    """The PDF could not be fetched or read locally; the message is user-facing.

    `size` is the file size when it is known, so callers can avoid paid fallbacks
    that bill by size.
    """

    def __init__(self, message: str, size: int | None = None) -> None:
        super().__init__(message)
        self.size = size


def find_pdftotext() -> str | None:
    found = shutil.which("pdftotext")
    if found:
        return found
    for candidate in _PDFTOTEXT_FALLBACKS:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


def _is_public_address(raw: str) -> bool:
    try:
        address = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_global


def _connect_public(address, timeout=SOCKET_TIMEOUT, source_address=None):
    """`socket.create_connection` that refuses non-public targets.

    Resolution and connection use the same address list, so a hostname cannot pass the
    check and then resolve to something else.
    """
    host, port = address
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos or not all(_is_public_address(info[4][0]) for info in infos):
        raise PdfError("refused a non-public address")
    last_error: OSError | None = None
    for family, kind, proto, _, sockaddr in infos:
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last_error = exc
    raise last_error or OSError("connection failed")


class _PublicHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect_public


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req)


def _build_opener() -> urllib.request.OpenerDirector:
    """An opener with http(s) only: no file/ftp/data handlers, no environment proxies."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        _PublicHTTPHandler(),
        _PublicHTTPSHandler(),
        urllib.request.HTTPRedirectHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
    ):
        opener.add_handler(handler)
    return opener


def _ascii_url(url: str) -> str:
    """Percent-encode non-ASCII path/query and IDNA-encode the host."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise PdfError("not an http(s) URL")
    netloc = parts.netloc
    if not netloc.isascii():
        netloc = netloc.encode("idna").decode("ascii")
    safe = "%/:=&?~+!$,;'@()*[]"
    return urllib.parse.urlunsplit(
        (parts.scheme, netloc, urllib.parse.quote(parts.path, safe=safe), urllib.parse.quote(parts.query, safe=safe), "")
    )


def fetch_pdf(url: str, deadline: float) -> bytes:
    """Download `url` and return its bytes. `deadline` is a `time.monotonic()` value."""
    size: int | None = None
    try:
        request = urllib.request.Request(
            _ascii_url(url), headers={"User-Agent": _USER_AGENT, "Accept": "application/pdf,*/*;q=0.8"}
        )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PdfError("time budget exhausted")
        with _build_opener().open(request, timeout=min(SOCKET_TIMEOUT, remaining)) as response:
            declared = response.headers.get("Content-Length") or ""
            size = int(declared) if declared.isdigit() else None
            if size is not None and size > MAX_PDF_BYTES:
                raise PdfError("file is too large to download", size)
            body = bytearray()
            checked = False
            while True:
                if time.monotonic() > deadline:
                    raise PdfError("download exceeded the time budget", size)
                chunk = response.read1(_CHUNK)
                if not chunk:
                    break
                body += chunk
                if not checked and len(body) >= 1024:
                    if b"%PDF" not in body[:1024]:
                        raise PdfError("the site did not return a PDF")
                    checked = True
                if len(body) > MAX_PDF_BYTES:
                    raise PdfError("file is too large to download", len(body))
    except PdfError:
        raise
    except urllib.error.HTTPError as exc:
        raise PdfError(f"download failed with HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, PdfError):
            raise exc.reason from None
        raise PdfError("download failed", size) from None
    except (OSError, ValueError, http.client.HTTPException):
        raise PdfError("download failed", size) from None
    if b"%PDF" not in body[:1024]:
        raise PdfError("the site did not return a PDF")
    if size is not None and len(body) < size:
        raise PdfError("download was cut short", size)
    return bytes(body)


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------


def _unreadable_ratio(text: str) -> float:
    """Share of characters that signal a broken font map (replacement, private use, control)."""
    visible = [ch for ch in text[:_READABILITY_SAMPLE] if not ch.isspace()]
    if not visible:
        return 1.0
    bad = sum(1 for ch in visible if ch == "\ufffd" or unicodedata.category(ch) in ("Co", "Cc", "Cn"))
    return bad / len(visible)


def pdf_to_text(data: bytes, pdftotext: str, timeout: float) -> tuple[str, int]:
    """Return (text, page_count). Raises PdfError when there is no usable text layer."""
    if timeout <= 0:
        raise PdfError("time budget exhausted", len(data))
    try:
        result = subprocess.run(
            [pdftotext, "-q", "-enc", "UTF-8", "-", "-"], input=data, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise PdfError("local parsing timed out", len(data)) from None
    except OSError:
        raise PdfError("pdftotext could not run", len(data)) from None
    if result.returncode != 0:
        raise PdfError("pdftotext could not read the file", len(data))
    raw = result.stdout.decode("utf-8", errors="replace")
    pages = raw.count("\f")
    if pages < 1:
        raise PdfError("pdftotext found no pages", len(data))
    if len(re.sub(r"\s", "", raw)) < MIN_CHARS_PER_PAGE * pages:
        raise PdfError("no text layer (probably a scan)", len(data))
    if _unreadable_ratio(raw) > MAX_UNREADABLE_RATIO:
        raise PdfError("the text layer is unreadable", len(data))
    return raw.replace("\f", "\n\n").strip(), pages
