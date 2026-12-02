from __future__ import annotations

import dataclasses
import gzip
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from vks import server
from vks.config import load_settings


ROOT = Path(__file__).resolve().parents[1]


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        settings = dataclasses.replace(
            load_settings(),
            packs_dir=ROOT / "packs",
            data_dir=Path(cls.temp.name),
            password="",
            session_secret="test-secret",
            ai_provider="mock",
        )
        server.RUNTIME = server.Runtime(settings)
        server._STATIC_GZIP_CACHE.clear()
        server._COURSE_GRAPH_CACHE.clear()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.temp.cleanup()

    def get_json(self, path):
        with urllib.request.urlopen(self.base + path, timeout=20) as response:
            return response.status, json.loads(response.read())

    def post_json(self, path, body):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read())

    def test_projects_and_knowledge(self):
        status, projects = self.get_json("/api/projects")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(projects), 4)
        self.assertIn("raft-e01", {row["id"] for row in projects})
        status, payload = self.get_json("/api/knowledge?id=demo-e01")
        self.assertEqual(status, 200)
        self.assertEqual(payload["episode"]["id"], "demo-e01")
        self.assertTrue(payload["episode"]["timeline"])
        status, raft = self.get_json("/api/knowledge?id=raft-e01")
        self.assertEqual(status, 200)
        self.assertIn("Raft", raft["episode"]["title"])
        self.assertTrue(raft["episode"]["terms"])

    def test_missing_production_resources_return_json_errors(self):
        for path in ("/api/production/project?id=missing", "/api/production/template?name=missing"):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(self.base + path, timeout=20)
            self.assertEqual(raised.exception.code, 404, path)
            payload = json.loads(raised.exception.read())
            self.assertFalse(payload["ok"])

        malformed = "/api/production/project?id=../escape"
        with self.assertRaises(urllib.error.HTTPError) as raised_bad:
            urllib.request.urlopen(self.base + malformed, timeout=20)
        self.assertEqual(raised_bad.exception.code, 400)
        self.assertFalse(json.loads(raised_bad.exception.read())["ok"])

    def test_malformed_json_and_unsupported_methods_return_json_errors(self):
        request = urllib.request.Request(
            self.base + "/api/login",
            data=b"\x00",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request, timeout=20)
        self.assertEqual(raised.exception.code, 400)
        self.assertFalse(json.loads(raised.exception.read())["ok"])

        # A non-string password must not be coerced into the disabled-auth path.
        array_password = urllib.request.Request(
            self.base + "/api/login",
            data=json.dumps({"password": []}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as raised_array:
            urllib.request.urlopen(array_password, timeout=20)
        self.assertEqual(raised_array.exception.code, 400)

        unsupported = urllib.request.Request(self.base + "/api/projects", method="TRACE")
        with self.assertRaises(urllib.error.HTTPError) as raised_method:
            urllib.request.urlopen(unsupported, timeout=20)
        self.assertEqual(raised_method.exception.code, 405)
        self.assertEqual(raised_method.exception.headers.get("Allow"), "GET")

        # A verb the path never serves is 405 too, not a 404 fallthrough.
        wrong_verb = urllib.request.Request(self.base + "/api/production/job?id=x", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as raised_wrong:
            urllib.request.urlopen(wrong_verb, timeout=20)
        self.assertEqual(raised_wrong.exception.code, 405)
        self.assertEqual(raised_wrong.exception.headers.get("Allow"), "GET")

        wrong_verb_post_only = urllib.request.Request(self.base + "/api/reload", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as raised_post_only:
            urllib.request.urlopen(wrong_verb_post_only, timeout=20)
        self.assertEqual(raised_post_only.exception.code, 405)
        self.assertEqual(raised_post_only.exception.headers.get("Allow"), "POST")

    def test_star_map_static_asset(self):
        request = urllib.request.Request(
            self.base + "/star_map.js?v=20261122-efficiency1",
            headers={"Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            body = gzip.decompress(response.read()).decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
            self.assertIn("immutable", response.headers.get("Cache-Control", ""))
            etag = response.headers.get("ETag")
            self.assertTrue(etag)
        self.assertIn("VKSStarMap", body)
        self.assertIn("buildLayout", body)
        conditional = urllib.request.Request(
            self.base + "/star_map.js?v=20261122-efficiency1",
            headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
        )
        with self.assertRaises(urllib.error.HTTPError) as cached:
            urllib.request.urlopen(conditional, timeout=20)
        self.assertEqual(cached.exception.code, 304)

    def test_json_compression_and_static_cache_headers(self):
        request = urllib.request.Request(
            self.base + "/api/projects",
            headers={"Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
            payload = json.loads(gzip.decompress(response.read()))
            self.assertIn("raft-e01", {row["id"] for row in payload})
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        request = urllib.request.Request(
            self.base + "/knowledge.css?v=efficiency-test",
            headers={"Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
            self.assertIn("immutable", response.headers.get("Cache-Control", ""))
            self.assertTrue(gzip.decompress(response.read()))
        request = urllib.request.Request(
            self.base + "/knowledge.css",
            headers={"Accept-Encoding": "gzip"},
        )
        with mock.patch.object(
            server.gzip,
            "compress",
            side_effect=AssertionError("cached static asset was compressed again"),
        ):
            with urllib.request.urlopen(request, timeout=20) as response:
                self.assertEqual(response.headers.get("Cache-Control"), "private, no-cache")
                self.assertTrue(gzip.decompress(response.read()))

    def test_video_range(self):
        request = urllib.request.Request(
            self.base + "/media/video?id=demo-e01",
            headers={"Range": "bytes=0-255"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read()
            self.assertEqual(response.status, 206)
            self.assertEqual(len(body), 256)
            self.assertIsNone(response.headers.get("Content-Encoding"))
            self.assertEqual(response.headers.get("Accept-Ranges"), "bytes")

    def test_mock_ai_job(self):
        status, start = self.post_json("/api/ai/ask", {
            "id": "demo-e01",
            "selected": "可信笔记需要保留证据",
            "kid": "E01:core:1",
            "action": "explain",
            "time": 12,
        })
        self.assertEqual(status, 202)
        for _ in range(20):
            _, row = self.get_json("/api/ai/job?id=" + start["job"])
            if row.get("status") == "done":
                self.assertEqual(row["result"]["provider"], "offline-demo")
                return
            time.sleep(0.05)
        self.fail("mock AI job did not finish")

    def test_deep_note_endpoints(self):
        note = {
            "schemaVersion": 1,
            "episodeId": "demo-e01",
            "centralQuestion": "为什么需要证据？",
            "bigIdea": "保留条件、机制和原文。",
            "quality": {"coverage": 1.0, "conceptCount": 5},
            "concepts": [],
        }

        class FakeDeepNotes:
            def __init__(self):
                self.note = None

            def cached(self, episode):
                return self.note

            def review_status(self, note):
                return None

            def start(self, episode, force=False):
                self.note = note
                return {"ok": True, "cached": False, "job": "deep-job-1"}

            def job(self, job_id):
                return {
                    "id": job_id,
                    "status": "done",
                    "stage": "完成",
                    "note": note,
                }

        original = server.RUNTIME.deep_notes
        fake = FakeDeepNotes()
        server.RUNTIME.deep_notes = fake
        try:
            status, empty = self.get_json("/api/knowledge/deep?id=demo-e01")
            self.assertEqual(status, 200)
            self.assertIsNone(empty["note"])
            status, started = self.post_json("/api/knowledge/deep", {"id": "demo-e01"})
            self.assertEqual(status, 202)
            self.assertEqual(started["job"], "deep-job-1")
            status, job = self.get_json("/api/knowledge/deep/job?id=deep-job-1")
            self.assertEqual(status, 200)
            self.assertEqual(job["status"], "done")
            status, cached = self.get_json("/api/knowledge/deep?id=demo-e01")
            self.assertEqual(status, 200)
            self.assertEqual(cached["note"]["episodeId"], "demo-e01")
        finally:
            server.RUNTIME.deep_notes = original

    def test_knowledge_frame_is_scoped_to_course_pack(self):
        with urllib.request.urlopen(
            self.base + "/media/knowledge-frame?id=demo-e01&file=media/poster.png",
            timeout=20,
        ) as response:
            self.assertEqual(response.status, 200)
            self.assertGreater(len(response.read()), 1000)
        with self.assertRaises(urllib.error.HTTPError) as failed:
            urllib.request.urlopen(
                self.base + "/media/knowledge-frame?id=demo-e01&file=../course.json",
                timeout=20,
            )
        self.assertEqual(failed.exception.code, 404)

    def test_course_graph_endpoint(self):
        episode = server.RUNTIME.courses.get("demo-e01")
        graph_dir = Path(self.temp.name) / "cache" / "deep_notes"
        graph_dir.mkdir(parents=True, exist_ok=True)
        graph_path = graph_dir / f"{episode['courseId']}-course-graph.json"
        graph_path.write_text(
            json.dumps({
                "schemaVersion": 1,
                "stats": {"episodes": 1, "canonicalConcepts": 1, "edges": 0},
                "chapters": [],
                "nodes": [],
                "edges": [],
                "padding": "x" * 2000,
            }),
            encoding="utf-8",
        )
        request = urllib.request.Request(
            self.base + "/api/knowledge/course-graph?id=demo-e01",
            headers={"Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
            payload = json.loads(gzip.decompress(response.read()))
            self.assertEqual(payload["graph"]["stats"]["episodes"], 1)
            etag = response.headers.get("ETag")
            self.assertTrue(etag)
        cached_request = urllib.request.Request(
            self.base + "/api/knowledge/course-graph?id=demo-e01",
            headers={"Accept-Encoding": "gzip"},
        )
        with mock.patch.object(
            server.gzip,
            "compress",
            side_effect=AssertionError("cached course graph was compressed again"),
        ):
            with urllib.request.urlopen(cached_request, timeout=20) as response:
                self.assertEqual(response.status, 200)
                payload = json.loads(gzip.decompress(response.read()))
                self.assertEqual(payload["graph"]["stats"]["episodes"], 1)
        conditional = urllib.request.Request(
            self.base + "/api/knowledge/course-graph?id=demo-e01",
            headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
        )
        with self.assertRaises(urllib.error.HTTPError) as cached:
            urllib.request.urlopen(conditional, timeout=20)
        self.assertEqual(cached.exception.code, 304)

    def test_production_modes_and_project_creation(self):
        status, payload = self.get_json("/api/production/modes")
        self.assertEqual(status, 200)
        self.assertEqual({row["id"] for row in payload["modes"]}, {"remix", "course", "scipop"})
        self.assertIn("dependencies", payload)
        status, created = self.post_json("/api/production/create", {
            "mode": "scipop", "title": "Production smoke test", "spec": "",
        })
        self.assertEqual(status, 200)
        project = created["project"]
        self.assertEqual(project["mode"], "scipop")
        self.assertTrue(project["spec"]["pages"])
        status, _ = self.get_json("/api/production/project?id=" + project["id"])
        self.assertEqual(status, 200)

    def test_workflow_http_creation_and_resume(self):
        _, created = self.post_json("/api/production/create", {"mode": "scipop", "title": "HTTP workflow", "spec": ""})
        status, result = self.post_json("/api/workflows/create", {"project": created["project"]["id"]})
        self.assertEqual(status, 201)
        workflow = result["workflow"]
        self.assertEqual(workflow["status"], "ready")
        _, fetched = self.get_json("/api/workflows/item?id=" + workflow["id"])
        self.assertEqual(fetched["workflow"]["id"], workflow["id"])
        status, started = self.post_json("/api/workflows/resume", {"id": workflow["id"]})
        self.assertEqual(status, 202)
        for _ in range(100):
            _, state = self.get_json("/api/workflows/item?id=" + workflow["id"])
            if state["workflow"]["status"] != "running":
                self.assertEqual(state["workflow"]["status"], "waiting_review")
                self.assertEqual(state["workflow"]["steps"][0]["status"], "done")
                return
            time.sleep(.05)
        self.fail("generate step did not finish")

    def test_mcp_bridge_calls_real_http_service(self):
        env = dict(os.environ, VKS_MCP_URL=self.base)
        request = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "list_courses", "arguments": {}}}
        result = subprocess.run([sys.executable, "-m", "vks.mcp_server"], input=json.dumps(request) + "\n", text=True, encoding="utf-8", capture_output=True, env=env, check=True, timeout=10)
        response = json.loads(result.stdout)
        self.assertFalse(response["result"]["isError"])
        episodes = json.loads(response["result"]["content"][0]["text"])
        self.assertIn("demo-e01", {item["id"] for item in episodes})


if __name__ == "__main__":
    unittest.main()
