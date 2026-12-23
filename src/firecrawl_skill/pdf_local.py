"""Local PDF download and text extraction (standard library + the `pdftotext` binary).

Firecrawl bills 1 credit per parsed PDF page. This module lets the CLI pay for one page,
then fetch the original file and extract the full text on this machine. See docs/rfc.md
(D10). URLs come from search results, so the downloader treats them as untrusted: http(s)
only, public addresses only (checked at connect time, so redirects are covered too),
bounded size. Downloads and `pdftotext` both run in child processes that are killed at the
deadline, because DNS lookups and slow headers cannot be interrupted in-process.

Run as a script, this file is the download child: `pdf_local.py URL DEST SECONDS`. It must
therefore not import anything else from the package.
"""
from __future__ import annotations

import http.client
import io
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NamedTuple

MAX_PDF_BYTES = 80 * 1024 * 1024
MAX_TEXT_BYTES = 20 * 1024 * 1024
SOCKET_TIMEOUT = 10.0
MIN_CHARS_PER_PAGE = 25
MAX_UNREADABLE_RATIO = 0.1
# A few blank or picture-only pages are normal; more than this suggests scanned sections.
MAX_SPARSE_PAGES = 2
MAX_SPARSE_RATIO = 0.2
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


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NON_PUBLIC_V6 = tuple(ipaddress.ip_network(net) for net in ("::/96", "64:ff9b:1::/48", "fec0::/10"))


def _is_public_address(raw: str) -> bool:
    try:
        address = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    if address.version == 6:
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address in _NAT64:
            address = ipaddress.ip_address(int(address) & 0xFFFFFFFF)
        elif any(address in net for net in _NON_PUBLIC_V6):
            return False
    return address.is_global and not address.is_multicast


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
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            if sock is not None:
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


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    """The stock handler reads the whole redirect body into memory; drop it instead."""

    def http_error_302(self, req, fp, code, msg, headers):
        fp.close()
        return super().http_error_302(req, io.BytesIO(), code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_302
    if hasattr(urllib.request.HTTPRedirectHandler, "http_error_308"):
        http_error_308 = http_error_302


def _build_opener() -> urllib.request.OpenerDirector:
    """An opener with http(s) only: no file/ftp/data handlers, no environment proxies."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        _PublicHTTPHandler(),
        _PublicHTTPSHandler(),
        _RedirectHandler(),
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


def _download(url: str, dest: Path) -> int:
    """Stream `url` into `dest` and return the size. Runs in the child process."""
    size: int | None = None
    written = 0
    try:
        request = urllib.request.Request(
            _ascii_url(url), headers={"User-Agent": _USER_AGENT, "Accept": "application/pdf,*/*;q=0.8"}
        )
        with _build_opener().open(request, timeout=SOCKET_TIMEOUT) as response, open(dest, "wb") as out:
            declared = response.headers.get("Content-Length") or ""
            size = int(declared) if declared.isdigit() else None
            if size is not None and size > MAX_PDF_BYTES:
                raise PdfError("file is too large to download", size)
            head = b""
            while True:
                chunk = response.read1(_CHUNK)
                if not chunk:
                    break
                if len(head) < 1024:
                    head += chunk[: 1024 - len(head)]
                    if len(head) == 1024 and b"%PDF" not in head:
                        raise PdfError("the site did not return a PDF")
                out.write(chunk)
                written += len(chunk)
                if written > MAX_PDF_BYTES:
                    raise PdfError("file is too large to download", written)
    except PdfError:
        raise
    except urllib.error.HTTPError as exc:
        raise PdfError(f"download failed with HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, PdfError):
            raise exc.reason from None
        raise PdfError("download failed", size) from None
    except (OSError, ValueError, http.client.HTTPException):
        raise PdfError("download failed", size or written or None) from None
    if b"%PDF" not in head:
        raise PdfError("the site did not return a PDF")
    if size is not None and written < size:
        raise PdfError("download was cut short", size)
    return written


def _download_child(argv: list[str]) -> int:
    """Entry point of the child: report the outcome as one JSON object on stdout."""
    url, dest, seconds = argv
    if hasattr(signal, "setitimer"):
        # The parent normally kills us first. This covers a parent that was itself killed.
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL, float(seconds) + 1)
    try:
        report = {"size": _download(url, Path(dest)), "error": None}
    except PdfError as exc:
        report = {"size": exc.size, "error": str(exc)}
    print(json.dumps(report))
    return 0


def fetch_pdf(url: str, dest: Path, timeout: float) -> int:
    """Download `url` to `dest` within `timeout` seconds of wall-clock time; return the size."""
    if timeout <= 0:
        raise PdfError("time budget exhausted")
    command = [sys.executable, "-I", str(Path(__file__).resolve()), url, str(dest), str(timeout)]
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        written = dest.stat().st_size if dest.exists() else 0
        raise PdfError("download exceeded the time budget", written or None) from None
    except (OSError, ValueError):
        raise PdfError("download could not start") from None
    try:
        report = json.loads(result.stdout)
        size, error = report["size"], report["error"]
    except (ValueError, KeyError, TypeError):
        raise PdfError("download failed") from None
    if error:
        raise PdfError(error, size)
    return size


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


class PdfText(NamedTuple):
    text: str
    pages: int
    sparse_pages: int  # pages with almost no text, so blank, picture-only, or scanned

    @property
    def has_scanned_sections(self) -> bool:
        return self.sparse_pages > max(MAX_SPARSE_PAGES, MAX_SPARSE_RATIO * self.pages)


def _run_pdftotext(pdf: Path, pdftotext: str, timeout: float) -> bytes:
    """Run pdftotext with a wall-clock limit and an output limit. A tiny file can expand to
    gigabytes of text by reusing one page, so the output is never read without a cap."""
    try:
        process = subprocess.Popen(
            [pdftotext, "-q", "-enc", "UTF-8", str(pdf), "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise PdfError("pdftotext could not run") from None
    timed_out = threading.Event()

    def stop() -> None:
        timed_out.set()
        process.kill()

    timer = threading.Timer(timeout, stop)
    timer.start()
    try:
        output = bytearray()
        with process.stdout as stream:
            while True:
                chunk = stream.read1(_CHUNK)
                if not chunk:
                    break
                output += chunk
                if len(output) > MAX_TEXT_BYTES:
                    raise PdfError("the extracted text is too large")
        code = process.wait()
    finally:
        timer.cancel()
        if process.poll() is None:
            process.kill()
            process.wait()
    if timed_out.is_set():
        raise PdfError("local parsing timed out")
    if code != 0:
        raise PdfError("pdftotext could not read the file")
    return bytes(output)


def pdf_to_text(pdf: Path, pdftotext: str, timeout: float) -> PdfText:
    """Extract the text layer. Raises PdfError when there is no usable one."""
    if timeout <= 0:
        raise PdfError("time budget exhausted")
    raw = _run_pdftotext(pdf, pdftotext, timeout).decode("utf-8", errors="replace")
    pages = raw.split("\f")[:-1]  # pdftotext ends every page with a form feed
    if not pages:
        raise PdfError("pdftotext found no pages")
    sizes = [len(re.sub(r"\s", "", page)) for page in pages]
    if sum(sizes) < MIN_CHARS_PER_PAGE * len(pages):
        raise PdfError("no text layer (probably a scan)")
    if _unreadable_ratio(raw) > MAX_UNREADABLE_RATIO:
        raise PdfError("the text layer is unreadable")
    sparse = sum(1 for size in sizes if size < MIN_CHARS_PER_PAGE)
    return PdfText(raw.replace("\f", "\n\n").strip(), len(pages), sparse)


if __name__ == "__main__":
    raise SystemExit(_download_child(sys.argv[1:]))
