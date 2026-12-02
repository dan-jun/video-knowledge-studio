from __future__ import annotations

import argparse
import gzip
import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .ai import TutorService
from .auth import Auth
from .config import Settings, load_settings
from .courses import CourseStore, safe_child
from .deep_notes import DeepNoteError, DeepNoteService, DeepNoteUnavailable
from .production import NotFound, ProductionError, ProductionService
from .state import StateStore
from .workflows import WorkflowService


_CACHE_LOCK = threading.RLock()
_STATIC_GZIP_CACHE: dict[tuple[str, int, int, int], bytes] = {}
_COURSE_GRAPH_CACHE: dict[str, tuple[tuple[int, int], bytes, bytes]] = {}
_CACHE_LIMIT = 32
_GRAPH_CACHE_LIMIT = 4


def _cache_set(cache, key, value, limit: int = _CACHE_LIMIT):
    with _CACHE_LOCK:
        if key not in cache and len(cache) >= limit:
            cache.pop(next(iter(cache)))
        cache[key] = value


def _gzip_file_cached(path: Path, stat: os.stat_result, level: int = 6) -> bytes:
    key = (str(path), stat.st_mtime_ns, stat.st_size, level)
    with _CACHE_LOCK:
        cached = _STATIC_GZIP_CACHE.get(key)
        if cached is None:
            cached = gzip.compress(path.read_bytes(), compresslevel=level, mtime=0)
            _cache_set(_STATIC_GZIP_CACHE, key, cached)
        return cached


def _course_graph_payload(
    path: Path,
    stat: os.stat_result | None = None,
) -> tuple[bytes, bytes]:
    stat = stat or path.stat()
    key = str(path)
    stamp = (stat.st_mtime_ns, stat.st_size)
    with _CACHE_LOCK:
        cached = _COURSE_GRAPH_CACHE.get(key)
        if cached and cached[0] == stamp:
            return cached[1], cached[2]
        try:
            graph = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            graph = None
        raw = json.dumps(
            {"ok": True, "graph": graph},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        compressed = gzip.compress(raw, compresslevel=5, mtime=0)
        _cache_set(
            _COURSE_GRAPH_CACHE,
            key,
            (stamp, raw, compressed),
            limit=_GRAPH_CACHE_LIMIT,
        )
        return raw, compressed


def warm_course_graph_cache(data_dir: Path) -> int:
    graph_dir = data_dir / "cache" / "deep_notes"
    if not graph_dir.is_dir():
        return 0
    warmed = 0
    for path in graph_dir.glob("*-course-graph.json"):
        try:
            _course_graph_payload(path)
            warmed += 1
        except OSError:
            continue
    return warmed


class Runtime:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.courses = CourseStore(settings.packs_dir)
        self.state = StateStore(settings.data_dir)
        self.auth = Auth(settings.password, settings.session_secret)
        self.tutor = TutorService(settings)
        self.deep_notes = DeepNoteService(settings)
        self.production = ProductionService(settings.root, settings.data_dir)
        self.workflows = WorkflowService(self.production, settings.data_dir)
        self.jobs: dict[str, dict[str, Any]] = {}
        self.jobs_lock = threading.Lock()
        self.cache = settings.data_dir / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.ffmpeg = os.environ.get("VKS_FFMPEG") or shutil.which("ffmpeg") or ""

    def create_job(self, packet: dict[str, Any], image_path: Path | None) -> str:
        jid = uuid.uuid4().hex[:12]
        with self.jobs_lock:
            self.jobs[jid] = {
                "id": jid,
                "status": "running",
                "started": time.time(),
                "result": None,
                "error": None,
            }
            if len(self.jobs) > 120:
                old = sorted(self.jobs.values(), key=lambda x: x["started"])[:20]
                for row in old:
                    self.jobs.pop(row["id"], None)

        def work():
            try:
                result = self.tutor.answer(packet, image_path)
                self.jobs[jid]["result"] = result
                self.jobs[jid]["status"] = "done"
            except subprocess.TimeoutExpired:
                self.jobs[jid]["status"] = "failed"
                self.jobs[jid]["error"] = "AI request timed out"
            except Exception as exc:
                self.jobs[jid]["status"] = "failed"
                self.jobs[jid]["error"] = str(exc)[:1500]
            finally:
                self.jobs[jid]["ended"] = time.time()

        threading.Thread(target=work, daemon=True).start()
        return jid

    def job(self, jid: str) -> dict[str, Any] | None:
        with self.jobs_lock:
            row = self.jobs.get(jid)
            return dict(row) if row else None

    def frame(self, episode_id: str, at: float) -> Path | None:
        ep = self.courses.get(episode_id)
        if not ep or not self.ffmpeg:
            return None
        safe_id = re.sub(r"[^0-9A-Za-z_-]+", "-", episode_id)
        out = self.cache / f"{safe_id}_{int(max(0, at) * 10):07d}.jpg"
        if out.is_file() and out.stat().st_size > 1000:
            return out
        proc = subprocess.run(
            [self.ffmpeg, "-y", "-v", "error", "-ss", str(max(0, at)),
             "-i", str(ep["videoPath"]), "-frames:v", "1", "-vf", "scale=960:-1", str(out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return out if proc.returncode == 0 and out.is_file() else None

    def nearest_frame(self, episode_id: str, at: float) -> tuple[Path | None, float]:
        ep = self.courses.get(episode_id)
        if not ep:
            return None, at
        candidates = []
        for visual in ep["knowledge"].get("visuals", []):
            if not isinstance(visual, dict):
                continue
            t = visual.get("start", visual.get("at"))
            try:
                t = float(t)
            except (TypeError, ValueError):
                t = at
            if visual.get("file"):
                try:
                    path = safe_child(ep["packDir"], str(visual["file"]))
                    if path.is_file():
                        candidates.append((abs(t - at), path, t))
                except ValueError:
                    pass
        if candidates:
            candidates.sort(key=lambda x: x[0])
            _, path, t = candidates[0]
            return path, t
        path = self.frame(episode_id, at)
        return path, at


RUNTIME: Runtime


class Handler(BaseHTTPRequestHandler):
    server_version = "VideoKnowledgeStudio/0.2.8"

    # Path -> verbs. Kept next to the handler so the 405 `Allow` header and the
    # cross-method fallbacks below describe the same routing table that
    # `api/openapi.yaml` publishes; contract tests compare the two.
    GET_PATHS = frozenset({
        "/api/projects",
        "/api/ai/status",
        "/api/ai/job",
        "/api/production/modes",
        "/api/production/projects",
        "/api/production/project",
        "/api/production/template",
        "/api/production/job",
        "/api/workflows",
        "/api/workflows/item",
        "/api/knowledge",
        "/api/knowledge/deep",
        "/api/knowledge/course-graph",
    })
    POST_PATHS = frozenset({
        "/api/login",
        "/api/logout",
        "/api/reload",
        "/api/annotations",
        "/api/revisions",
        "/api/knowledge/deep",
    })

    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {fmt % args}", flush=True)

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _etag_matches(self, etag: str) -> bool:
        header = self.headers.get("If-None-Match") or ""
        expected = etag.removeprefix("W/")
        return any(
            item.strip() == "*" or item.strip().removeprefix("W/") == expected
            for item in header.split(",")
            if item.strip()
        )

    def _send_not_modified(self, etag: str, cache_control: str):
        self.send_response(304)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Vary", "Accept-Encoding")
        self.end_headers()

    def _send_json(
        self,
        obj,
        status=200,
        cookie: str | None = None,
        etag: str | None = None,
        cache_control: str = "no-store",
        extra_headers: dict[str, str] | None = None,
    ):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        encoded = self._accepts_gzip() and len(raw) >= 1024
        compressed = gzip.compress(raw, compresslevel=5, mtime=0) if encoded else None
        self._send_json_bytes(
            raw,
            compressed,
            status=status,
            cookie=cookie,
            etag=etag,
            cache_control=cache_control,
            extra_headers=extra_headers,
        )

    def _send_json_bytes(
        self,
        raw: bytes,
        compressed: bytes | None,
        status=200,
        cookie: str | None = None,
        etag: str | None = None,
        cache_control: str = "no-store",
        extra_headers: dict[str, str] | None = None,
    ):
        if etag and self._etag_matches(etag):
            self._send_not_modified(etag, cache_control)
            return
        encoded = compressed is not None and self._accepts_gzip()
        body = compressed if encoded else raw
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        if encoded:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_file(
        self,
        path: Path | None,
        content_type: str | None = None,
        download=False,
        cache_versioned=False,
    ):
        if not path or not path.is_file():
            self.send_error(404)
            return
        stat = path.stat()
        size = stat.st_size
        ctype = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        base_type = ctype.split(";", 1)[0].strip().lower()
        etag = f'W/"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
        cache_control = (
            "private, max-age=31536000, immutable"
            if cache_versioned and not download
            else "private, no-cache"
        )
        if self._etag_matches(etag):
            self._send_not_modified(etag, cache_control)
            return
        start, end = 0, size - 1
        partial = False
        match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        if match and ctype.startswith("video/"):
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else size - 1
            end = min(end, size - 1)
            partial = True
        compressible = (
            not partial and
            (
                base_type.startswith("text/") or
                base_type in {
                    "application/javascript",
                    "application/json",
                    "application/xml",
                    "image/svg+xml",
                }
            )
        )
        payload = None
        if compressible and self._accepts_gzip() and size >= 1024:
            payload = _gzip_file_cached(path, stat, level=6)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload) if payload is not None else end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", cache_control)
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", self.date_time_string(stat.st_mtime))
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if payload is not None:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("X-Content-Type-Options", "nosniff")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        if payload is not None:
            self.wfile.write(payload)
            return
        try:
            with path.open("rb") as file:
                file.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = file.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _query(self):
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    def _token_query(self) -> str:
        return (self._query().get("t") or [""])[0]

    def _authed(self) -> bool:
        if not RUNTIME.auth.enabled:
            return True
        return RUNTIME.auth.authorized(self.headers) or RUNTIME.auth.check(self._token_query())

    def _guard(self, api=False) -> bool:
        if self._authed():
            return True
        if api:
            self._send_json({"ok": False, "error": "authentication required", "needLogin": True}, 401)
        else:
            self.send_response(302)
            self.send_header("Location", "/login.html")
            self.end_headers()
        return False

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 2 * 1024 * 1024:
                raise ValueError("request is too large")
            value = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(value, dict):
                raise ValueError("JSON object required")
            return value
        except Exception as exc:
            raise ValueError(str(exc)) from exc

    def do_POST(self):
        try:
            return self._post()
        except NotFound as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 404)
        except (ValueError, KeyError, ProductionError) as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 400)

    def _post(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/login":
            body = self._body()
            password = body.get("password")
            if "password" in body and not isinstance(password, str):
                return self._send_json({"ok": False, "error": "password must be a string"}, 400)
            if RUNTIME.auth.verify(password or ""):
                token = RUNTIME.auth.issue()
                cookie = f"vks_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
                return self._send_json({"ok": True, "token": token}, cookie=cookie)
            return self._send_json({"ok": False, "error": "密码不正确"}, 401)
        if path == "/api/logout":
            return self._send_json({"ok": True}, cookie="vks_session=; Path=/; Max-Age=0; HttpOnly")
        if not self._guard(api=True):
            return
        try:
            body = self._body()
            if path == "/api/ai/ask":
                ep = RUNTIME.courses.get(str(body.get("id") or ""))
                if not ep:
                    return self._send_json({"ok": False, "error": "episode not found"}, 404)
                at = max(0.0, min(float(ep["duration"]), float(body.get("time") or 0)))
                selected = str(body.get("selected") or "")[:4000]
                question = str(body.get("question") or "")[:1500]
                if not selected and not question:
                    return self._send_json({"ok": False, "error": "select text or ask a question"}, 400)
                lesson = ep["knowledge"]
                transcript = []
                for row in lesson.get("transcript", []):
                    if not isinstance(row, dict):
                        continue
                    start = float(row.get("start") or 0)
                    end = float(row.get("end") or start)
                    if end >= at - 150 and start <= at + 150:
                        transcript.append({
                            "time": _fmt_clock(start),
                            "text": str(row.get("text") or "")[:1200],
                        })
                image_path, image_at = RUNTIME.nearest_frame(ep["id"], at)
                packet = {
                    "action": str(body.get("action") or "explain")[:24],
                    "selectedText": selected,
                    "selectedBlockId": str(body.get("kid") or "")[:160],
                    "currentVideoTime": _fmt_clock(at),
                    "userQuestion": question,
                    "outputLanguage": "en" if body.get("language") == "en" else "zh-CN",
                    "lectureData": {
                        "title": ep["title"],
                        "chapter": ep["chapter"],
                        "thesis": lesson.get("thesis", ""),
                        "formula": lesson.get("formula", ""),
                        "trap": lesson.get("trap", ""),
                        "memoryHook": lesson.get("memoryHook", ""),
                        "core": lesson.get("core", []),
                    },
                    "transcriptContext": transcript,
                    "recentConversation": body.get("history", [])[-4:],
                    "attachedFrameTime": _fmt_clock(image_at),
                }
                job = RUNTIME.create_job(packet, image_path)
                return self._send_json({"ok": True, "job": job, "status": "running"}, 202)
            if path == "/api/knowledge/deep":
                episode = RUNTIME.courses.get(str(body.get("id") or ""))
                if not episode:
                    return self._send_json({"ok": False, "error": "episode not found"}, 404)
                try:
                    result = RUNTIME.deep_notes.start(episode, bool(body.get("force")))
                except DeepNoteUnavailable as exc:
                    return self._send_json({"ok": False, "error": str(exc)}, 503)
                except DeepNoteError as exc:
                    return self._send_json({"ok": False, "error": str(exc)}, 422)
                if result.get("note"):
                    review = RUNTIME.deep_notes.review_status(result["note"])
                    if review:
                        result["note"] = {**result["note"], "semanticReview": review}
                return self._send_json(result, 200 if result.get("cached") else 202)
            if path == "/api/annotations":
                ep = RUNTIME.courses.get(str(body.get("id") or ""))
                if not ep:
                    return self._send_json({"ok": False, "error": "episode not found"}, 404)
                state = RUNTIME.state.annotation(ep["courseId"], ep["id"], body)
                return self._send_json({"ok": True, "state": state})
            if path == "/api/revisions":
                ep = RUNTIME.courses.get(str(body.get("id") or ""))
                if not ep:
                    return self._send_json({"ok": False, "error": "episode not found"}, 404)
                state = RUNTIME.state.revision(ep["courseId"], ep["id"], body)
                return self._send_json({"ok": True, "state": state})
            if path == "/api/reload":
                RUNTIME.courses.reload()
                return self._send_json({"ok": True, "projects": len(RUNTIME.courses.episodes)})
            if path == "/api/production/create":
                row = RUNTIME.production.create(
                    str(body.get("mode") or ""),
                    str(body.get("title") or ""),
                    str(body.get("spec") or ""),
                )
                return self._send_json({"ok": True, "project": row})
            if path == "/api/production/save":
                row = RUNTIME.production.save_spec(
                    str(body.get("id") or ""),
                    body.get("spec"),
                )
                return self._send_json({"ok": True, "project": row})
            if path == "/api/production/action":
                job = RUNTIME.production.start_job(
                    str(body.get("id") or ""),
                    str(body.get("action") or ""),
                )
                return self._send_json({"ok": True, "job": job}, 202)
            if path == "/api/production/cancel":
                ok = RUNTIME.production.cancel(str(body.get("job") or ""))
                return self._send_json({"ok": ok})
            if path == "/api/workflows/create":
                return self._send_json({"ok": True, "workflow": RUNTIME.workflows.create(str(body.get("project") or ""))}, 201)
            if path == "/api/workflows/resume":
                return self._send_json({"ok": True, "workflow": RUNTIME.workflows.resume(str(body.get("id") or ""))}, 202)
            if path == "/api/workflows/cancel":
                return self._send_json({"ok": True, "workflow": RUNTIME.workflows.cancel(str(body.get("id") or ""))}, 202)
            if path == "/api/workflows/abandon":
                return self._send_json({"ok": True, "workflow": RUNTIME.workflows.abandon(str(body.get("id") or ""))})
            if path == "/api/workflows/acknowledge-stopped":
                if body.get("confirmed") is not True:
                    raise ProductionError("explicit confirmation is required")
                return self._send_json({"ok": True, "workflow": RUNTIME.workflows.acknowledge_stopped(str(body.get("id") or ""))})
            if path in self.GET_PATHS and path not in self.POST_PATHS:
                return self._not_allowed()
            return self._send_json({"ok": False, "error": "not found"}, 404)
        except (ValueError, KeyError, ProductionError) as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 400)

    @classmethod
    def allowed_methods(cls, path: str) -> str:
        """Verbs this path actually serves, for the 405 ``Allow`` header."""
        get_ok = path in cls.GET_PATHS or path.startswith("/media/")
        post_ok = path in cls.POST_PATHS
        if get_ok and post_ok:
            return "GET, POST"
        if post_ok:
            return "POST"
        if get_ok:
            return "GET"
        return "GET, POST"

    def _drain_body(self) -> None:
        """Consume an unread request body so the 405 response is not truncated.

        Answering before the client finishes writing makes the socket reset on
        some clients (curl reports "connection aborted" instead of showing the
        status). Dropping bytes off the wire first keeps the reply readable.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return
        if 0 < length <= 2 * 1024 * 1024:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _not_allowed(self):
        self._drain_body()
        path = urllib.parse.urlparse(self.path).path
        self._send_json(
            {"ok": False, "error": f"method not allowed: {self.command}"},
            405,
            extra_headers={"Allow": self.allowed_methods(path)},
        )

    def _method_not_allowed(self):
        """Answer every unsupported verb with 405 instead of http.server's 501.

        ``BaseHTTPRequestHandler`` falls back to ``501 Unsupported method`` for
        verbs it has no ``do_*`` method for. That is a server-side error for
        what is really a client mistake, and it also breaks contract tests
        that expect methods outside the published surface to be rejected with
        ``405`` plus an ``Allow`` header.
        """
        self._not_allowed()

    def __getattr__(self, name: str):
        """Reject every verb without an explicit ``do_*`` handler with 405.

        ``BaseHTTPRequestHandler`` answers ``501 Not Implemented`` for verbs it
        cannot dispatch, including non-standard ones such as ``QUERY`` or
        ``PROPFIND``. Choosing an unsupported method is a client error, so the
        handler falls back to 405 plus an ``Allow`` header instead of turning
        it into a server-side failure.
        """
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)

    def do_GET(self):
        try:
            return self._get()
        except NotFound as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 404)
        except (ValueError, KeyError, ProductionError) as exc:
            return self._send_json({"ok": False, "error": str(exc)}, 400)

    def _get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = self._query()

        if path == "/login.html":
            return self._send_file(RUNTIME.settings.web_dir / "login.html", "text/html; charset=utf-8")
        if path in {"/app.css", "/app.js", "/knowledge.css", "/knowledge.js", "/knowledge_plugin.js", "/star_map.js", "/i18n.js",
                    "/player.css", "/player.js", "/production.css", "/production.js",
                    "/favicon.svg"}:
            return self._send_file(
                RUNTIME.settings.web_dir / path.lstrip("/"),
                cache_versioned=bool(query.get("v")),
            )
        if path in {"/", "/index.html"}:
            if not self._guard():
                return
            return self._send_file(RUNTIME.settings.web_dir / "index.html", "text/html; charset=utf-8")
        if path == "/production.html":
            if not self._guard():
                return
            return self._send_file(
                RUNTIME.settings.web_dir / "production.html",
                "text/html; charset=utf-8",
            )
        if path.startswith("/media/") or path.startswith("/api/"):
            if not self._guard(api=True):
                return

        if path == "/api/projects":
            return self._send_json(RUNTIME.courses.projects())
        if path == "/api/ai/status":
            return self._send_json({"ok": True, **RUNTIME.tutor.status()})
        if path == "/api/production/modes":
            payload = RUNTIME.production.modes_payload()
            payload["templates"] = RUNTIME.production.templates()
            return self._send_json(payload)
        if path == "/api/production/template":
            return self._send_json({
                "ok": True,
                "spec": RUNTIME.production.template((query.get("name") or [""])[0]),
            })
        if path == "/api/production/projects":
            return self._send_json({
                "ok": True,
                "projects": RUNTIME.production.list_projects(),
            })
        if path == "/api/production/project":
            return self._send_json({
                "ok": True,
                "project": RUNTIME.production.project((query.get("id") or [""])[0]),
            })
        if path == "/api/production/job":
            row = RUNTIME.production.job((query.get("id") or [""])[0])
            if not row:
                return self._send_json({"ok": False, "error": "job not found"}, 404)
            return self._send_json({"ok": True, "job": row})
        if path == "/api/workflows":
            return self._send_json({"ok": True, "workflows": RUNTIME.workflows.list((query.get("project") or [""])[0])})
        if path == "/api/workflows/item":
            row = RUNTIME.workflows.get((query.get("id") or [""])[0])
            if not row:
                return self._send_json({"ok": False, "error": "workflow not found"}, 404)
            return self._send_json({"ok": True, "workflow": row})
        if path == "/api/ai/job":
            row = RUNTIME.job((query.get("id") or [""])[0])
            if not row:
                return self._send_json({"ok": False, "error": "job not found"}, 404)
            if row["status"] == "done":
                return self._send_json({"ok": True, **row})
            if row["status"] == "failed":
                return self._send_json({"ok": False, "error": row["error"], "status": "failed"}, 502)
            return self._send_json({"ok": True, "status": "running", "job": row["id"]})
        if path == "/api/knowledge":
            ep = RUNTIME.courses.get((query.get("id") or [""])[0])
            if not ep:
                return self._send_json({"ok": False, "error": "episode not found"}, 404)
            payload = RUNTIME.courses.knowledge_payload(ep["id"])
            payload["state"] = RUNTIME.state.load(ep["courseId"], ep["id"])
            payload["ai"] = RUNTIME.tutor.status()
            return self._send_json({"ok": True, **payload})
        if path == "/api/knowledge/deep":
            ep = RUNTIME.courses.get((query.get("id") or [""])[0])
            if not ep:
                return self._send_json({"ok": False, "error": "episode not found"}, 404)
            try:
                note = RUNTIME.deep_notes.cached(ep)
            except DeepNoteError as exc:
                return self._send_json({"ok": True, "note": None, "reason": str(exc)})
            if note:
                review = RUNTIME.deep_notes.review_status(note)
                if review:
                    note = {**note, "semanticReview": review}
            return self._send_json({"ok": True, "note": note})
        if path == "/api/knowledge/deep/job":
            row = RUNTIME.deep_notes.job((query.get("id") or [""])[0])
            if not row:
                return self._send_json({"ok": False, "error": "deep note job not found"}, 404)
            if row.get("note"):
                review = RUNTIME.deep_notes.review_status(row["note"])
                if review:
                    row["note"] = {**row["note"], "semanticReview": review}
            return self._send_json({"ok": True, **row})
        if path == "/api/knowledge/course-graph":
            ep = RUNTIME.courses.get((query.get("id") or [""])[0])
            if not ep:
                return self._send_json({"ok": False, "error": "episode not found"}, 404)
            graph_path = (
                RUNTIME.settings.data_dir
                / "cache"
                / "deep_notes"
                / f"{ep['courseId']}-course-graph.json"
            )
            etag = None
            cache_control = "no-store"
            try:
                stat = graph_path.stat()
                etag = f'W/"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
                cache_control = "private, no-cache"
                if self._etag_matches(etag):
                    self._send_not_modified(etag, cache_control)
                    return
                raw, compressed = _course_graph_payload(graph_path, stat)
            except OSError:
                raw = b'{"ok":true,"graph":null}'
                compressed = None
            return self._send_json_bytes(
                raw,
                compressed,
                etag=etag,
                cache_control=cache_control,
            )
        if path == "/media/video":
            ep = RUNTIME.courses.get((query.get("id") or [""])[0])
            return self._send_file(ep["videoPath"] if ep else None, "video/mp4")
        if path == "/media/production":
            project = RUNTIME.production.project((query.get("id") or [""])[0])
            video = (
                RUNTIME.production.projects
                / project["id"]
                / "build"
                / "final_hardsub.mp4"
            )
            return self._send_file(video if video.is_file() else None, "video/mp4")
        if path == "/media/frame":
            ep = RUNTIME.courses.get((query.get("id") or [""])[0])
            if not ep:
                return self._send_file(None)
            try:
                at = float((query.get("at") or ["0"])[0])
            except ValueError:
                at = 0
            return self._send_file(RUNTIME.frame(ep["id"], at))
        if path == "/media/knowledge-frame":
            episode_id = (query.get("id") or [""])[0]
            ep = RUNTIME.courses.get(episode_id)
            if not ep:
                try:
                    number = int((query.get("episode") or [""])[0])
                except ValueError:
                    number = None
                if number is not None:
                    ep = next(
                        (row for row in RUNTIME.courses.episodes.values() if row.get("number") == number),
                        None,
                    )
            if not ep:
                return self._send_file(None)
            try:
                file_path = safe_child(ep["packDir"], (query.get("file") or [""])[0])
            except ValueError:
                return self._send_file(None)
            return self._send_file(file_path)
        if path in self.POST_PATHS and path not in self.GET_PATHS:
            return self._not_allowed()
        return self._send_json({"ok": False, "error": "not found"}, 404)


def _fmt_clock(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def run(host: str | None = None, port: int | None = None):
    global RUNTIME
    settings = load_settings()
    host = host or settings.host
    port = port or settings.port
    if host not in {"127.0.0.1", "localhost", "::1"} and not settings.password:
        raise SystemExit("Remote binding requires VKS_PASSWORD. Use 127.0.0.1 for passwordless local use.")
    RUNTIME = Runtime(settings)
    warmed = warm_course_graph_cache(settings.data_dir)
    if not RUNTIME.courses.courses:
        print(f"No course packs found in {settings.packs_dir}", flush=True)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Video Knowledge Studio: http://{host}:{port}/", flush=True)
    print(f"Course packs: {len(RUNTIME.courses.courses)} | Episodes: {len(RUNTIME.courses.episodes)}", flush=True)
    if warmed:
        print(f"Course graph cache: {warmed} warmed", flush=True)
    print(f"AI provider: {RUNTIME.tutor.status()['provider']}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    run(args.host, args.port)
