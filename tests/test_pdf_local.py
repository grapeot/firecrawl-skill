"""Offline tests for local PDF handling and the usage log (docs/rfc.md D10, D11)."""
import base64
import contextlib
import http.server
import json
import socket
import sys
import threading
import time

import pytest

from firecrawl_skill import cli, pdf_local, usage_log

# Captured before conftest's autouse fixture replaces the lookup.
REAL_PDFTOTEXT = pdf_local.find_pdftotext()
needs_pdftotext = pytest.mark.skipif(REAL_PDFTOTEXT is None, reason="pdftotext is not installed")

PDF_URL = "https://example.com/report.pdf"
LINE = "Quarterly revenue grew in every region we operate in."


def make_pdf(page_texts):
    """A minimal valid PDF with one text line per page."""
    count = len(page_texts)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count %d /Kids [%s] >>"
        % (count, b" ".join(b"%d 0 R" % (4 + 2 * i) for i in range(count))),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(page_texts):
        stream = b"BT /F1 12 Tf 72 720 Td (%s) Tj ET" % text.encode("ascii")
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (5 + 2 * i)
        )
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, xref)
    return bytes(out)


@pytest.fixture
def local_mode(monkeypatch):
    monkeypatch.setattr(pdf_local, "find_pdftotext", lambda: "/fake/pdftotext")


def parse(argv):
    parser = cli.build_parser()
    args = parser.parse_args(argv)
    cli._validate_args(parser, args)
    return args


def pdf_result(url=PDF_URL, included=1, total=40, body="page one", content_key="markdown"):
    metadata = {"contentType": "application/pdf", "numPages": included, "creditsUsed": included}
    if total is not None:
        metadata["totalPages"] = total
    return {"url": url, "title": "Report", content_key: body, "metadata": metadata}


def html_result(url="https://example.com/page"):
    return {"url": url, "title": "Page", "markdown": "hello", "metadata": {"contentType": "text/html", "creditsUsed": 1}}


def search_response(*results, credits=None):
    if credits is None:
        credits = 2 + sum(item["metadata"]["creditsUsed"] for item in results)
    return {"success": True, "creditsUsed": credits, "id": "job", "data": {"web": list(results)}}


def fail_fetch(message="download failed with HTTP 403", size=None):
    def fetch(url, dest, timeout):
        raise pdf_local.PdfError(message, size)

    return fetch


def document(text="full text", pages=40, sparse=0):
    return pdf_local.PdfText(text, pages, sparse)


def stub_local(monkeypatch, result):
    """Downloads succeed; extraction returns `result`, or raises it."""

    def extract(path, tool, timeout):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(pdf_local, "fetch_pdf", lambda url, dest, timeout: 1000)
    monkeypatch.setattr(pdf_local, "pdf_to_text", extract)


def raw_scrape(body=b"%PDF-1.4 body", credits=1):
    encoded = base64.b64encode(body).decode()
    return {"success": True, "data": {"markdown": encoded, "metadata": {"creditsUsed": credits}}}


# ---------------------------------------------------------------------------
# Mode selection and request bodies
# ---------------------------------------------------------------------------


def test_local_mode_asks_firecrawl_for_one_page_and_keeps_image_ocr(local_mode):
    expected = [{"type": "pdf", "maxPages": 1}, "image"]
    assert cli._build_search_request(parse(["search", "q"]))["scrapeOptions"]["parsers"] == expected
    assert cli._build_extract_request(parse(["extract", PDF_URL]), PDF_URL)["parsers"] == expected


@pytest.mark.parametrize("argv", [["search", "q", "--pdf", "firecrawl"], ["search", "q", "--raw-content", "off"]])
def test_no_parsers_sent_when_local_mode_does_not_apply(local_mode, argv):
    assert "parsers" not in cli._build_search_request(parse(argv)).get("scrapeOptions", {})


def test_extract_highlights_keep_full_parsing_unless_local_is_explicit(local_mode):
    assert "parsers" not in cli._build_extract_request(parse(["extract", PDF_URL, "--query", "x"]), PDF_URL)
    explicit = parse(["extract", PDF_URL, "--query", "x", "--pdf", "local"])
    assert "parsers" in cli._build_extract_request(explicit, PDF_URL)


def test_without_pdftotext_default_falls_back_with_a_note(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, search_response(html_result())))
    args = parse(["search", "q"])
    assert "parsers" not in cli._build_search_request(args)["scrapeOptions"]
    cli.run_search(args, "key")
    assert "pdftotext not found" in capsys.readouterr().err


def test_explicit_local_without_pdftotext_is_a_usage_error():
    for argv in (["search", "q", "--pdf", "local"], ["extract", PDF_URL, "--pdf", "local"]):
        with pytest.raises(SystemExit) as excinfo:
            parse(argv)
        assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# Completing previews
# ---------------------------------------------------------------------------


def run_search(monkeypatch, response, argv=("search", "q")):
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, response))
    code, payload, error = cli.run_search(parse(list(argv)), "key")
    assert (code, error) == (0, None)
    return payload["data"]


def test_search_replaces_preview_with_full_local_text(monkeypatch, local_mode):
    stub_local(monkeypatch, document())
    data = run_search(monkeypatch, search_response(html_result(), pdf_result()))
    page, pdf = data["results"]
    assert page["raw_content"] == "hello" and "pdf" not in page
    assert pdf["raw_content"] == "full text"
    assert pdf["pdf"] == {
        "text_source": "local", "included_pages": 40, "total_pages": 40, "complete": True, "reason": None,
    }
    assert data["credits_used"] == 4
    assert data["cost_breakdown"]["reconciles"] is True


def test_single_page_pdf_is_already_complete_and_not_downloaded(monkeypatch, local_mode):
    monkeypatch.setattr(pdf_local, "fetch_pdf", lambda *a: pytest.fail("must not download"))
    item = run_search(monkeypatch, search_response(pdf_result(total=1)))["results"][0]
    assert item["raw_content"] == "page one"
    assert item["pdf"]["text_source"] == "firecrawl" and item["pdf"]["complete"] is True


def test_blocked_download_uses_unparsed_file_and_counts_its_credit(monkeypatch, local_mode):
    calls = []

    def post(path, body, key, timeout):
        calls.append((path, body))
        if path == "/search":
            return 200, search_response(pdf_result())
        return 200, raw_scrape()

    monkeypatch.setattr(cli, "_post_json", post)
    monkeypatch.setattr(pdf_local, "fetch_pdf", fail_fetch())
    monkeypatch.setattr(pdf_local, "pdf_to_text", lambda path, tool, timeout: document())
    _, payload, _ = cli.run_search(parse(["search", "q"]), "key")
    data = payload["data"]
    assert calls[1][0] == "/scrape" and calls[1][1]["parsers"] == []
    assert data["results"][0]["raw_content"] == "full text"
    assert data["results"][0]["pdf"]["text_source"] == "firecrawl_raw"
    assert data["credits_used"] == 4  # 2 base + 1 preview page + 1 fallback
    assert data["cost_breakdown"]["documents"][0]["fallback_credits"] == 1
    assert data["cost_breakdown"]["reconciles"] is True


@pytest.mark.parametrize(
    "total,size",
    [(101, None), (None, None), (40, 11 * 1024 * 1024)],
    ids=["too many pages", "unknown pages", "over the flat-rate size"],
)
def test_no_paid_fallback_when_it_could_bill_per_page(monkeypatch, local_mode, capsys, total, size):
    paths = []

    def post(path, body, key, timeout):
        paths.append(path)
        return 200, search_response(pdf_result(total=total))

    monkeypatch.setattr(cli, "_post_json", post)
    monkeypatch.setattr(pdf_local, "fetch_pdf", fail_fetch(size=size))
    _, payload, _ = cli.run_search(parse(["search", "q"]), "key")
    item = payload["data"]["results"][0]
    assert paths == ["/search"]
    assert item["raw_content"].startswith("[firecrawl-skill: this PDF is incomplete.")
    assert item["raw_content"].endswith("page one")
    assert item["pdf"]["complete"] is False and "403" in item["pdf"]["reason"]
    assert "PDF incomplete" in capsys.readouterr().err


def test_scan_keeps_preview_without_paying_again(monkeypatch, local_mode):
    stub_local(monkeypatch, pdf_local.PdfError("no text layer (probably a scan)"))
    item = run_search(monkeypatch, search_response(pdf_result()))["results"][0]
    assert item["pdf"]["text_source"] == "preview" and "scan" in item["pdf"]["reason"]


def test_unexpected_local_error_never_fails_the_search(monkeypatch, local_mode):
    def explode(url, dest, timeout):
        raise RuntimeError("boom")

    monkeypatch.setattr(pdf_local, "fetch_pdf", explode)
    item = run_search(monkeypatch, search_response(pdf_result()))["results"][0]
    assert item["pdf"]["complete"] is False and "RuntimeError" in item["pdf"]["reason"]


def test_wrong_document_is_never_presented_as_the_full_text(monkeypatch, local_mode):
    """A site may answer with a short PDF, such as a login notice."""
    stub_local(monkeypatch, document("Access denied. Please sign in.", pages=1))
    item = run_search(monkeypatch, search_response(pdf_result(total=400)))["results"][0]
    assert "Access denied" not in item["raw_content"] and item["raw_content"].endswith("page one")
    assert item["pdf"]["complete"] is False and "1 page(s) instead of 400" in item["pdf"]["reason"]


def test_wrong_document_tries_the_fallback(monkeypatch, local_mode):
    texts = [document("Access denied.", pages=1), document("full text", pages=40)]
    monkeypatch.setattr(cli, "_post_json", lambda path, *a: (200, raw_scrape() if path == "/scrape" else search_response(pdf_result())))
    monkeypatch.setattr(pdf_local, "fetch_pdf", lambda url, dest, timeout: 1000)
    monkeypatch.setattr(pdf_local, "pdf_to_text", lambda path, tool, timeout: texts.pop(0))
    _, payload, _ = cli.run_search(parse(["search", "q"]), "key")
    item = payload["data"]["results"][0]
    assert item["raw_content"] == "full text" and item["pdf"]["text_source"] == "firecrawl_raw"


@pytest.mark.parametrize(
    "found,included",
    [(document(pages=39), 39), (document(pages=40, sparse=30), 10)],
    ids=["slightly shorter edition", "mostly scanned"],
)
def test_partial_text_is_kept_but_flagged(monkeypatch, local_mode, capsys, found, included):
    stub_local(monkeypatch, found)
    item = run_search(monkeypatch, search_response(pdf_result()))["results"][0]
    assert item["raw_content"].startswith("[firecrawl-skill: this PDF is incomplete.")
    assert item["raw_content"].endswith("full text")
    assert item["pdf"]["complete"] is False
    assert (item["pdf"]["included_pages"], item["pdf"]["total_pages"]) == (included, 40)
    assert "PDF incomplete" in capsys.readouterr().err


def test_truncated_result_is_completed_whatever_its_content_type(monkeypatch, local_mode):
    stub_local(monkeypatch, document())
    result = pdf_result()
    result["metadata"]["contentType"] = "application/octet-stream"
    assert run_search(monkeypatch, search_response(result))["results"][0]["raw_content"] == "full text"


@pytest.mark.parametrize(
    "reply,credits,reason",
    [
        ((200, raw_scrape(b"<html>")), 1, "did not return a PDF"),
        ((None, None), 0, "may have been billed"),
        ((500, None), 0, "fallback failed"),
    ],
)
def test_failed_fallback_is_explained_and_its_charge_counted(monkeypatch, local_mode, reply, credits, reason):
    scrape = {"success": True, "data": {k: v for k, v in pdf_result().items() if k in ("markdown", "metadata")}}
    replies = [(200, scrape), reply]
    monkeypatch.setattr(cli, "_post_json", lambda *a: replies.pop(0))
    monkeypatch.setattr(pdf_local, "fetch_pdf", fail_fetch())
    _, payload, _ = cli.run_extract(parse(["extract", PDF_URL]), "key")
    item = payload["data"]["results"][0]
    assert payload["data"]["credits_used"] == 1 + credits
    assert payload["data"]["cost_breakdown"]["reconciles"] is True
    assert reason in item["pdf"]["reason"] and "403" in item["pdf"]["reason"]


def test_unknown_upstream_total_stays_unknown(monkeypatch, local_mode):
    response = search_response(pdf_result())
    del response["creditsUsed"]
    monkeypatch.setattr(cli, "_post_json", lambda path, *a: (200, raw_scrape() if path == "/scrape" else response))
    monkeypatch.setattr(pdf_local, "fetch_pdf", fail_fetch())
    monkeypatch.setattr(pdf_local, "pdf_to_text", lambda *a: document())
    _, payload, _ = cli.run_search(parse(["search", "q"]), "key")
    assert payload["data"]["credits_used"] is None


# ---------------------------------------------------------------------------
# Time budget and saving paid results early
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("elapsed,budget", [(0, 25), (35, 15), (49, 8), (500, 8)])
def test_pdf_budget_shrinks_as_the_command_runs(monkeypatch, elapsed, budget):
    monkeypatch.setattr(cli.time, "monotonic", lambda: 1000.0)
    assert cli._pdf_deadline(1000.0 - elapsed) == pytest.approx(1000 + budget)


@pytest.mark.parametrize("command", ["search", "extract"])
def test_paid_response_is_on_disk_before_pdf_work(monkeypatch, local_mode, tmp_path, command):
    output = tmp_path / "out.json"
    seen = []

    def killed(url, dest, timeout):
        seen.append(json.loads(output.read_text(encoding="utf-8"))["data"])
        raise pdf_local.PdfError("stop")

    scrape = {"success": True, "data": {k: v for k, v in pdf_result(total=400).items() if k in ("markdown", "metadata")}}
    reply = search_response(pdf_result(total=400)) if command == "search" else scrape
    monkeypatch.setenv("FIRECRAWL_API_KEY", "key")
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, reply))
    monkeypatch.setattr(pdf_local, "fetch_pdf", killed)
    assert cli.main([command, PDF_URL, "--output", str(output)]) == 0
    early = seen[0]["results"][0]
    assert early["pdf"]["complete"] is False and seen[0]["credits_used"]
    assert early["raw_content" if command == "search" else "markdown"].startswith("[firecrawl-skill: this PDF is incomplete.")
    assert "incomplete" in output.read_text(encoding="utf-8")
    assert [path.name for path in tmp_path.iterdir()] == ["out.json"]


def test_same_second_calls_get_their_own_files(monkeypatch, tmp_path):
    """Queries without ASCII letters share one slug, and agents often start together."""
    monkeypatch.setenv("FIRECRAWL_CLI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("FIRECRAWL_API_KEY", "key")
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, search_response(html_result())))
    queries = [f"查询{character}" for character in "甲乙丙丁戊"]
    for query in queries:
        assert cli.main(["search", query]) == 0
    saved = [json.loads(path.read_text(encoding="utf-8"))["data"]["query"] for path in tmp_path.glob("*.json")]
    assert sorted(saved) == sorted(queries)
    assert not set(cli._batch_output_paths(queries)) & set(cli._batch_output_paths(queries))


def test_gaps_below_the_threshold_stay_visible(monkeypatch, local_mode):
    stub_local(monkeypatch, document(sparse=4))
    item = run_search(monkeypatch, search_response(pdf_result()))["results"][0]
    assert item["pdf"]["complete"] is True and item["pdf"]["pages_without_text"] == 4


def test_batch_writes_each_query_as_it_finishes(monkeypatch, tmp_path):
    monkeypatch.setenv("FIRECRAWL_CLI_OUTPUT_DIR", str(tmp_path))
    files_seen = []

    def post(*args):
        files_seen.append(len(list(tmp_path.glob("*.json"))))
        return 200, search_response(html_result())

    monkeypatch.setattr(cli, "_post_json", post)
    cli.run_search(parse(["search", "--serial", "--query", "a", "--query", "b", "--query", "c"]), "key")
    assert files_seen == [0, 1, 2]


def test_firecrawl_mode_leaves_results_untouched(monkeypatch, local_mode):
    monkeypatch.setattr(pdf_local, "fetch_pdf", lambda *a: pytest.fail("must not download"))
    data = run_search(monkeypatch, search_response(pdf_result(included=40)), ["search", "q", "--pdf", "firecrawl"])
    assert data["results"][0]["raw_content"] == "page one" and "pdf" not in data["results"][0]


def test_extract_completes_pdf(monkeypatch, local_mode):
    scrape = {"success": True, "data": {k: v for k, v in pdf_result().items() if k in ("markdown", "metadata")}}
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, scrape))
    stub_local(monkeypatch, document())
    _, payload, _ = cli.run_extract(parse(["extract", PDF_URL]), "key")
    assert payload["data"]["results"][0]["markdown"] == "full text"
    assert payload["data"]["credits_used"] == 1


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def serve(routes):
    """A loopback server; `routes` maps a path to handler(request_handler)."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                routes[self.path](self)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def reply(body=b"", status=200, headers=None):
    def handler(request):
        request.send_response(status)
        for key, value in (headers or {"Content-Length": str(len(body))}).items():
            request.send_header(key, value)
        request.end_headers()
        request.wfile.write(body)

    return handler


@pytest.fixture
def allow_loopback(monkeypatch):
    monkeypatch.setattr(pdf_local, "_is_public_address", lambda raw: True)


def test_download_follows_redirects_and_encodes_non_ascii_paths(allow_loopback, tmp_path):
    body = make_pdf([LINE])
    routes = {
        "/%E6%8A%A5%E5%91%8A.pdf": reply(status=302, headers={"Location": "/real.pdf", "Content-Length": "0"}),
        "/real.pdf": reply(body),
    }
    with serve(routes) as base:
        assert pdf_local._download(f"{base}/报告.pdf", tmp_path / "f") == len(body)
    assert (tmp_path / "f").read_bytes() == body


@pytest.mark.parametrize(
    "handler,message",
    [
        (reply(b"<html>login</html>"), "did not return a PDF"),
        (reply(b"x" * 5000), "did not return a PDF"),
        (reply(status=403), "HTTP 403"),
        (reply(b"%PDF-1.4", headers={"Content-Length": "9000"}), "cut short|download failed"),
        (reply(headers={"Content-Length": str(pdf_local.MAX_PDF_BYTES + 1)}), "too large"),
        (reply(status=302, headers={"Location": "file:///etc/hosts"}), "HTTP 302|download failed"),
    ],
)
def test_download_failures_are_reported(allow_loopback, tmp_path, handler, message):
    with serve({"/f.pdf": handler}) as base:
        with pytest.raises(pdf_local.PdfError, match=message):
            pdf_local._download(f"{base}/f.pdf", tmp_path / "f")


def test_undeclared_size_is_capped_while_streaming(allow_loopback, tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_local, "MAX_PDF_BYTES", 100_000)
    with serve({"/f.pdf": reply(b"%PDF" + b"x" * 1_000_000, headers={"X-No-Length": "1"})}) as base:
        with pytest.raises(pdf_local.PdfError, match="too large") as excinfo:
            pdf_local._download(f"{base}/f.pdf", tmp_path / "f")
    assert excinfo.value.size > 100_000
    assert (tmp_path / "f").stat().st_size < 300_000


def test_redirect_body_is_not_read(allow_loopback, tmp_path):
    sent = []

    def flood(request):
        request.send_response(302)
        request.send_header("Location", "/real.pdf")
        request.end_headers()
        for _ in range(400):
            request.wfile.write(b"x" * 100_000)
            sent.append(100_000)

    with serve({"/f.pdf": flood, "/real.pdf": reply(make_pdf([LINE]))}) as base:
        pdf_local._download(f"{base}/f.pdf", tmp_path / "f")
        time.sleep(0.2)
    assert sum(sent) < 20_000_000


def test_redirect_to_a_private_address_is_refused(monkeypatch, tmp_path):
    checked = []

    def first_hop_only(raw):
        checked.append(raw)
        return len(checked) == 1

    monkeypatch.setattr(pdf_local, "_is_public_address", first_hop_only)
    hits = []
    routes = {
        "/f.pdf": reply(status=302, headers={"Location": "/internal", "Content-Length": "0"}),
        "/internal": lambda request: hits.append(1),
    }
    with serve(routes) as base:
        with pytest.raises(pdf_local.PdfError, match="non-public"):
            pdf_local._download(f"{base}/f.pdf", tmp_path / "f")
    assert hits == []


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_child_process_never_connects_to_loopback(tmp_path, scheme, host):
    """End to end through the real child, for both connection classes."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(0.3)
        with pytest.raises(pdf_local.PdfError, match="non-public"):
            pdf_local.fetch_pdf(f"{scheme}://{host}:{listener.getsockname()[1]}/f.pdf", tmp_path / "f", 10)
        with pytest.raises(socket.timeout):
            listener.accept()


def test_hanging_download_is_killed_at_the_deadline(tmp_path, monkeypatch):
    """Whatever the child is stuck on (DNS, slow headers), the parent returns on time."""
    stuck = tmp_path / "stuck.py"
    stuck.write_text("import time; time.sleep(30)")
    monkeypatch.setattr(pdf_local, "__file__", str(stuck))
    started = time.monotonic()
    with pytest.raises(pdf_local.PdfError, match="time budget"):
        pdf_local.fetch_pdf(PDF_URL, tmp_path / "f", 0.5)
    assert time.monotonic() - started < 5


def test_crashed_child_is_a_plain_failure(tmp_path, monkeypatch):
    broken = tmp_path / "broken.py"
    broken.write_text("raise SystemExit(3)")
    monkeypatch.setattr(pdf_local, "__file__", str(broken))
    with pytest.raises(pdf_local.PdfError, match="download failed"):
        pdf_local.fetch_pdf(PDF_URL, tmp_path / "f", 10)


def test_connect_tries_ipv4_when_ipv6_is_unsupported(allow_loopback, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        target = listener.getsockname()
        infos = [(12345, socket.SOCK_STREAM, 0, "", ("::1", 1, 0, 0)), (socket.AF_INET, socket.SOCK_STREAM, 0, "", target)]
        monkeypatch.setattr(pdf_local.socket, "getaddrinfo", lambda *a, **k: infos)
        pdf_local._connect_public(("example.com", 80)).close()


@pytest.mark.parametrize(
    "address,public",
    [
        ("93.184.216.34", True), ("2606:4700::1111", True), ("127.0.0.1", False), ("10.0.0.5", False),
        ("192.168.1.1", False), ("169.254.169.254", False), ("::1", False), ("fe80::1%en0", False),
        ("::ffff:127.0.0.1", False), ("0.0.0.0", False), ("not-an-ip", False), ("::127.0.0.1", False),
        ("64:ff9b::a9fe:a9fe", False), ("64:ff9b::5db8:d822", True), ("fec0::1", False), ("224.0.0.1", False),
        ("ff02::1", False), ("198.18.0.1", False),
    ],
)
def test_public_address_check(address, public):
    assert pdf_local._is_public_address(address) is public


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/a.pdf", "javascript:1", ""])
def test_download_rejects_other_schemes(url, tmp_path):
    with pytest.raises(pdf_local.PdfError, match="http"):
        pdf_local._download(url, tmp_path / "f")


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------


@pytest.fixture
def pdf_file(tmp_path):
    def write(content):
        path = tmp_path / "input.pdf"
        path.write_bytes(content if isinstance(content, bytes) else make_pdf(content))
        return path

    return write


@pytest.fixture
def fake_tool(tmp_path):
    """An executable standing in for pdftotext, with the given Python body."""

    def write(body):
        path = tmp_path / "tool"
        path.write_text(f"#!{sys.executable}\nimport sys, time\n{body}\n")
        path.chmod(0o755)
        return str(path)

    return write


@needs_pdftotext
def test_real_extraction_returns_all_pages(pdf_file):
    result = pdf_local.pdf_to_text(pdf_file([f"{LINE} Page {n}" for n in (1, 2, 3)]), REAL_PDFTOTEXT, 10)
    assert (result.pages, result.sparse_pages) == (3, 0)
    assert "Page 1" in result.text and "Page 3" in result.text and "\f" not in result.text


@needs_pdftotext
def test_real_extraction_rejects_scans_and_damaged_files(pdf_file):
    with pytest.raises(pdf_local.PdfError, match="scan"):
        pdf_local.pdf_to_text(pdf_file(["", ""]), REAL_PDFTOTEXT, 10)
    with pytest.raises(pdf_local.PdfError, match="could not read"):
        pdf_local.pdf_to_text(pdf_file(b"%PDF-1.4 garbage"), REAL_PDFTOTEXT, 10)


@needs_pdftotext
@pytest.mark.parametrize("dense,blank,flagged", [(8, 1, False), (8, 2, False), (8, 6, True), (1, 2, True)])
def test_dense_pages_do_not_hide_scanned_ones(pdf_file, dense, blank, flagged):
    result = pdf_local.pdf_to_text(pdf_file([LINE * 4] * dense + [""] * blank), REAL_PDFTOTEXT, 10)
    assert result.sparse_pages == blank and result.has_scanned_sections is flagged


def test_text_output_is_capped(fake_tool, pdf_file, monkeypatch):
    monkeypatch.setattr(pdf_local, "MAX_TEXT_BYTES", 1_000_000)
    endless = fake_tool("while True: sys.stdout.write('x' * 100000)")
    with pytest.raises(pdf_local.PdfError, match="too large"):
        pdf_local.pdf_to_text(pdf_file([LINE]), endless, 20)


def test_hanging_parser_is_killed(fake_tool, pdf_file):
    started = time.monotonic()
    with pytest.raises(pdf_local.PdfError, match="timed out"):
        pdf_local.pdf_to_text(pdf_file([LINE]), fake_tool("time.sleep(30)"), 0.5)
    assert time.monotonic() - started < 5


def test_broken_font_map_is_rejected(fake_tool, pdf_file):
    tool = fake_tool("sys.stdout.buffer.write(('\\ue000' * 200 + '\\f').encode())")
    with pytest.raises(pdf_local.PdfError, match="unreadable"):
        pdf_local.pdf_to_text(pdf_file([LINE]), tool, 10)


def test_unreadable_text_layer_is_detected():
    assert pdf_local._unreadable_ratio("\ue000\ue001 ab") == 0.5
    assert pdf_local._unreadable_ratio("报告 plain text é") == 0


# ---------------------------------------------------------------------------
# Usage log
# ---------------------------------------------------------------------------


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    path = tmp_path / "state" / "usage.jsonl"
    monkeypatch.setenv(usage_log.ENV_VAR, str(path))
    return path


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_search_is_logged_wherever_the_payload_goes(monkeypatch, log_file, tmp_path):
    monkeypatch.setenv("FIRECRAWL_CLI_OUTPUT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, search_response(html_result())))
    cli.run_search(parse(["search", "--query", "甲", "--query", "b"]), "secret-key")
    logged = rows(log_file)
    finished = [row for row in logged if row["event"] == "finish"]
    assert len(logged) == 4 and {row["targets"][0] for row in finished} == {"甲", "b"}
    assert all(row["credits_used"] == 3 and row["exit_code"] == 0 for row in finished)
    assert all("elsewhere" in row["output"] and row["output"].endswith(".json") for row in finished)
    assert "secret-key" not in log_file.read_text(encoding="utf-8")
    assert log_file.stat().st_mode & 0o077 == 0


def test_failures_and_killed_calls_leave_a_trace(monkeypatch, log_file):
    monkeypatch.setattr(cli, "_post_json", lambda *a: (None, None))
    cli.run_search(parse(["search", "q"]), "key")
    start, finish = rows(log_file)
    assert start["call_id"] == finish["call_id"]
    assert finish["exit_code"] == 13 and finish["credits_used"] is None and "network" in finish["error"]

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_post_json", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cli.run_search(parse(["search", "killed"]), "key")
    assert rows(log_file)[-1]["event"] == "start"


def test_extract_and_scrape_are_logged(monkeypatch, log_file, tmp_path, scrape_ok_fixture):
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, scrape_ok_fixture))
    cli.run_extract(parse(["extract", "https://a.com", "https://b.com"]), "key")
    raw = {"success": True, "data": {"rawHtml": "<p>", "metadata": {"creditsUsed": 1}}}
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, raw))
    cli.run_scrape(parse(["scrape", "https://a.com", "--raw-html", "--output", str(tmp_path / "a.html")]), "key")
    extract, scrape = [row for row in rows(log_file) if row["event"] == "finish"]
    assert extract["targets"] == ["https://a.com", "https://b.com"] and extract["exit_code"] == 0
    assert scrape["command"] == "scrape" and scrape["credits_used"] == 1


def test_failed_extract_is_logged_with_its_exit_code(monkeypatch, log_file, capsys):
    monkeypatch.setattr(cli, "_post_json", lambda *a: (402, {"error": "no credits"}))
    cli.run_extract(parse(["extract", "https://a.com"]), "key")
    assert rows(log_file)[-1]["exit_code"] == 11
    assert "pdftotext not found" in capsys.readouterr().err


def test_log_location_and_opt_out(monkeypatch, tmp_path):
    monkeypatch.setenv(usage_log.ENV_VAR, "off")
    assert usage_log.log_path() is None
    monkeypatch.delenv(usage_log.ENV_VAR)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert usage_log.log_path() == tmp_path / "firecrawl-skill" / "usage.jsonl"


def test_unwritable_log_only_warns(monkeypatch, tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv(usage_log.ENV_VAR, str(blocker / "usage.jsonl"))
    monkeypatch.setattr(cli, "_post_json", lambda *a: (200, search_response(html_result())))
    code, _, _ = cli.run_search(parse(["search", "q"]), "key")
    assert code == 0 and "could not write the usage log" in capsys.readouterr().err
