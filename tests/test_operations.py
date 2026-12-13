import copy
import http.client
import json
import os
import pathlib
import tempfile
import threading
import unittest
from contextlib import closing
from unittest.mock import patch

import run
from build_dashboard import publish_dashboard

ROOT = pathlib.Path(__file__).resolve().parents[1]


class HttpOperationsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.assets = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.assets.cleanup)
        cls.fixture = pathlib.Path(cls.assets.name) / "dashboard.html"

        class LocalHandler(run.Handler):
            directory = cls.assets.name

        cls.server = run.http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.close_server)

    @classmethod
    def close_server(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(3)

    def setUp(self):
        self.fixture.unlink(missing_ok=True)
        self.demo = json.loads((ROOT / "samples/demo.json").read_text())

    def req(self, method, path, body=None, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as session:
            session.request(method, path, body=body, headers=headers or {})
            res = session.getresponse()
            return res.status, dict(res.getheaders()), res.read()

    def test_health_and_readiness_are_distinct(self):
        with patch.object(run, "has_ortools", return_value=True):
            code, headers, payload = self.req("GET", "/healthz")
            self.assertEqual((code, json.loads(payload)), (200, {"status": "ok"}))
            self.assertEqual(headers["Cache-Control"], "no-store")
            code, headers, body = self.req("HEAD", "/healthz")
            self.assertEqual((code, int(headers["Content-Length"]), body), (200, len(payload), b""))
            code, _, body = self.req("GET", "/readyz")
            self.assertEqual(code, 503)
            self.assertEqual(json.loads(body)["missing"], ["dashboard"])
            self.fixture.write_text("synthetic fixture")
            code, _, body = self.req("GET", "/readyz")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["missing"], [])
            self.assertEqual(self.req("GET", "/")[2], b"synthetic fixture")
        with patch.object(run, "has_ortools", return_value=False):
            code, _, body = self.req("GET", "/readyz")
            self.assertEqual(code, 503)
            self.assertEqual(json.loads(body)["missing"], ["solver"])

    def test_wrong_content_type_is_rejected_before_solver(self):
        with patch.object(run, "solve_custom") as solver:
            code, _, _ = self.req("POST", "/solve", json.dumps(self.demo), {"Content-Type": "text/plain"})
            self.assertEqual(code, 415)
            solver.assert_not_called()

    def test_internal_error_does_not_echo_details_and_releases_slot(self):
        private_label = "synthetic-contact-identifier"
        with patch.object(run, "solve_custom", side_effect=RuntimeError(private_label)):
            with self.assertLogs(level="ERROR") as logs:
                code, headers, body = self.req(
                    "POST", "/solve", json.dumps(self.demo), {"Content-Type": "application/json"}
                )
        self.assertEqual(code, 500)
        self.assertNotIn(private_label, "".join(logs.output))
        self.assertNotIn(private_label.encode(), body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        with patch.object(run, "solve_custom", return_value={"id": "synthetic"}):
            self.assertEqual(self.req("POST", "/solve", json.dumps(self.demo), {"Content-Type": "application/json"})[0], 200)

    def test_duplicate_start_does_not_claim_an_already_bound_port(self):
        with run.open_server(0) as first:
            p = first.server_address[1]
            self.assertGreater(p, 0)
            self.assertGreaterEqual(first.request_queue_size, 16)
            with patch.object(run, "DEFAULT_PORTS", (p, 0)):
                with run.open_server() as second:
                    self.assertNotEqual(second.server_address[1], p)
            with self.assertRaises(OSError):
                run.open_server(p)

    def test_bad_schema_is_field_error_not_server_error(self):
        for field, value, expected in [
            ("source", 12, "donations[0].source"),
            ("food", None, "donations[0].food"),
            ("xy", [2_000_000, 0], "donations[0].xy[0]"),
        ]:
            with self.subTest(field=field):
                request = copy.deepcopy(self.demo)
                request["donations"][0][field] = value
                code, _, body = self.req("POST", "/solve", json.dumps(request), {"Content-Type": "application/json"})
                self.assertEqual(code, 400, body)
                self.assertEqual(json.loads(body)["field"], expected)


class DashboardPublishTest(unittest.TestCase):
    def test_dashboard_cache_refreshes_older_generated_markup(self):
        with tempfile.TemporaryDirectory() as t:
            root = pathlib.Path(t)
            template = root / "dashboard_template.html"
            template.write_text("current template")
            self.assertTrue(run.dashboard_needs_rebuild(root))
            generated = root / "dashboard.html"
            generated.write_text("last generated")
            os.utime(template, ns=(2_000_000_000, 2_000_000_000))
            os.utime(generated, ns=(1_000_000_000, 1_000_000_000))
            self.assertTrue(run.dashboard_needs_rebuild(root))
            os.utime(generated, ns=(3_000_000_000, 3_000_000_000))
            self.assertFalse(run.dashboard_needs_rebuild(root))

    def test_replaces_only_after_complete_publication(self):
        with tempfile.TemporaryDirectory() as t:
            root = pathlib.Path(t)
            src, dest = root / "template.html", root / "dashboard.html"
            src.write_text("fixture open __SAFESLACK_DATA__ end")
            dest.write_text("last successful run")
            with patch("build_dashboard.os.replace", side_effect=PermissionError("synthetic write failure")):
                with self.assertRaises(PermissionError):
                    publish_dashboard({"id": "first"}, template=src, output=dest)
            self.assertEqual(dest.read_text(), "last successful run")
            self.assertEqual({p.name for p in root.iterdir()}, {src.name, dest.name})
            publish_dashboard({"id": "second"}, template=src, output=dest)
            self.assertEqual(dest.read_text(), 'fixture open {"id": "second"} end')
            src.write_text("template marker absent")
            with self.assertRaises(ValueError):
                publish_dashboard({"id": "third"}, template=src, output=dest)
            self.assertEqual(dest.read_text(), 'fixture open {"id": "second"} end')


if __name__ == "__main__":
    unittest.main()
