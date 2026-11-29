"""Isolated, bounded reading of public HTML, PDF and JavaScript pages.

The worker receives no bot credentials and never imports bot or opens its DB.
Only one expensive reader runs at a time in each application process.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlparse

if __name__ == "__main__" and "--worker" in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from url_enricher import EnrichmentError, HttpUrlEnricher, _extract_title, _page_text, assert_safe_url, is_safe_url

TEXT_LIMIT = 12000
BYTE_LIMIT = 8 * 1024 * 1024
TIME_LIMIT = 30
RSS_LIMIT = 512 * 1024 * 1024
_READER_SLOT = threading.BoundedSemaphore(1)


def _container_memory():
    """Return (limit, remaining) for a bounded Linux cgroup, or None."""
    for limit_path, usage_path in (
        ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ):
        try:
            limit = int(Path(limit_path).read_text().strip())
            usage = int(Path(usage_path).read_text().strip())
            if 0 < limit < 1 << 60:
                return limit, max(0, limit - usage)
        except (OSError, ValueError):
            continue
    return None


def _check_url(url):
    if not isinstance(url, str) or len(url) > 2048 or not is_safe_url(url):
        raise EnrichmentError("invalid_or_private_url")
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        raise EnrichmentError("credentials_in_url")
    assert_safe_url(url)


def _excerpt(text, offset):
    text = str(text or "").strip()
    source_truncated = len(text) > 250000
    text = text[:250000]
    if offset > len(text):
        raise EnrichmentError("invalid_offset")
    end = offset + TEXT_LIMIT
    return {"text": text[offset:end], "offset": offset,
            "next_offset": end if end < len(text) else None, "truncated": end < len(text),
            "source_truncated": source_truncated}


def _read_http(url, page_number, offset):
    adapter = HttpUrlEnricher(fetch_bytes_limit=BYTE_LIMIT, allow_pdf=True)
    final_url, raw, encoding, content_type = adapter.fetch_document(url)
    if content_type == "application/pdf" or b"%PDF-" in raw[:1024]:
        from pypdf import PdfReader
        try:
            reader = PdfReader(io.BytesIO(raw), strict=False)
            if reader.is_encrypted and not reader.decrypt(""):
                raise EnrichmentError("pdf_encrypted")
            total = len(reader.pages)
            if page_number > total:
                raise EnrichmentError("invalid_page")
            text = reader.pages[page_number - 1].extract_text() or ""
        except EnrichmentError:
            raise
        except Exception:
            raise EnrichmentError("invalid_pdf") from None
        if not text.strip():
            raise EnrichmentError("pdf_no_text")
        excerpt = _excerpt(text, offset)
        return {"url": final_url, "reader": "pdf", "page": page_number, "total_pages": total,
                "next_page": page_number + 1 if page_number < total and excerpt["next_offset"] is None else None,
                **excerpt}
    if page_number != 1:
        raise EnrichmentError("invalid_page")
    html = raw.decode(encoding or "utf-8", errors="replace")
    text = _page_text(html, limit=250001)
    if not text:
        raise EnrichmentError("no_readable_text")
    return {"url": final_url, "reader": "html", "title": _extract_title(html), **_excerpt(text, offset)}


def _browser_request_allowed(request):
    if request.method not in {"GET", "HEAD"} or request.resource_type not in {"document", "script", "stylesheet", "xhr", "fetch"}:
        return False
    try:
        _check_url(request.url)
        return True
    except Exception:
        return False


def _read_browser(url, offset):
    from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout
    try:
        with sync_playwright() as playwright:
            remote = os.getenv("NOEMA_RESEARCH_BROWSER_CDP_URL", "").strip()
            if remote:
                # Operator-configured browser service, never a model argument.
                # A fresh context carries no user's existing browser session.
                browser = playwright.chromium.connect_over_cdp(remote, timeout=10000)
            else:
                browser = playwright.chromium.launch(headless=True, chromium_sandbox=os.name != "nt", args=["--disable-dev-shm-usage"])
            context = None
            try:
                context = browser.new_context(accept_downloads=False, service_workers="block")
                requests_seen = 0
                def guard(route):
                    nonlocal requests_seen
                    requests_seen += 1
                    if requests_seen > 80 or not _browser_request_allowed(route.request):
                        route.abort()
                    else:
                        route.continue_()
                context.route("**/*", guard)
                context.route_web_socket("**/*", lambda socket: socket.close())
                page = context.new_page()
                response = page.goto(url, wait_until="domcontentloaded", timeout=12000)
                if response and response.status >= 400:
                    raise EnrichmentError(f"http_{response.status}")
                # Bounded settling for client-side hydration, never networkidle.
                page.wait_for_timeout(1200)
                try:
                    page.wait_for_function("document.body && document.body.innerText.trim().length > 40", timeout=3500)
                except BrowserTimeout:
                    pass
                _check_url(page.url)
                text = page.locator("body").inner_text(timeout=3000)
                if not text.strip():
                    raise EnrichmentError("no_readable_text")
                return {"url": page.url, "reader": "javascript", "title": page.title(), **_excerpt(text, offset)}
            finally:
                try:
                    if context:
                        context.close()
                finally:
                    browser.close()
    except EnrichmentError:
        raise
    except BrowserTimeout:
        raise EnrichmentError("reader_timeout") from None
    except Exception as error:
        if "chromium sandboxing failed" in str(error).casefold() or "no usable sandbox" in str(error).casefold():
            raise EnrichmentError("browser_sandbox_unavailable") from None
        raise EnrichmentError("browser_unavailable") from None


def _worker(payload):
    url = payload["url"]
    _check_url(url)
    if payload.get("render_js"):
        return _read_browser(url, payload["offset"])
    return _read_http(url, payload["page"], payload["offset"])


def _terminate_tree(process):
    import psutil
    try:
        descendants = psutil.Process(process.pid).children(recursive=True)
    except psutil.Error:
        descendants = []
    for child in reversed(descendants):
        try:
            child.kill()
        except psutil.Error:
            pass
    if process.poll() is None:
        process.kill()
    process.communicate(timeout=5)


def read_public_document(url, *, render_js=False, page=1, offset=0):
    """Run one reader with a wall-clock and whole-process-tree RSS budget."""
    if (not isinstance(page, int) or isinstance(page, bool) or page < 1 or page > 10000
            or not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 250000
            or not isinstance(render_js, bool) or (render_js and page != 1)):
        raise EnrichmentError("invalid_read_range")
    if not isinstance(url, str) or not is_safe_url(url) or len(url) > 2048:
        raise EnrichmentError("invalid_or_private_url")
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        raise EnrichmentError("credentials_in_url")
    memory = _container_memory()
    remote = os.getenv("NOEMA_RESEARCH_BROWSER_CDP_URL", "").strip()
    if render_js and not remote and memory and memory[0] < 768 * 1024 * 1024:
        raise EnrichmentError("browser_memory_unavailable")
    job_budget = min(RSS_LIMIT, memory[1] - 96 * 1024 * 1024) if memory else RSS_LIMIT
    if job_budget < 96 * 1024 * 1024:
        raise EnrichmentError("reader_memory_limit")
    if not _READER_SLOT.acquire(blocking=False):
        raise EnrichmentError("reader_busy")
    process = None
    temporary = None
    try:
        import psutil
        allowed_env = {key: value for key, value in os.environ.items() if key.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "PLAYWRIGHT_BROWSERS_PATH", "NOEMA_RESEARCH_BROWSER_CDP_URL"
        }}
        temporary = tempfile.TemporaryDirectory(prefix="noema-reader-", ignore_cleanup_errors=True)
        directory = temporary.name
        worker_options = {}
        if os.name == "posix" and os.getuid() == 0:
            # Keep the reader/browser away from the application's root identity.
            os.chown(directory, 65534, 65534)
            worker_options = {"user": 65534, "group": 65534, "extra_groups": []}
        allowed_env["TMPDIR"] = directory
        process = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", env=allowed_env, cwd=directory, **worker_options,
        )
        started = time.monotonic()
        incoming = json.dumps({"url": url, "render_js": render_js, "page": page, "offset": offset, "memory_budget": job_budget})
        while True:
            try:
                output, _ = process.communicate(incoming, timeout=.2)
                break
            except subprocess.TimeoutExpired:
                incoming = None
                if time.monotonic() - started > TIME_LIMIT:
                    raise EnrichmentError("reader_timeout")
                try:
                    root = psutil.Process(process.pid)
                    usage = sum(item.memory_info().rss for item in [root, *root.children(recursive=True)] if item.is_running())
                    available = _container_memory()
                    if usage > job_budget or (available and available[1] < 64 * 1024 * 1024):
                        raise EnrichmentError("reader_memory_limit")
                except psutil.Error:
                    pass
        if process.returncode or len(output.encode("utf-8")) > 100000:
            raise EnrichmentError("reader_failed")
        result = json.loads(output)
        if not result.get("ok"):
            raise EnrichmentError(result.get("error", "reader_failed"))
        return result
    except EnrichmentError:
        raise
    except Exception:
        raise EnrichmentError("reader_failed") from None
    finally:
        try:
            if process and process.poll() is None:
                _terminate_tree(process)
        finally:
            if temporary:
                temporary.cleanup()
            _READER_SLOT.release()


if __name__ == "__main__":
    try:
        payload = json.loads(sys.stdin.read(10000))
        if os.name == "posix" and not payload.get("render_js"):
            import resource
            memory_budget = min(384 * 1024 * 1024, int(payload.get("memory_budget", RSS_LIMIT)))
            resource.setrlimit(resource.RLIMIT_AS, (memory_budget, memory_budget))
            resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
        result = {"ok": True, **_worker(payload)}
    except EnrichmentError as error:
        code = str(error).split(":", 1)[0]
        safe = {"invalid_or_private_url", "credentials_in_url", "unsafe_url", "http_401", "http_403", "http_404", "http_429", "not_html", "too_large", "too_many_redirects", "invalid_offset", "invalid_page", "invalid_pdf", "pdf_encrypted", "pdf_no_text", "no_readable_text", "browser_unavailable", "browser_sandbox_unavailable", "reader_timeout"}
        result = {"ok": False, "error": code if code in safe else "reader_failed"}
    except Exception:
        result = {"ok": False, "error": "reader_failed"}
    sys.stdout.write(json.dumps(result, ensure_ascii=True))
