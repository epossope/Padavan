"""Same-origin Telegram Mini App API; all data is scoped to signed Telegram identity."""
import asyncio
import contextlib
import inspect
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote as url_quote

from aiohttp import web
from media_cache import image_thumbnail, thumbnail_version


MINIAPP_BUILD_ASSETS = (
    "index.html", "tokens.js", "ui.js", "orb.js", "app.js", "screens.js", "mobile.js", "voice-conversation.js",
    "style.css", "mobile.css", "refinement.css", "design-match.css", "EAGENT_DESIGN_TOKENS.json",
)


def miniapp_build_id(root: Path) -> str:
    """Stable content address for every immutable Mini App asset, without Git."""
    configured = os.getenv("NOEMA_BUILD_ID", "").strip()
    if configured:
        safe = "".join(char for char in configured if char.isascii() and (char.isalnum() or char in "._-"))[:80]
        if safe:
            return safe
    digest = hashlib.sha256()
    for name in MINIAPP_BUILD_ASSETS:
        content = (root / name).read_bytes()
        digest.update(name.encode("utf-8") + b"\0" + content + b"\0")
    return "ui-" + digest.hexdigest()[:12]


APP_BUILD_ID = miniapp_build_id(Path(__file__).parent / "miniapp")
BOOT_FAILURE_STAGES = {
    "HTML", "ASSETS", "TG_DATA", "STATE_REQUEST", "STATE_OK", "SCREENS_INIT", "APP_READY",
    "CLIENT_STARTED", "ASSETS_READY", "TG_DATA_READY", "STATE_RECEIVED",
    "SCREENS_INIT_START", "SCREENS_INIT_OK", "ROOT_RENDERED",
}
BOOT_FAILURE_FIELDS = {"build_id", "last_boot_stage", "platform", "telegram_version", "elapsed_ms", "error_code"}
BOOT_TRACE_STAGES = {
    "CLIENT_STARTED", "ASSETS_READY", "TG_DATA_READY", "STATE_RECEIVED",
    "SCREENS_INIT_START", "SCREENS_INIT_OK", "ROOT_RENDERED", "APP_READY",
}
BOOT_TRACE_FIELDS = {"build_id", "stage", "platform", "elapsed_ms"}
BOOT_FAILURE_VALUE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")


def miniapp_platform_from_user_agent(user_agent: str) -> str:
    """Return a coarse platform category without retaining the User-Agent."""
    value = str(user_agent or "").lower()
    if any(marker in value for marker in ("iphone", "ipad", "ipod")):
        return "ios"
    if "android" in value:
        return "android"
    if any(marker in value for marker in ("windows", "macintosh", "mac os x", "linux", "cros")):
        return "desktop"
    return "unknown"


def miniapp_semantic_request_id(chat_id: int, client_request_id: object) -> str:
    """Validate opaque client turn token and namespace it by trusted owner."""
    raw = str(client_request_id or "").strip()
    try:
        parsed = uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        raise ValueError("invalid_request_id") from None
    if str(parsed) != raw.lower() or len(raw) != 36:
        raise ValueError("invalid_request_id")
    return f"mini:{int(chat_id)}:{parsed}"


def register_miniapp(app, core):
    root = Path(__file__).parent / "miniapp"
    locks = {}
    weather_cache = {}
    exchange_cache = {}
    default_widgets = ["tasks", "next_event", "notes", "reminders", "budget", "recent_saved"]
    widget_types = set(default_widgets) | {"people"}
    client_latency_metrics = {
        "wake_ms", "stt_first_partial_ms", "stt_final_ms", "llm_ttft_ms",
        "tts_queue_wait_ms", "tts_prepare_ms", "tts_first_start_ms",
        "tts_first_chunk_ms", "tts_voice_name", "tts_engine_name",
        "tts_enqueue_ms", "tts_synthesis_start_ms", "tts_synthesis_done_ms",
        "tts_prepare_start_ms", "tts_first_audio_ready_ms", "tts_playback_start_ms",
        "tts_play_start_ms", "tts_play_end_ms", "tts_playback_gap_ms", "tts_total_ms",
        "speech_text_length_chars", "total_response_start_ms", "total_ms",
    }
    client_voice_robustness_metrics = {
        "barge_in_reason_code", "barge_in_duration_ms", "barge_in_peak_rms",
        "barge_in_rms", "barge_in_vad_probability", "audio_capture_sample_rate_hz",
        "stt_stream_sample_rate_hz", "vad_engine", "vad_engine_name",
        "vad_fallback_reason", "vad_fallback_reason_code",
        "noise_floor_rms", "speech_start_probability", "speech_start_rms",
        "realtime_empty_final_count", "realtime_fallback_batch_count",
        "batch_fallback_success_count", "stt_ws_connect_ms", "vosk_load_ms",
        "silero_load_ms", "get_user_media_ms", "mic_permission_ms",
        "conversation_ready_ms",
    }
    client_telemetry_metrics = client_latency_metrics | client_voice_robustness_metrics
    jobs = {}
    job_locks = {}
    jobs_lock = threading.Lock()
    download_tickets = {}
    download_tickets_lock = threading.Lock()
    MAX_DOWNLOAD_TICKETS = 256

    def diagnostic(event, **fields):
        journal = getattr(core, "DIAGNOSTICS", None)
        if journal:
            journal.record(event, **fields)

    def thumbnail_record(cid, file_id):
        """Resolve a thumbnail source and clean only provably stale relations."""
        with core.conn() as c:
            row = c.execute("SELECT local_path,mime_type FROM files WHERE chat_id=? AND id=?", (cid, file_id)).fetchone()
            if not row:
                stale = c.execute("SELECT 1 FROM person_media WHERE chat_id=? AND file_id=? LIMIT 1", (cid, file_id)).fetchone()
                if stale:
                    c.execute("DELETE FROM person_media WHERE chat_id=? AND file_id=?", (cid, file_id))
                    return None, "STALE_PERSON_MEDIA"
                # File deletion is a hard delete, so an old/deleted id and a
                # never-valid id are intentionally indistinguishable.
                return None, "FILE_RECORD_MISSING"
        if not str(row["mime_type"] or "").startswith("image/"):
            return None, "UNSUPPORTED_MEDIA"
        if not row["local_path"] or not Path(row["local_path"]).is_file():
            return None, "STORAGE_OBJECT_MISSING"
        return row, ""

    def runtime_cache_counts():
        with download_tickets_lock:
            now = time.monotonic()
            expired = [key for key, value in download_tickets.items() if value["expires_at"] <= now]
            for key in expired:
                download_tickets.pop(key, None)
            tickets = len(download_tickets)
        try:
            thumbnails = sum(1 for path in (Path(core.STORAGE_ROOT) / "media_thumbnails").glob("*.webp") if path.is_file())
        except OSError:
            thumbnails = -1
        return {"thumbnail_cache_count": thumbnails, "download_ticket_cache_count": tickets,
                "weather_cache_count": len(weather_cache), "exchange_cache_count": len(exchange_cache),
                "miniapp_lock_count": len(locks), "miniapp_job_count": len(jobs)}

    setattr(core, "miniapp_runtime_cache_counts", runtime_cache_counts)

    def issue_download_ticket(request, cid, path, filename, mime_type, source):
        """Create a single-use owner-authorized external download URL (five minutes)."""
        ticket = secrets.token_urlsafe(32)
        with download_tickets_lock:
            now = time.monotonic()
            for key, value in list(download_tickets.items()):
                if value["expires_at"] <= now:
                    download_tickets.pop(key, None)
            if len(download_tickets) >= MAX_DOWNLOAD_TICKETS:
                oldest = min(download_tickets, key=lambda key: download_tickets[key]["expires_at"])
                download_tickets.pop(oldest, None)
            download_tickets[ticket] = {"owner": cid, "path": str(path), "filename": str(filename),
                                        "mime_type": str(mime_type or "application/octet-stream"), "expires_at": now + 300}
        diagnostic("artifact_download_ticket", source=source, result="issued")
        return f"{request.scheme}://{request.host}/api/v1/miniapp/download/{ticket}"

    def take_download_ticket(ticket):
        with download_tickets_lock:
            value = download_tickets.pop(str(ticket), None)
        if not value or value["expires_at"] <= time.monotonic() or not Path(value["path"]).is_file():
            return None
        return value

    def ensure_jobs_table():
        if not callable(getattr(core, "conn", None)):
            return
        with core.conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS miniapp_jobs(
                id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL, completed_at TEXT, notified_at TEXT,
                error_code TEXT NOT NULL DEFAULT ''
            )""")
            columns = {row["name"] for row in c.execute("PRAGMA table_info(miniapp_jobs)")}
            if "notified_at" not in columns:
                c.execute("ALTER TABLE miniapp_jobs ADD COLUMN notified_at TEXT")

    ensure_jobs_table()

    def persist_job(job_id, cid, status, error_code=""):
        now = datetime.now(timezone.utc).isoformat()
        completed_at = now if status in {"done", "error"} else None
        with jobs_lock:
            previous = jobs.get(job_id, {})
            jobs[job_id] = {
                "id": job_id, "chat_id": cid, "status": status,
                "created_at": previous.get("created_at", now),
                "completed_at": completed_at, "notified_at": previous.get("notified_at"),
                "error_code": error_code,
            }
            if len(jobs) > 256:
                completed = sorted((value for value in jobs.values() if value["status"] in {"done", "error"}), key=lambda value: value["completed_at"] or value["created_at"])
                for value in completed[:max(0, len(jobs) - 256)]:
                    jobs.pop(value["id"], None)
        if not callable(getattr(core, "conn", None)):
            return
        with core.conn() as c:
            if status == "running":
                c.execute("INSERT INTO miniapp_jobs(id,chat_id,status,created_at,error_code) VALUES(?,?,?,?,?)",
                          (job_id, cid, status, now, ""))
            else:
                c.execute("UPDATE miniapp_jobs SET status=?,completed_at=?,error_code=? WHERE id=? AND chat_id=?",
                          (status, completed_at, error_code[:80], job_id, cid))

    def job_status(job_id, cid):
        if callable(getattr(core, "conn", None)):
            with core.conn() as c:
                row = c.execute("SELECT id,status,created_at,completed_at,error_code FROM miniapp_jobs WHERE id=? AND chat_id=?",
                                (job_id, cid)).fetchone()
            if row:
                return dict(row)
        with jobs_lock:
            job = jobs.get(job_id)
        if not job or job["chat_id"] != cid:
            raise ValueError("Запрос не найден")
        return {key: value for key, value in job.items() if key != "chat_id"}

    def acknowledge_reminder_for_owner(cid, reminder_id):
        """Stop repeats and reveal the one active Telegram message, if any."""
        with core.conn() as c:
            row = c.execute("SELECT acknowledged,last_sent_message_id FROM reminders WHERE id=? AND chat_id=?",
                            (reminder_id, cid)).fetchone()
            if not row or row["acknowledged"]:
                return None
            c.execute("UPDATE reminders SET acknowledged=1,next_followup_at='',last_sent_message_id=NULL WHERE id=? AND chat_id=? AND acknowledged=0",
                      (reminder_id, cid))
        return row["last_sent_message_id"]

    def claim_completion_notification(job_id, cid):
        """Reserve one generic completion notice without ever storing answer text."""
        now = datetime.now(timezone.utc).isoformat()
        if callable(getattr(core, "conn", None)):
            with core.conn() as c:
                cursor = c.execute(
                    "UPDATE miniapp_jobs SET notified_at=? WHERE id=? AND chat_id=? "
                    "AND status='done' AND (notified_at IS NULL OR notified_at='')",
                    (now, job_id, cid),
                )
            return bool(cursor.rowcount)
        with jobs_lock:
            job = jobs.get(job_id)
            if not job or job["chat_id"] != cid or job["status"] != "done" or job.get("notified_at"):
                return False
            job["notified_at"] = now
            return True

    async def notify_completion(job_id, cid):
        telegram_app = app.get("telegram_app")
        bot = getattr(telegram_app, "bot", None)
        if bot is None or not claim_completion_notification(job_id, cid):
            return
        try:
            await bot.send_message(chat_id=cid, text="Ответ готов. Открой Noema, чтобы продолжить разговор.")
        except Exception:
            core.LOGGER.warning("Mini App completion notice failed for chat %s", cid)

    def telemetry_values(args):
        values = args.get("metrics")
        if not isinstance(values, dict) or len(values) > len(client_telemetry_metrics):
            raise ValueError("Некорректная телеметрия")
        clean = []
        for name, value in values.items():
            if name not in client_telemetry_metrics:
                raise ValueError("Некорректная телеметрия")
            samples = value if isinstance(value, list) else [value]
            if not samples or len(samples) > 80:
                raise ValueError("Некорректная телеметрия")
            for sample in samples:
                if isinstance(sample, bool) or not isinstance(sample, (int, float)):
                    raise ValueError("Некорректная телеметрия")
                sample = float(sample)
                if not 0 <= sample <= 900000:
                    raise ValueError("Некорректная телеметрия")
                clean.append((name, sample))
        if len(clean) > 400:
            raise ValueError("Некорректная телеметрия")
        return clean

    async def register_signed_user(user):
        """Register a verified Mini App profile without blocking request UI."""
        register = getattr(core, "register_bot_user", None)
        if callable(register):
            await asyncio.to_thread(register, user["id"], user)

    def widgets_for(cid):
        try:
            value = json.loads(core.app_setting(f"miniapp_home_widgets:{cid}", "null"))
            if isinstance(value, list) and all(isinstance(x, str) and x in widget_types for x in value) and len(set(value)) == len(value):
                return value
        except (ValueError, TypeError):
            pass
        return list(default_widgets)

    def budget_for(cid, args):
        today = datetime.now(core.timezone_for(cid)).date()
        start = str(args.get("date_from") or today.replace(day=1).isoformat())
        end = str(args.get("date_to") or today.isoformat())
        first, last = datetime.strptime(start, "%Y-%m-%d"), datetime.strptime(end, "%Y-%m-%d")
        if not 0 <= (last - first).days <= 3660:
            raise ValueError("Некорректный период")
        with core.conn() as c:
            items = [dict(row) for row in c.execute(
                "SELECT id,amount,currency,category,description,merchant,spent_at,kind FROM expenses "
                "WHERE chat_id=? AND substr(spent_at,1,10)>=? AND substr(spent_at,1,10)<=? ORDER BY spent_at DESC,id DESC",
                (cid, start, end))]
        totals = {}
        for item in items:
            total = totals.setdefault(item["currency"] or "RUB", {"income": 0, "expense": 0})
            total["income" if item["kind"] == "income" else "expense"] += abs(float(item["amount"]))
        for total in totals.values():
            total.update(income=round(total["income"], 2), expense=round(total["expense"], 2))
            total["balance"] = round(total["income"] - total["expense"], 2)
        # Do not add different currencies into a misleading combined amount.
        summary = next(iter(totals.values())) if len(totals) == 1 else {"income": 0, "expense": 0, "balance": 0}
        return {"items": items, "count": len(items), "date_from": start, "date_to": end,
                "currency_totals": totals, "mixed_currencies": len(totals) > 1, **summary}

    async def index(request):
        platform = miniapp_platform_from_user_agent(request.headers.get("User-Agent", ""))
        # WARNING is intentional for this temporary trace: the application
        # does not configure an INFO log level, so INFO is not reliably visible.
        core.LOGGER.warning("miniapp_trace stage=HTML_REQUEST build=%s platform=%s", APP_BUILD_ID, platform)
        diagnostic("miniapp_trace", stage="HTML_REQUEST", build=APP_BUILD_ID, platform=platform)
        html = (root / "index.html").read_text(encoding="utf-8").replace("__NOEMA_APP_BUILD_ID__", APP_BUILD_ID)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def asset(request):
        requested = (root / request.match_info.get("filename", "")).resolve()
        if root.resolve() not in requested.parents or not requested.is_file():
            raise web.HTTPNotFound()
        current_build = request.query.get("v") == APP_BUILD_ID
        # `nosniff` turns an HTML error page or an incorrect MIME response into
        # a script load error, which the independent pre-boot controller owns.
        headers = {
            "Cache-Control": "public, max-age=31536000, immutable" if current_build else "no-cache",
            "X-Content-Type-Options": "nosniff",
        }
        if requested.suffix == ".js":
            source = requested.read_text(encoding="utf-8").replace("__NOEMA_APP_BUILD_ID__", APP_BUILD_ID)
            return web.Response(text=source, content_type="application/javascript", headers=headers)
        return web.FileResponse(requested, headers=headers)

    async def boot_telemetry(request):
        try:
            payload = await request.json()
        except (json.JSONDecodeError, TypeError):
            raise web.HTTPBadRequest(text="Некорректная telemetry")
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="Некорректная telemetry")
        if set(payload) == BOOT_TRACE_FIELDS:
            build_id = payload.get("build_id")
            stage = payload.get("stage")
            platform = payload.get("platform")
            elapsed_ms = payload.get("elapsed_ms")
            if (not isinstance(build_id, str) or not BOOT_FAILURE_VALUE_RE.fullmatch(build_id)
                    or stage not in BOOT_TRACE_STAGES
                    or platform not in {"ios", "android", "desktop", "unknown"}
                    or isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, int)
                    or not 0 <= elapsed_ms <= 120_000):
                raise web.HTTPBadRequest(text="Некорректная telemetry")
            logger = getattr(core, "LOGGER", None)
            if logger:
                logger.warning("miniapp_trace stage=%s build=%s platform=%s elapsed_ms=%s",
                               stage, build_id, platform, elapsed_ms)
            diagnostic("miniapp_trace", stage=stage, build=build_id, platform=platform, elapsed_ms=elapsed_ms)
            return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
        if set(payload) != BOOT_FAILURE_FIELDS:
            raise web.HTTPBadRequest(text="Некорректная telemetry")
        build_id = payload.get("build_id")
        stage = payload.get("last_boot_stage")
        platform = payload.get("platform")
        telegram_version = payload.get("telegram_version")
        error_code = payload.get("error_code")
        elapsed_ms = payload.get("elapsed_ms")
        if (not all(isinstance(value, str) and BOOT_FAILURE_VALUE_RE.fullmatch(value)
                    for value in (build_id, telegram_version, error_code))
                or stage not in BOOT_FAILURE_STAGES
                or platform not in {"ios", "android", "desktop", "web", "unknown"}
                or isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, int)
                or not 0 <= elapsed_ms <= 120_000):
            raise web.HTTPBadRequest(text="Некорректная telemetry")
        logger = getattr(core, "LOGGER", None)
        if logger:
            logger.warning("miniapp_boot_failed build=%s platform=%s stage=%s error=%s elapsed_ms=%s",
                           build_id, platform, stage, error_code, elapsed_ms)
        diagnostic("miniapp_boot_failed", stage=stage, build=build_id, platform=platform,
                   elapsed_ms=elapsed_ms, error_code=error_code)
        return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})

    async def api(request):
        started = time.perf_counter()
        action = "unknown"
        is_state_request = False
        state_auth_ms = 0.0
        thumbnail_reason = ""

        def log_failure(status, error):
            if action == "thumbnail" and thumbnail_reason:
                core.LOGGER.info("miniapp_thumbnail_unavailable status=%s reason=%s", status, thumbnail_reason)
                diagnostic("media_thumbnail_unavailable", source=thumbnail_reason, status=status)
                return
            core.LOGGER.warning("miniapp_api_failure method=%s route=%s action=%s status=%s error_class=%s",
                                 request.method, request.path, action, status, error)

        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("Некорректный запрос")
            requested_action = payload.get("action", "state")
            is_state_request = requested_action == "state"
            if is_state_request:
                platform = miniapp_platform_from_user_agent(request.headers.get("User-Agent", ""))
                core.LOGGER.warning("miniapp_trace stage=STATE_REQUEST build=%s platform=%s",
                                    APP_BUILD_ID, platform)
                diagnostic("miniapp_trace", stage="STATE_REQUEST", build=APP_BUILD_ID, platform=platform)
            auth_started = time.perf_counter()
            user = core.valid_webapp_user(payload.get("init_data"))
            if not user or not isinstance(user.get("id"), int):
                if is_state_request:
                    core.LOGGER.warning("miniapp_trace stage=STATE_AUTH_FAIL build=%s error=%s",
                                        APP_BUILD_ID, "INVALID_INIT_DATA")
                    diagnostic("miniapp_trace", stage="STATE_AUTH_FAIL", build=APP_BUILD_ID,
                               error_code="INVALID_INIT_DATA")
                raise web.HTTPUnauthorized(text="Открой приложение через Telegram.")
            cid = user["id"]
            # A Mini App can be a person's first Noema interaction. Register
            # the signed Telegram profile before any state/LLM work so admin
            # accounting never depends on a separate API-key row.
            await register_signed_user(user)
            state_auth_ms = (time.perf_counter() - auth_started) * 1000
            action = requested_action
            if callable(getattr(core, "record_runtime_activity", None)):
                core.record_runtime_activity(f"miniapp:{action}")
            args = payload.get("args", {})
            if not isinstance(args, dict):
                raise ValueError("Некорректные параметры")
            # Never accept a client-supplied owner, even inside tool arguments.
            if "chat_id" in args:
                raise ValueError("Некорректные параметры")
            if action == "state":
                result = await asyncio.to_thread(state, cid, args)
            elif action == "telemetry_record":
                # Store numeric timings only.  No user text, audio, identifiers or secrets enter telemetry.
                for name, value in telemetry_values(args):
                    core.record_runtime_metric(name, value)
                result = {"enabled": bool(getattr(core, "TELEMETRY_ENABLED", False))}
            elif action in {"telemetry_export", "telemetry_reset"}:
                if cid not in getattr(core, "ADMIN_CHAT_IDS", set()):
                    raise web.HTTPForbidden(text="Недостаточно прав")
                if action == "telemetry_reset":
                    core.reset_runtime_metric_series()
                    result = {"ok": True}
                else:
                    result = core.runtime_metric_export()
            elif action == "home_layout":
                widgets = args.get("widgets")
                if not isinstance(widgets, list) or len(widgets) > len(widget_types) or any(not isinstance(x, str) or x not in widget_types for x in widgets) or len(set(widgets)) != len(widgets):
                    raise ValueError("Некорректные виджеты")
                await asyncio.to_thread(core.set_app_setting, f"miniapp_home_widgets:{cid}", json.dumps(widgets))
                result = {"widgets": widgets}
            elif action == "budget":
                result = await asyncio.to_thread(budget_for, cid, args)
            elif action == "exchange_rate":
                base = str(args.get("base", "")).strip().upper()
                currency_quote = str(args.get("quote", "")).strip().upper()
                if not (len(base) == len(currency_quote) == 3 and base.isascii() and currency_quote.isascii() and base.isalpha() and currency_quote.isalpha()):
                    raise ValueError("Некорректная валюта")
                if base == currency_quote:
                    result = {"ok": True, "base": base, "quote": currency_quote, "rate": 1.0}
                else:
                    key = (base, currency_quote)
                    cached = exchange_cache.get(key)
                    if cached and time.monotonic() - cached[0] < 600:
                        result = cached[1]
                    else:
                        result = await asyncio.to_thread(core.get_exchange_rate_live, base, currency_quote)
                        if not isinstance(result, dict) or not result.get("ok") or not isinstance(result.get("rate"), (int, float)):
                            raise RuntimeError("Курс временно недоступен")
                        if len(exchange_cache) >= 64:
                            exchange_cache.clear()
                        exchange_cache[key] = (time.monotonic(), result)
            elif action == "weather":
                city = args.get("city", "")
                if not isinstance(city, str) or len(city) > 120:
                    raise ValueError("Некорректный город")
                if not city.strip():
                    def briefing_city():
                        with core.conn() as c:
                            return c.execute("SELECT city FROM briefings WHERE chat_id=?", (cid,)).fetchone()
                    cfg = await asyncio.to_thread(briefing_city)
                    city = (cfg["city"] if cfg else "") or ""
                key = (cid, city.strip())
                cached = weather_cache.get(key)
                if cached and time.monotonic() - cached[0] < 300:
                    result = cached[1]
                else:
                    result = await asyncio.to_thread(core.get_weather, cid, city.strip())
                    if len(weather_cache) >= 256:
                        weather_cache.clear()
                    weather_cache[key] = (time.monotonic(), result)
            elif action == "archive_search":
                query = args.get("query", "")
                limit = args.get("limit", 20)
                if not isinstance(query, str) or not 1 <= len(query.strip()) <= 1000 or type(limit) is not int or not 1 <= limit <= 20:
                    raise ValueError("Некорректный поиск")
                found = await asyncio.to_thread(core.knowledge_search_tool, cid, query=query.strip(), limit=limit)
                allowed = {"id", "title", "summary", "content", "text", "category", "created_at", "updated_at", "type", "project", "tags"}
                results = [{k: v for k, v in item.items() if k in allowed} for item in found.get("results", [])]
                result = {"query": query.strip(), "count": len(results), "results": results}
            elif action == "file":
                def file_record():
                    with core.conn() as c:
                        return c.execute("SELECT local_path,original_name FROM files WHERE chat_id=? AND id=?", (cid, int(args["id"]))).fetchone()
                row = await asyncio.to_thread(file_record)
                if not row or not row["local_path"] or not Path(row["local_path"]).is_file():
                    raise web.HTTPNotFound(text="Файл недоступен")
                return web.FileResponse(row["local_path"], headers={"Cache-Control": "no-store", "Content-Disposition": "attachment"})
            elif action == "thumbnail":
                row, thumbnail_reason = await asyncio.to_thread(thumbnail_record, cid, int(args["id"]))
                if not row:
                    raise web.HTTPNotFound(text="Изображение недоступно", headers={"X-Noema-Thumbnail-Status": thumbnail_reason})
                thumbnail_started = time.perf_counter()
                cached, hit = await asyncio.to_thread(image_thumbnail, row["local_path"], Path(core.STORAGE_ROOT) / "media_thumbnails")
                if not cached:
                    thumbnail_reason = "THUMBNAIL_GENERATION_FAILED"
                    raise web.HTTPInternalServerError(text="Миниатюра временно недоступна", headers={"X-Noema-Thumbnail-Status": thumbnail_reason})
                diagnostic("media_thumbnail", media_kind="image", cache="hit" if hit else "miss",
                           duration_ms=(time.perf_counter() - thumbnail_started) * 1000)
                return web.FileResponse(cached, headers={
                    "Cache-Control": "private, max-age=86400",
                    "X-Content-Type-Options": "nosniff",
                    "Vary": "Cookie",
                })
            elif action == "artifact":
                artifact_id = str(args.get("artifact_id") or "")
                if not artifact_id or len(artifact_id) > 64:
                    raise ValueError("Некорректный файл")
                try:
                    item = core.artifact_store().metadata(
                        artifact_id, cid,
                        is_admin=cid in getattr(core, "ADMIN_CHAT_IDS", set()),
                        include_path=True,
                    )
                except PermissionError:
                    raise web.HTTPForbidden(text="Недостаточно прав")
                except FileNotFoundError:
                    raise web.HTTPNotFound(text="Файл недоступен")
                suffix = Path(item["filename"]).suffix.lower().lstrip(".") or "bin"
                disposition = f"attachment; filename=artifact.{suffix}; filename*=UTF-8''{url_quote(item['filename'])}"
                return web.FileResponse(item["local_path"], headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": disposition,
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "sandbox",
                })
            elif action == "download_ticket":
                kind = str(args.get("kind") or "")
                diagnostic("artifact_download_request", source=kind)
                if kind == "file":
                    with core.conn() as c:
                        row = c.execute("SELECT local_path,original_name,mime_type FROM files WHERE chat_id=? AND id=?", (cid, int(args["id"]))).fetchone()
                    if not row or not row["local_path"] or not Path(row["local_path"]).is_file():
                        raise web.HTTPNotFound(text="Файл недоступен")
                    result = {"url": issue_download_ticket(request, cid, row["local_path"], row["original_name"] or "file", row["mime_type"], "file")}
                elif kind == "artifact":
                    artifact_id = str(args.get("id") or "")
                    item = core.artifact_store().metadata(artifact_id, cid, is_admin=cid in getattr(core, "ADMIN_CHAT_IDS", set()), include_path=True)
                    result = {"url": issue_download_ticket(request, cid, item["local_path"], item["filename"], item["mime_type"], "artifact")}
                else:
                    raise ValueError("Некорректный файл")
            elif action == "file_update":
                result = await asyncio.to_thread(core.update_file_description, cid, int(args["id"]), args.get("description", ""))
                if not result.get("ok"):
                    raise web.HTTPNotFound(text="Файл недоступен")
            elif action == "file_delete":
                result = await asyncio.to_thread(core.delete_file, cid, int(args["id"]))
                if not result.get("ok"):
                    raise web.HTTPNotFound(text="Файл недоступен")
            elif action == "person_media_unlink":
                result = await asyncio.to_thread(core.unlink_person_media, cid, int(args["person_id"]), int(args["file_id"]))
                if not result.get("ok"):
                    raise web.HTTPNotFound(text="Связь не найдена")
            elif action == "person_media_link":
                result = await asyncio.to_thread(core.link_person_media, cid, int(args["person_id"]), int(args["file_id"]), "photo")
                if not result.get("ok"):
                    raise web.HTTPNotFound(text="Фото недоступно")
            elif action == "person_media_profile":
                result = await asyncio.to_thread(core.set_person_avatar, cid, int(args["person_id"]), int(args["file_id"]))
                if not result.get("ok"):
                    raise web.HTTPNotFound(text="Фото недоступно")
            elif action == "download_opened":
                source = str(args.get("kind") or "")
                if source not in {"file", "artifact"}:
                    raise ValueError("Некорректный файл")
                diagnostic("artifact_download_external_open", source=source)
                result = {"ok": True}
            elif action == "chat":
                text = str(args.get("text", "")).strip()
                if not text or len(text) > 12000:
                    raise ValueError("Напиши сообщение длиной до 12 000 символов")
                async with locks.setdefault(cid, asyncio.Lock()):
                    result = {"answer": await asyncio.to_thread(core.ask, cid, text)}
            elif action == "mode":
                if args.get("mode") not in {"text", "voice", "voice_and_text"}:
                    raise ValueError("Неизвестный режим")
                await asyncio.to_thread(core.set_mode, cid, args["mode"])
                result = {"ok": True}
            elif action == "voice_preferences":
                # ``gender`` is the only user-selectable voice identity.  It
                # resolves to the current admin male/female slot at request
                # time, so an admin voice change applies live to all users.
                result = await asyncio.to_thread(core.set_voice_preferences, cid, args.get("gender", args.get("voice")))
                if not result.get("ok"):
                    raise ValueError("Некорректные настройки голоса")
            elif action == "person_avatar_remove":
                result = await asyncio.to_thread(core.set_person_avatar, cid, int(args["person_id"]), None)
                if not result.get("ok"):
                    raise ValueError("Человек не найден")
            elif action in {"set_experimental_realtime", "set_experimental_wake"}:
                if cid not in getattr(core, "ADMIN_CHAT_IDS", set()):
                    raise web.HTTPForbidden(text="Недостаточно прав")
                if type(args.get("enabled")) is not bool:
                    raise ValueError("Некорректный режим Beta")
                key = "miniapp_realtime_beta" if action == "set_experimental_realtime" else "miniapp_wake_enabled"
                core.set_app_setting(f"{key}:{cid}", "1" if args["enabled"] else "0")
                result = {"enabled": args["enabled"]}
            elif action in {"admin_runtime_config_set", "admin_runtime_config_reset"}:
                if cid not in getattr(core, "ADMIN_CHAT_IDS", set()):
                    raise web.HTTPForbidden(text="Недостаточно прав")
                field = args.get("field")
                if not isinstance(field, str) or len(field) > 80:
                    raise ValueError("Некорректная настройка")
                if action == "admin_runtime_config_set":
                    if "value" not in args:
                        raise ValueError("Некорректное значение")
                    result = await asyncio.to_thread(core.set_admin_runtime_config, cid, field, args["value"])
                else:
                    result = await asyncio.to_thread(core.reset_admin_runtime_config, cid, field)
            elif action == "conversation_job":
                job_id = args.get("id", "")
                try:
                    uuid.UUID(str(job_id))
                except (ValueError, TypeError, AttributeError):
                    raise ValueError("Некорректный запрос")
                result = await asyncio.to_thread(job_status, str(job_id), cid)
            elif action == "task_toggle":
                result = await asyncio.to_thread(core.toggle_task_status, cid, int(args["id"]))
            elif action == "clear_history":
                await asyncio.to_thread(core.clear_history, cid)
                result = {"ok": True}
            elif action == "reminder_done":
                reminder_id = int(args["id"])
                lock_factory = getattr(core, "reminder_delivery_lock", None)
                if callable(lock_factory):
                    async with lock_factory(reminder_id):
                        active_message_id = await asyncio.to_thread(acknowledge_reminder_for_owner, cid, reminder_id)
                else:
                    active_message_id = await asyncio.to_thread(acknowledge_reminder_for_owner, cid, reminder_id)
                if active_message_id:
                    bot = getattr(app.get("telegram_app"), "bot", None)
                    if bot:
                        try:
                            await bot.delete_message(chat_id=cid, message_id=active_message_id)
                        except Exception as error:
                            diagnostic("reminder_delete_failed", source="miniapp_ack", error_class=type(error).__name__)
                result = {"ok": True}
            elif action in {"add_task", "update_task", "delete_task", "save_note", "update_note", "delete_note", "set_reminder", "update_reminder", "delete_reminder",
                            "add_expense", "add_income", "update_expense", "delete_expense", "person_upsert", "update_person", "delete_person",
                            "save_behavior_rule", "update_behavior_rule", "delete_behavior_rule",
                            "set_timezone", "set_briefing_preferences"}:
                result = await asyncio.to_thread(core.execute_tool, cid, action, args)
                if isinstance(result, dict) and result.get("ok") is False:
                    raise ValueError("Не удалось сохранить изменение. Проверь поля.")
            else:
                raise ValueError("Неизвестное действие")
            duration_ms = (time.perf_counter() - started) * 1000
            headers = {"Cache-Control": "no-store", "Server-Timing": f"ui_action;dur={duration_ms:.1f}"}
            if action == "state":
                serialize_started = time.perf_counter()
                state_bytes = len(json.dumps({"ok": True, "data": result}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                serialize_ms = (time.perf_counter() - serialize_started) * 1000
                headers["X-Noema-State-Bytes"] = str(state_bytes)
                core.LOGGER.info("miniapp_state bytes=%s duration_ms=%.1f", state_bytes, duration_ms)
                core.LOGGER.warning("miniapp_trace stage=STATE_OK build=%s duration_ms=%s",
                                    APP_BUILD_ID, round(duration_ms))
                diagnostic("miniapp_trace", stage="STATE_OK", build=APP_BUILD_ID, duration_ms=round(duration_ms))
                diagnostic("miniapp_state_request_timing", auth_ms=state_auth_ms, total_ms=duration_ms,
                           serialize_ms=serialize_ms)
            return web.json_response(
                {"ok": True, "data": result},
                headers=headers,
            )
        except web.HTTPException as error:
            if is_state_request and error.status != 401:
                core.LOGGER.warning("miniapp_trace stage=STATE_FAIL build=%s error_class=%s",
                                    APP_BUILD_ID, type(error).__name__)
                diagnostic("miniapp_trace", stage="STATE_FAIL", build=APP_BUILD_ID, error_class=type(error).__name__)
            log_failure(error.status, type(error).__name__)
            raise
        except (ValueError, TypeError, KeyError) as error:
            if is_state_request:
                core.LOGGER.warning("miniapp_trace stage=STATE_FAIL build=%s error_class=%s",
                                    APP_BUILD_ID, type(error).__name__)
                diagnostic("miniapp_trace", stage="STATE_FAIL", build=APP_BUILD_ID, error_class=type(error).__name__)
            log_failure(400, type(error).__name__)
            return web.json_response({"ok": False, "error": "Проверь введённые данные."}, status=400)
        except Exception as error:
            if is_state_request:
                core.LOGGER.warning("miniapp_trace stage=STATE_FAIL build=%s error_class=%s",
                                    APP_BUILD_ID, type(error).__name__)
                diagnostic("miniapp_trace", stage="STATE_FAIL", build=APP_BUILD_ID, error_class=type(error).__name__)
            log_failure(503, type(error).__name__)
            return web.json_response({"ok": False, "error": "Не удалось выполнить запрос. Попробуй ещё раз."}, status=503)

    def state(cid, args):
        state_started = time.perf_counter()
        timings = {}
        day = str(args.get("day") or datetime.now(core.timezone_for(cid)).date().isoformat())
        datetime.strptime(day, "%Y-%m-%d")
        started = time.perf_counter()
        with core.conn() as c:
            task_rows = [dict(r) for r in c.execute("SELECT id,text,due_date,priority,status,completed_at FROM tasks WHERE chat_id=? ORDER BY status,due_date,id DESC LIMIT 200", (cid,))]
            reminders = [dict(r) for r in c.execute("SELECT id,text,remind_at_utc,acknowledged,sent FROM reminders WHERE chat_id=? ORDER BY remind_at_utc DESC LIMIT 200", (cid,))]
            cfg = c.execute("SELECT enabled,time,city,topics FROM briefings WHERE chat_id=?", (cid,)).fetchone()
        timings["tasks_ms"] = (time.perf_counter() - started) * 1000
        timings["reminders_ms"] = timings["tasks_ms"]
        selected_day = datetime.strptime(day, "%Y-%m-%d").date()
        local_today = datetime.now(core.timezone_for(cid)).date()

        def completed_on_selected(row):
            try:
                return datetime.fromisoformat(str(row.get("completed_at") or "")).astimezone(core.timezone_for(cid)).date() == selected_day
            except ValueError:
                return False

        tasks = [row for row in task_rows if (
            row["status"] == "open" if selected_day == local_today
            else str(row.get("due_date") or "")[:10] == day
        ) or (row["status"] == "done" and completed_on_selected(row))]
        started = time.perf_counter()
        files = core.get_files(cid, limit=100)["files"]
        timings["files_ms"] = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        with core.conn() as c:
            relations = {row["file_id"]: dict(row) for row in c.execute(
                "SELECT kf.file_id,ki.project_id,ki.tags_json,ki.entities_json,ki.urls_json,ki.source_message_id "
                "FROM knowledge_files kf JOIN knowledge_items ki ON ki.id=kf.knowledge_id WHERE ki.chat_id=? ORDER BY ki.id DESC", (cid,))}
            person_media = {}
            for row in c.execute("""SELECT pm.file_id,pm.person_id,pm.relation_type,pm.is_current,p.name
                                  FROM person_media pm JOIN people p ON p.id=pm.person_id
                                  WHERE pm.chat_id=? ORDER BY pm.is_current DESC,pm.created_at DESC""", (cid,)):
                person_media.setdefault(row["file_id"], []).append({
                    "person_id": row["person_id"], "name": row["name"],
                    "relation_type": row["relation_type"], "is_current": bool(row["is_current"]),
                })
        timings["knowledge_ms"] = (time.perf_counter() - started) * 1000
        for item in files:
            local_path = item.pop("local_path", None)
            relation = relations.get(item["id"], {})
            item["project"] = relation.get("project_id") or ""
            for source, target in (("tags_json", "tags"), ("entities_json", "people"), ("urls_json", "urls")):
                try:
                    value = json.loads(relation.get(source) or "[]")
                except (TypeError, ValueError):
                    value = []
                item[target] = value if isinstance(value, list) else []
            item["source"] = "Telegram" if relation.get("source_message_id") else "Mini App"
            item["person_media"] = person_media.get(item["id"], [])
            if str(item.get("mime_type") or "").startswith("image/") and local_path and Path(local_path).is_file():
                try:
                    item["thumbnail_version"] = thumbnail_version(local_path)
                except OSError:
                    item["thumbnail_version"] = ""
        beta_available = cid in getattr(core, "ADMIN_CHAT_IDS", set())
        realtime_beta = wake_enabled = False
        if beta_available and callable(getattr(core, "app_setting", None)):
            realtime_beta = core.app_setting(f"miniapp_realtime_beta:{cid}", "0") == "1"
            wake_enabled = core.app_setting(f"miniapp_wake_enabled:{cid}", "0") == "1"
        admin_runtime_config = None
        if beta_available and callable(getattr(core, "runtime_config_snapshot", None)):
            admin_runtime_config = core.runtime_config_snapshot()
        voice_runtime = {}
        if callable(getattr(core, "runtime_config_values", None)):
            runtime = core.runtime_config_values()
            voice_runtime = {key: runtime[key] for key in ("tts_provider", "tts_fallback_provider", "tts_voice", "tts_male_voice", "tts_female_voice")}
            resolver = getattr(core, "server_tts_provider", None)
            voice_runtime["server_tts_provider"] = resolver(runtime) if callable(resolver) else "edge"
        effective_ai = None
        if callable(getattr(core, "effective_user_ai_config", None)):
            effective_ai = core.effective_user_ai_config(cid)
        voice_preferences = core.get_voice_preferences(cid) if callable(getattr(core, "get_voice_preferences", None)) else {
            "voice": voice_runtime.get("tts_voice", "edge"), "speed": 1.0, "pitch": 1.0, "volume": 1.0,
            "engine": voice_runtime.get("tts_provider", "edge"), "supports_pitch": False, "supports_volume": False,
        }
        started = time.perf_counter()
        plan = core.get_plan_for_date(cid, day)
        notes = core.get_notes(cid, 50)["notes"]
        timings["notes_ms"] = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        people = core.get_people(cid)["people"]
        timings["people_ms"] = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        expenses = core.get_expenses(cid)["items"]
        history = core.history(cid, 50)
        rules = core.behavior_rules_for(cid)
        timings["settings_ms"] = (time.perf_counter() - started) * 1000
        result = {"day": day, "plan": plan, "tasks": tasks, "reminders": reminders,
                "notes": notes, "people": people, "expenses": expenses, "files": files,
                "history": history, "rules": rules,
                "settings": {"timezone": core.timezone_name_for(cid), "mode": core.get_mode(cid),
                             "home_widgets": widgets_for(cid),
                             "is_admin": beta_available,
                             "experimental_realtime": realtime_beta,
                             "experimental_realtime_available": beta_available,
                             "experimental_wake_enabled": wake_enabled,
                             "admin_runtime_config": admin_runtime_config,
                             "effective_ai": effective_ai,
                             "voice_runtime": voice_runtime,
                             "voice_preferences": voice_preferences,
                              "telemetry_enabled": bool(getattr(core, "TELEMETRY_ENABLED", False)),
                              "briefing": dict(cfg) if cfg else {"enabled": False, "time": "08:30", "topics": "главные новости мира", "city": ""}}}
        timings["serialize_ms"] = (time.perf_counter() - started) * 1000
        timings["total_ms"] = (time.perf_counter() - state_started) * 1000
        diagnostic("miniapp_state_timing", **timings)
        return result

    async def voice(request):
        form = await request.post()
        user = core.valid_webapp_user(form.get("init_data"))
        if not user or not isinstance(user.get("id"), int):
            raise web.HTTPUnauthorized()
        await register_signed_user(user)
        upload = form.get("audio")
        if not getattr(upload, "file", None):
            raise web.HTTPBadRequest()
        suffix = ".mp4" if "mp4" in str(upload.content_type) else ".webm"
        fd, name = tempfile.mkstemp(suffix=suffix)
        try:
            with os.fdopen(fd, "wb") as output:
                content = upload.file.read(20 * 1024 * 1024 + 1)
                if len(content) > 20 * 1024 * 1024:
                    raise web.HTTPRequestEntityTooLarge(max_size=20 * 1024 * 1024, actual_size=len(content))
                output.write(content)
            cid = user["id"]
            async with locks.setdefault(cid, asyncio.Lock()):
                text = await asyncio.to_thread(core.transcribe, cid, Path(name))
                answer = await asyncio.to_thread(core.ask, cid, text)
            return web.json_response({"ok": True, "data": {"answer": answer}}, headers={"Cache-Control": "no-store"})
        except RuntimeError as exc:
            code = str(exc)
            message = "Речь не распознана. Попробуй ещё раз." if code == "STT_EMPTY" else "Распознавание временно недоступно."
            return web.json_response({"ok": False, "error": message, "code": code}, status=422 if code == "STT_EMPTY" else 503)
        finally:
            Path(name).unlink(missing_ok=True)

    async def external_download(request):
        item = take_download_ticket(request.match_info.get("ticket", ""))
        if not item:
            diagnostic("artifact_download_error", result="expired")
            raise web.HTTPNotFound(text="Ссылка недоступна")
        suffix = Path(item["filename"]).suffix.lower().lstrip(".") or "bin"
        disposition = f"attachment; filename=file.{suffix}; filename*=UTF-8''{url_quote(item['filename'])}"
        return web.FileResponse(item["path"], headers={"Cache-Control": "no-store", "Content-Disposition": disposition,
                                                         "X-Content-Type-Options": "nosniff", "Content-Type": item["mime_type"]})

    async def voice_transcribe(request):
        form = await request.post()
        user = core.valid_webapp_user(form.get("init_data"))
        if not user or not isinstance(user.get("id"), int):
            raise web.HTTPUnauthorized()
        await register_signed_user(user)
        upload = form.get("audio")
        if not getattr(upload, "file", None):
            raise web.HTTPBadRequest()
        suffix = ".mp4" if "mp4" in str(upload.content_type) else ".webm"
        fd, name = tempfile.mkstemp(suffix=suffix)
        try:
            with os.fdopen(fd, "wb") as output:
                content = upload.file.read(20 * 1024 * 1024 + 1)
                if len(content) > 20 * 1024 * 1024:
                    raise web.HTTPRequestEntityTooLarge(max_size=20 * 1024 * 1024, actual_size=len(content))
                output.write(content)
            text = await asyncio.to_thread(core.transcribe, user["id"], Path(name))
            return web.json_response({"ok": True, "data": {"text": text}}, headers={"Cache-Control": "no-store"})
        except RuntimeError as exc:
            code = str(exc)
            message = "Речь не распознана. Попробуй ещё раз." if code == "STT_EMPTY" else "Распознавание временно недоступно."
            return web.json_response({"ok": False, "error": message, "code": code}, status=422 if code == "STT_EMPTY" else 503)
        finally:
            Path(name).unlink(missing_ok=True)

    async def speech(request):
        try:
            payload = await request.json()
        except (json.JSONDecodeError, TypeError):
            raise web.HTTPBadRequest()
        user = core.valid_webapp_user(payload.get("init_data")) if isinstance(payload, dict) else None
        if not user or not isinstance(user.get("id"), int):
            raise web.HTTPUnauthorized()
        await register_signed_user(user)
        text = str(payload.get("text", "")).strip()
        if not text or len(text) > 2000:
            raise web.HTTPBadRequest(text="Некорректный текст")
        preferences = core.get_voice_preferences(user["id"]) if callable(getattr(core, "get_voice_preferences", None)) else None
        requested_preferences = payload.get("preferences")
        if isinstance(requested_preferences, dict) and callable(getattr(core, "normalize_voice_preferences", None)):
            locked = core.normalize_voice_preferences(requested_preferences.get("gender", requested_preferences.get("voice")), requested_preferences.get("speed", 1),
                                                      requested_preferences.get("pitch", 1), requested_preferences.get("volume", 1))
            if locked is None:
                raise web.HTTPBadRequest(text="Некорректные настройки голоса")
            preferences = {**(preferences or {}), **locked}
        path = await core.make_voice(text, user["id"], preferences)
        try:
            body = await asyncio.to_thread(path.read_bytes)
            # These are server-configured route labels, never user data or secrets.
            # They let one client response lock one stable voice without exposing
            # the underlying provider configuration.
            runtime = core.runtime_config_values() if callable(getattr(core, "runtime_config_values", None)) else {}
            voice_name = "".join(char for char in str((preferences or {}).get("voice") or runtime.get("tts_voice") or getattr(core, "VOICE", "edge") or "edge") if char.isprintable() and char not in "\r\n")[:120] or "edge"
            resolver = getattr(core, "server_tts_provider", None)
            engine = resolver(runtime) if callable(resolver) else "edge"
            return web.Response(body=body, content_type="audio/mpeg", headers={
                "Cache-Control": "no-store",
                "X-Noema-TTS-Engine": engine,
                "X-Noema-TTS-Voice": voice_name,
            })
        finally:
            Path(path).unlink(missing_ok=True)

    async def person_avatar(request):
        reader = await request.multipart()
        init_data = ""
        person_id = None
        upload = None
        filename = "avatar.jpg"
        mime_type = ""
        async for part in reader:
            if part.name == "init_data":
                init_data = await part.text()
            elif part.name == "person_id":
                person_id = int(await part.text())
            elif part.name == "avatar":
                filename = Path(part.filename or filename).name[:180]
                mime_type = str(part.headers.get("Content-Type") or "").lower()
                if not mime_type.startswith("image/"):
                    raise web.HTTPBadRequest(text="Нужен файл изображения")
                suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(mime_type)
                if not suffix:
                    raise web.HTTPBadRequest(text="Формат изображения не поддерживается")
                folder = Path(core.STORAGE_ROOT) / "people"
                await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
                upload = folder / f"{uuid.uuid4().hex}{suffix}"
                size = 0
                with upload.open("wb") as target:
                    while True:
                        chunk = await part.read_chunk(size=256 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > 8 * 1024 * 1024:
                            target.close()
                            upload.unlink(missing_ok=True)
                            raise web.HTTPRequestEntityTooLarge(max_size=8 * 1024 * 1024, actual_size=size)
                        await asyncio.to_thread(target.write, chunk)
        user = core.valid_webapp_user(init_data)
        if not user or not isinstance(user.get("id"), int):
            if upload:
                upload.unlink(missing_ok=True)
            raise web.HTTPUnauthorized()
        await register_signed_user(user)
        if person_id is None or upload is None:
            if upload:
                upload.unlink(missing_ok=True)
            raise web.HTTPBadRequest(text="Не выбран человек или файл")
        saved = await asyncio.to_thread(core.save_image_to_db, user["id"], filename, mime_type, str(upload), "person_avatar", "Фото профиля")
        linked = await asyncio.to_thread(core.set_person_avatar, user["id"], person_id, saved["id"])
        if not linked.get("ok"):
            upload.unlink(missing_ok=True)
            raise web.HTTPNotFound(text="Человек не найден")
        return web.json_response({"ok": True, "data": linked}, headers={"Cache-Control": "no-store"})

    async def chat_stream(request):
        payload = await request.json()
        user = core.valid_webapp_user(payload.get("init_data"))
        if not user or not isinstance(user.get("id"), int):
            raise web.HTTPUnauthorized(text="Открой приложение через Telegram.")
        await register_signed_user(user)
        text = str(payload.get("text", "")).strip()
        if not text or len(text) > 12000:
            raise web.HTTPBadRequest(text="Некорректное сообщение")
        try:
            semantic_request_id = miniapp_semantic_request_id(user["id"], payload.get("request_id"))
        except ValueError:
            raise web.HTTPBadRequest(text="Некорректный идентификатор запроса") from None
        cid, job_id = user["id"], str(uuid.uuid4())
        response = web.StreamResponse(status=200, headers={"Content-Type": "application/x-ndjson; charset=utf-8", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        await response.prepare(request)
        queue, loop, cancelled = asyncio.Queue(), asyncio.get_running_loop(), threading.Event()
        subscribed = threading.Event()
        subscribed.set()
        persist_job(job_id, cid, "running")

        def miniapp_is_open():
            transport = request.transport
            return subscribed.is_set() and transport is not None and not transport.is_closing()

        def produce():
            completed = False
            notify_after_disconnect = False
            try:
                with job_locks.setdefault(cid, threading.Lock()):
                    stream = core.stream_agent_response
                    # Canonical legacy shape remains: core.stream_agent_response(cid, text, cancelled)
                    # Older test/dynamic adapters expose only that three-argument contract.
                    if "request_id" in inspect.signature(stream).parameters:
                        events = stream(cid, text, cancelled, request_id=semantic_request_id, shadow_loop=loop)
                    else:
                        events = stream(cid, text, cancelled)
                    for event in events:
                        if subscribed.is_set():
                            loop.call_soon_threadsafe(queue.put_nowait, event)
                        if event.get("type") == "done":
                            persist_job(job_id, cid, "done")
                            completed = True
                            notify_after_disconnect = not miniapp_is_open()
                        elif event.get("type") == "cancelled":
                            persist_job(job_id, cid, "error", "CANCELLED")
                            completed = True
            except Exception as exc:
                core.LOGGER.exception("Mini App stream failed for chat %s", cid)
                persist_job(job_id, cid, "error", type(exc).__name__)
                completed = True
                if subscribed.is_set():
                    loop.call_soon_threadsafe(queue.put_nowait, {"type": "error", "error": str(exc)})
            finally:
                # A well-behaved canonical stream emits ``done``.  Keep the
                # durable job from being stranded in ``running`` if a legacy
                # stream returns normally without that terminal marker.
                if not completed:
                    persist_job(job_id, cid, "done")
                    notify_after_disconnect = not miniapp_is_open()
                if notify_after_disconnect:
                    loop.call_soon_threadsafe(lambda: asyncio.create_task(notify_completion(job_id, cid)))
                if subscribed.is_set():
                    loop.call_soon_threadsafe(queue.put_nowait, None)

        threading.Thread(target=produce, name=f"miniapp-job-{job_id[:8]}", daemon=True).start()
        try:
            await response.write((json.dumps({"type": "job", "job_id": job_id}) + "\n").encode("utf-8"))
            next_watchdog_at = time.monotonic() + 8
            visible_started = False
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=max(.1, next_watchdog_at - time.monotonic()))
                except asyncio.TimeoutError:
                    # A watchdog repeats only the current truthful phase. Once
                    # visible output starts it must never restore “Думаю…”.
                    heartbeat = {"type": "state", "state": "STREAMING"} if visible_started else {"type": "state", "state": "REQUESTING", "text": "Думаю…"}
                    await response.write(json.dumps(heartbeat, ensure_ascii=False).encode("utf-8") + b"\n")
                    next_watchdog_at = time.monotonic() + 8
                    continue
                if event is None:
                    break
                if event.get("type") == "delta" and event.get("text"):
                    visible_started = True
                await response.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
                if event.get("type") == "done":
                    # Numeric aggregate only: the final text itself is never
                    # retained by telemetry.
                    core.record_runtime_metric("miniapp_visible_chars", len(str(event.get("text") or "")))
        except (ConnectionResetError, asyncio.CancelledError):
            # The worker deliberately keeps running: its final answer is added by
            # the canonical agent pipeline even if this screen has gone away.
            subscribed.clear()
            with contextlib.suppress(ValueError):
                if job_status(job_id, cid).get("status") == "done":
                    await notify_completion(job_id, cid)
        with contextlib.suppress(ConnectionResetError, asyncio.CancelledError):
            await response.write_eof()
        return response

    async def realtime_token(request):
        try:
            payload = await request.json()
        except (json.JSONDecodeError, TypeError):
            raise web.HTTPBadRequest(text="Некорректный запрос")
        user = core.valid_webapp_user(payload.get("init_data")) if isinstance(payload, dict) else None
        if not user or not isinstance(user.get("id"), int):
            raise web.HTTPUnauthorized(text="Открой приложение через Telegram.")
        await register_signed_user(user)
        if user["id"] not in getattr(core, "ADMIN_CHAT_IDS", set()):
            raise web.HTTPForbidden(text="Недостаточно прав")
        try:
            session = await asyncio.to_thread(core.mint_mistral_realtime_session)
        except RuntimeError as exc:
            code = str(exc)
            status = 503 if code in {"MISTRAL_NOT_CONFIGURED", "MISTRAL_SESSION_ERROR"} else 500
            return web.json_response({"ok": False, "code": code, "error": "Realtime-распознавание временно недоступно."}, status=status)
        # Deliberately return only Mistral's scoped rt_* secret, never the server API key.
        return web.json_response({"ok": True, "data": session}, headers={"Cache-Control": "no-store"})

    app.router.add_post("/api/v1/miniapp/voice", voice)
    app.router.add_post("/api/v1/miniapp/voice/transcribe", voice_transcribe)
    app.router.add_post("/api/v1/miniapp/speech", speech)
    app.router.add_post("/api/v1/miniapp/person-avatar", person_avatar)
    app.router.add_post("/api/v1/miniapp/chat-stream", chat_stream)
    app.router.add_post("/api/v1/miniapp/voice/realtime-token", realtime_token)
    app.router.add_get("/app", index)
    app.router.add_get("/app/", index)
    app.router.add_post("/api/v1/miniapp/boot-telemetry", boot_telemetry)
    app.router.add_get("/api/v1/miniapp/download/{ticket}", external_download)
    app.router.add_get("/app/assets/{filename:.*}", asset)
    app.router.add_post("/api/v1/miniapp", api)
