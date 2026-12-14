import contextlib
import http.server
import importlib
import io
import sys
import threading
import unittest
from unittest import mock

import support  # noqa: F401
from regionpacks import github

rerun = importlib.import_module("rerun_unreachable")

UNREACHABLE_LOG = """2026-12-13T21:30:01.1Z 1/18 albania: extract 51.2 MB (70 s), openmaptiles 40.1 MB (900 tiles, 30 s), 101 s
2026-12-13T21:33:02.1Z ##[error]bayern: the extract could not be downloaded: could not download https://download.geofabrik.de/europe/germany/bayern-latest.osm.pbf.md5 in 6 tries: <urlopen error [Errno 101] Network is unreachable>
2026-12-13T21:36:03.1Z ##[error]berlin: the extract could not be downloaded: could not download x in 6 tries
2026-12-13T21:36:03.2Z ##[error]switzerland: not tried: the extracts of 2 regions in a row could not be downloaded from Geofabrik on this runner
2026-12-13T21:36:04.1Z build_packs: 3 of 4 regions failed: bayern, berlin, switzerland
2026-12-13T21:36:04.2Z ##[error]Process completed with exit code 1.
"""
OTHER_LOG = """2026-12-13T21:33:02.1Z ##[error]sweden: sweden.openmaptiles.pmtiles is 2200000000 bytes (2.05 GiB): a release file must be under 2147483648 bytes (2 GiB). Split the region into its parts.
2026-12-13T21:36:04.2Z ##[error]Process completed with exit code 1.
"""


class DecideTest(unittest.TestCase):
    def jobs(self, *failed, ok=("plan", "packs 1")):
        return ([{"id": 100 + n, "name": name, "conclusion": "success"} for n, name in enumerate(ok)]
                + [{"id": n, "name": name, "conclusion": "failure"} for n, name in enumerate(failed)])

    def test_jobs_that_only_could_not_download_are_run_again(self):
        again, why = rerun.decide(self.jobs("packs 7", "packs 9"), {0: UNREACHABLE_LOG, 1: UNREACHABLE_LOG})
        self.assertTrue(again)
        self.assertIn("2 packs jobs failed only on extracts that could not be downloaded", why)

    def test_any_other_failure_is_left_for_a_person(self):
        cases = {
            "failed for another reason: sweden: sweden.openmaptiles.pmtiles is": ({0: UNREACHABLE_LOG, 1: OTHER_LOG},
                                                                              ("packs 7", "packs 9")),
            "failed without a region error": ({0: "##[error]Process completed with exit code 1.\n"}, ("packs 7",)),
            "job finish failed, which is not a packs job": ({}, ("finish",)),
            "no job failed": ({}, ()),
        }
        for expected, (logs, failed) in cases.items():
            again, why = rerun.decide(self.jobs(*failed), logs)
            self.assertFalse(again, expected)
            self.assertIn(expected, why)

    def test_error_lines_in_either_spelling(self):
        self.assertEqual(rerun.region_errors("x ::error::bayern: the extract could not be downloaded: y\n"
                                             "x ##[error]Process completed with exit code 1.\n"),
                         ["bayern: the extract could not be downloaded: y"])


class RunTest(unittest.TestCase):
    def test_a_failed_run_is_re_run_once_decided_and_never_past_its_third_attempt(self):
        calls = []

        class Hub:
            def __init__(self, repo, token=None, **_):
                pass

            def run_jobs(self, run_id):
                calls.append(("jobs", run_id))
                return [{"id": 7, "name": "packs 3", "conclusion": "failure"}, {"id": 8, "name": "plan", "conclusion": "success"}]

            def job_log(self, job_id):
                calls.append(("log", job_id))
                return UNREACHABLE_LOG

            def rerun_failed_jobs(self, run_id):
                calls.append(("rerun", run_id))

        def main(*args):
            printed = io.StringIO()
            with mock.patch.object(github, "GitHub", Hub), mock.patch.object(sys, "argv", ["rerun", *args]), \
                    contextlib.redirect_stdout(printed):
                rerun.main()
            return printed.getvalue()

        printed = main("--run", "42", "--attempt", "1", "--repo", "a/b")
        self.assertEqual(calls, [("jobs", 42), ("log", 7), ("rerun", 42)])
        self.assertIn("run again (attempt 2)", printed)
        calls.clear()
        main("--run", "42", "--attempt", "2", "--repo", "a/b", "--dry-run")
        self.assertNotIn(("rerun", 42), calls)
        calls.clear()
        printed = main("--run", "42", "--attempt", "3", "--repo", "a/b")
        self.assertEqual(calls, [])
        self.assertIn("at attempt 3 of 3: not re-run", printed)


class JobLogTest(unittest.TestCase):
    def test_the_log_is_read_from_the_redirect_without_the_token(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                if self.path.endswith("/logs"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/signed-log?sig=1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = UNREACHABLE_LOG.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with mock.patch.object(github, "API", base):
            log = github.GitHub("a/b", "ghs_secret").job_log(5)
        self.assertEqual(log, UNREACHABLE_LOG)
        self.assertEqual(seen, [("/repos/a/b/actions/jobs/5/logs", "Bearer ghs_secret"), ("/signed-log?sig=1", None)])


if __name__ == "__main__":
    unittest.main()
