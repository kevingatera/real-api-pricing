import http.server
import sys
import threading
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fetch_aa_v5_payload as fetch  # noqa: E402


def record(slug, benchmarks=None):
    return {"slug": slug, "benchmarks": dict(benchmarks or {})}


class AdoptRenamedFieldsTest(unittest.TestCase):
    def test_rename_adopted(self):
        a = record("model-a")
        b = record("model-b")
        prior = {"model-a": {"vials-aa": 42.0}, "model-b": {"vials-aa": 17.5}}
        renames = fetch.adopt_renamed_fields(
            [(a, {"slug": "model-a", "vialsRenamed": 42.0}),
             (b, {"slug": "model-b", "vialsRenamed": 17.5})], prior)
        self.assertEqual(renames, [{"slug": "vials-aa", "field": "vialsRenamed", "records": 2}])
        self.assertEqual(a["benchmarks"], {"vials-aa": 42.0})
        self.assertEqual(b["benchmarks"], {"vials-aa": 17.5})

    def test_ambiguous_match_not_adopted(self):
        a = record("model-a")
        prior = {"model-a": {"vials-aa": 42.0}}
        renames = fetch.adopt_renamed_fields(
            [(a, {"slug": "model-a", "vialsRenamed": 42.0, "vialsOther": 42.0})], prior)
        self.assertEqual(renames, [])
        self.assertEqual(a["benchmarks"], {})

    def test_conflicting_field_across_records_not_adopted(self):
        a = record("model-a")
        b = record("model-b")
        prior = {"model-a": {"vials-aa": 42.0}, "model-b": {"vials-aa": 17.5}}
        renames = fetch.adopt_renamed_fields(
            [(a, {"slug": "model-a", "vialsRenamed": 42.0}),
             (b, {"slug": "model-b", "vialsOther": 17.5})], prior)
        self.assertEqual(renames, [])
        self.assertEqual(a["benchmarks"], {})
        self.assertEqual(b["benchmarks"], {})

    def test_single_coincidental_match_not_adopted(self):
        a = record("model-a")
        prior = {"model-a": {"vials-aa": 0.0}}
        renames = fetch.adopt_renamed_fields([(a, {"slug": "model-a", "unrelatedCount": 0})], prior)
        self.assertEqual(renames, [])
        self.assertEqual(a["benchmarks"], {})

    def test_changed_value_not_adopted(self):
        a = record("model-a")
        prior = {"model-a": {"vials-aa": 42.0}}
        renames = fetch.adopt_renamed_fields(
            [(a, {"slug": "model-a", "vialsRenamed": 43.0})], prior)
        self.assertEqual(renames, [])
        self.assertEqual(a["benchmarks"], {})

    def test_existing_page_fields_mapping_unchanged(self):
        before = dict(fetch.PAGE_FIELDS)
        a = record("model-a", {"vials-aa": 1.0})
        prior = {"model-a": {"vials-aa": 99.0}}
        renames = fetch.adopt_renamed_fields(
            [(a, {"slug": "model-a", "vials": 2.0, "brandNew": 99.0})], prior)
        self.assertEqual(renames, [])
        self.assertEqual(a["benchmarks"], {"vials-aa": 1.0})
        self.assertEqual(fetch.PAGE_FIELDS, before)


class FollowPermanentRedirectsTest(unittest.TestCase):
    def test_follows_308_to_200(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/old":
                    self.send_response(308)
                    self.send_header("Location", "/new")
                    self.end_headers()
                elif self.path == "/new":
                    body = b"ok"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            opener = urllib.request.build_opener(fetch._FollowPermanentRedirects)
            with opener.open(f"http://127.0.0.1:{server.server_address[1]}/old", timeout=10) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"ok")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
