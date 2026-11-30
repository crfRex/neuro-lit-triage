import io
import json
import os
import socket
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from email.message import Message
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote_plus, urlsplit

from neuro_lit_triage import __version__
from neuro_lit_triage.__main__ import main
from neuro_lit_triage.config import load_pubmed_config, load_taxonomy
from neuro_lit_triage.pubmed import build_url, parse_efetch, parse_esearch, public_record, warn_large_job
from neuro_lit_triage.ris import render_ris


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs/pubmed"
EFETCH_FIXTURE = ROOT / "tests/fixtures/pubmed/efetch_fictional.xml"
EFETCH_XML = EFETCH_FIXTURE.read_bytes()
PMIDS = ["999999999991", "999999999992", "999999999993"]
TEST_EMAIL = "tester@" + "offline-fixture.mock"
TEST_KEY = "fictional-secret&+"


def search_xml(ids, count=None):
    if count is None:
        count = len(ids)
    id_tags = "".join(f"<Id>{pmid}</Id>" for pmid in ids)
    return f"<eSearchResult><Count>{count}</Count><IdList>{id_tags}</IdList></eSearchResult>".encode()


def http_error(status, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(None, status, "Fictional HTTP error", headers, io.BytesIO())


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def read_manifest(out):
    return json.loads((out / "manifest.json").read_text(encoding="utf-8"))


class PubmedTests(unittest.TestCase):
    def test_parse_esearch_rejects_invalid_count(self):
        for count in (b"", b"<Count/>", b"<Count>-1</Count>", b"<Count>unknown</Count>"):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "missing or invalid Count"):
                parse_esearch(b"<eSearchResult>" + count + b"<IdList/></eSearchResult>")

    def test_parse_fictional_records(self):
        first, second, book = parse_efetch(EFETCH_XML)
        self.assertEqual(first, {
            "id": PMIDS[0],
            "title": "[FICTIONAL] A paper fold follows a zigzag.",
            "abstract": ("METHODS: [FICTIONAL] A sheet of paper was folded along ink arrows.\n"
                         "RESULTS: [FICTIONAL] The ink arrows folded into a zigzag.\n"
                         "[FICTIONAL] The sheet was made of recycled paper."),
            "authors": ["Papél, Éloïse", "折紙, QZ", "Fictional Zigzag Collective", "Zigzag"],
            "journal": "[FICTIONAL] Improbable Signals Quarterly",
            "year": 2089,
            "keywords": ["Paper Folds", "Ink Arrows"],
            "pmid": PMIDS[0],
            "doi": "10.0000/fictional.paper-fold",
            "source_db": "pubmed",
        })
        self.assertEqual(second["abstract"], "")
        self.assertEqual(second["authors"], [])
        self.assertIsNone(second["doi"])
        self.assertEqual(second["keywords"], [])
        self.assertEqual(second["year"], 2090)
        self.assertEqual(book["title"], "[FICTIONAL] A Field Guide to Imaginary Folds.")
        self.assertEqual(book["pmid"], PMIDS[2])
        self.assertEqual(book["authors"], ["Fold, F"])

    def test_ris_export_keeps_collective_and_surname_only_authors_intact(self):
        first, _, _ = parse_efetch(EFETCH_XML)
        taxonomy = load_taxonomy(ROOT / "configs/toy/taxonomy.yaml")
        lines = render_ris([dict(first, topic="BK", R=3, use=[])], taxonomy).splitlines()
        self.assertEqual([line for line in lines if line.startswith("AU  -")], [
            "AU  - Papél, Éloïse",
            "AU  - 折紙, QZ",
            "AU  - Fictional Zigzag Collective",
            "AU  - Zigzag",
        ])

    def test_public_projection(self):
        first, second, _ = parse_efetch(EFETCH_XML)
        self.assertEqual(public_record(first), {
            "pmid": PMIDS[0], "doi": "10.0000/fictional.paper-fold", "labels": {},
        })
        self.assertEqual(public_record(second), {"pmid": PMIDS[1], "doi": None, "labels": {}})

    def test_build_url(self):
        config = load_pubmed_config(CONFIG / "fetch.yaml")
        search = urlsplit(build_url(config, "esearch", TEST_EMAIL, term="zigzag & ink"))
        self.assertEqual(search.scheme, "https")
        self.assertEqual(search.hostname, "eutils.ncbi.nlm.nih.gov")
        self.assertEqual(search.path, "/entrez/eutils/esearch.fcgi")
        self.assertEqual(parse_qs(search.query), {
            "db": ["pubmed"], "tool": ["neuro-lit-triage"], "email": [TEST_EMAIL],
            "term": ["zigzag & ink"],
        })
        fetch = urlsplit(build_url(config, "efetch", TEST_EMAIL, TEST_KEY, id=PMIDS[0]))
        self.assertEqual(fetch.hostname, search.hostname)
        self.assertEqual(fetch.path, "/entrez/eutils/efetch.fcgi")
        self.assertEqual(parse_qs(fetch.query), {
            "db": ["pubmed"], "tool": ["neuro-lit-triage"], "email": [TEST_EMAIL],
            "api_key": [TEST_KEY], "id": [PMIDS[0]],
        })

    def test_warning_threshold(self):
        output = io.StringIO()
        with redirect_stderr(output):
            warn_large_job(3)
            warn_large_job(100)
            self.assertEqual(output.getvalue(), "")
            warn_large_job(101)
        self.assertIn("101 HTTP requests", output.getvalue())
        self.assertIn("weekends or between 9 pm and 5 am Eastern Time on weekdays", output.getvalue())


class MockedLiveFetchTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.events = Mock()
        opener = patch("neuro_lit_triage.pubmed.build_opener", return_value=self.events.opener)
        self.http = opener.start()
        self.addCleanup(opener.stop)
        sleep = patch("neuro_lit_triage.pubmed.time.sleep", self.events.sleep)
        sleep.start()
        self.addCleanup(sleep.stop)

    def request_params(self):
        urls = [request.args[0] for request in self.events.opener.open.call_args_list]
        return [parse_qs(urlsplit(url).query) for url in urls]

    def test_cli_writes_xml_and_jsonl_with_env_and_retmax_override(self):
        os.environ.update(NCBI_EMAIL=TEST_EMAIL, NCBI_API_KEY=TEST_KEY)
        esearch = search_xml(PMIDS)
        self.events.opener.open.side_effect = [io.BytesIO(esearch), io.BytesIO(EFETCH_XML)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            out = Path(temporary) / "pubmed"
            with redirect_stdout(stdout), redirect_stderr(stderr):
                main(["fetch", "--config", str(CONFIG), "--query", "fictional zigzag",
                      "--retmax", "3", "--out-dir", str(out), "--force"])
            self.assertEqual((out / "esearch.xml").read_bytes(), esearch)
            self.assertEqual((out / "efetch-001.xml").read_bytes(), EFETCH_XML)
            records = read_jsonl(out / "records.jsonl")
            self.assertEqual(records, parse_efetch(EFETCH_XML))
            self.assertEqual(read_jsonl(out / "public.jsonl"), [public_record(r) for r in records])
            manifest = read_manifest(out)
            self.assertEqual(manifest["mode"], "online")
            self.assertEqual(manifest["source"]["query"], "fictional zigzag")
            self.assertEqual(manifest["tool_version"], __version__)
            self.assertEqual(datetime.fromisoformat(manifest["timestamp"]).utcoffset(), timedelta(0))
            self.assertEqual((manifest["matched"], manifest["retrieved"]), (3, 3))
            for path in out.iterdir():
                saved = path.read_bytes()
                self.assertNotIn(TEST_EMAIL.encode(), saved)
                self.assertNotIn(TEST_KEY.encode(), saved)

        self.assertEqual(stdout.getvalue(), "Matched 3 records, retrieved 3.\n")
        self.assertEqual(stderr.getvalue(), "")
        search, fetch = self.request_params()
        for params in (search, fetch):
            self.assertEqual(params["db"], ["pubmed"])
            self.assertEqual(params["tool"], ["neuro-lit-triage"])
            self.assertEqual(params["email"], [TEST_EMAIL])
            self.assertEqual(params["api_key"], [TEST_KEY])
            self.assertEqual(params["retmode"], ["xml"])
        self.assertEqual(search["term"], ["fictional zigzag"])
        self.assertEqual(search["retmax"], ["3"])
        self.assertEqual(fetch["id"], [",".join(PMIDS)])
        self.assertEqual(fetch["rettype"], ["xml"])

    def test_cli_warns_when_retmax_truncates_results(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        self.events.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS, count=8)), io.BytesIO(EFETCH_XML)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary, redirect_stdout(stdout), redirect_stderr(stderr):
            main(["fetch", "--query", "fictional zigzag", "--retmax", "3", "--out-dir", temporary, "--force"])
            self.assertEqual({path.name for path in Path(temporary).iterdir()},
                             {"esearch.xml", "efetch-001.xml", "records.jsonl", "public.jsonl", "manifest.json"})
            manifest = read_manifest(Path(temporary))
            self.assertEqual((manifest["matched"], manifest["retrieved"]), (8, 3))

        self.assertEqual(stdout.getvalue(), "Matched 8 records, retrieved 3.\n")
        self.assertIn("Warning: results truncated by --retmax (3)", stderr.getvalue())
        self.assertIn("Increase --retmax or narrow the query", stderr.getvalue())

    def test_cli_allows_same_query_and_requires_force_for_a_different_query(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        self.events.opener.open.side_effect = [io.BytesIO(search_xml([])) for _ in range(3)]
        error = io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary, redirect_stdout(io.StringIO()):
            data_dir = Path(temporary)
            out = data_dir / "pubmed"
            args = ["fetch", "--out-dir", str(out), "--query"]
            with patch("neuro_lit_triage.__main__.DATA_DIR", data_dir):
                main([*args, "fictional zigzag"])
                main([*args, "fictional zigzag", "--retmax", "3"])
                existing = {path.name: path.read_bytes() for path in out.iterdir()}
                with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                    main([*args, "fictional dots"])
                self.assertEqual(exc.exception.code, 1)
                self.assertIn("different mode or source", error.getvalue())
                self.assertIn("--force", error.getvalue())
                self.assertEqual(self.events.opener.open.call_count, 2)
                self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, existing)

                main([*args, "fictional dots", "--force"])
                self.assertEqual(read_manifest(out)["source"]["query"], "fictional dots")

    def test_cli_refuses_switching_modes_without_force(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        self.events.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS)), io.BytesIO(EFETCH_XML)]
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary, redirect_stdout(io.StringIO()):
            data_dir = Path(temporary)
            out = data_dir / "pubmed"
            args = ["fetch", "--out-dir", str(out)]
            local = [*args, "--offline", "--from-xml", str(EFETCH_FIXTURE)]
            live = [*args, "--query", "fictional dots"]
            with patch("neuro_lit_triage.__main__.DATA_DIR", data_dir):
                main(local)
                existing = {path.name: path.read_bytes() for path in out.iterdir()}
                error = io.StringIO()
                with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                    main(live)
                self.assertEqual(exc.exception.code, 1)
                self.assertIn("different mode or source", error.getvalue())
                self.http.assert_not_called()
                self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, existing)

                main([*live, "--force"])
                self.assertEqual(read_manifest(out)["mode"], "online")
                existing = {path.name: path.read_bytes() for path in out.iterdir()}
                error = io.StringIO()
                with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                    main(local)
                self.assertEqual(exc.exception.code, 1)
                self.assertIn("different mode or source", error.getvalue())
                self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, existing)

                with redirect_stderr(io.StringIO()):
                    main([*local, "--force"])
                self.assertEqual(read_manifest(out)["mode"], "offline")
                self.assertEqual((out / "esearch.xml").read_bytes(), existing["esearch.xml"])

    def test_cli_rechecks_manifest_after_search_before_writing(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            data_dir = Path(temporary)
            out = data_dir / "pubmed"
            args = ["fetch", "--out-dir", str(out)]

            def search(*args, **kwargs):
                main(local)
                return io.BytesIO(search_xml(PMIDS))

            local = [*args, "--offline", "--from-xml", str(EFETCH_FIXTURE)]
            self.events.opener.open.side_effect = search
            error = io.StringIO()
            with patch("neuro_lit_triage.__main__.DATA_DIR", data_dir), redirect_stderr(error), \
                 self.assertRaises(SystemExit) as exc:
                main([*args, "--query", "fictional zigzag"])
            self.assertEqual(exc.exception.code, 1)
            self.assertIn("different mode or source", error.getvalue())
            self.events.opener.open.assert_called_once()
            self.assertEqual(read_manifest(out)["mode"], "offline")
            self.assertFalse((out / "esearch.xml").exists())

    def test_cli_refuses_output_outside_data_before_http(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            out = Path(temporary) / "pubmed"
            error = io.StringIO()
            with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                main(["fetch", "--query", "fictional zigzag", "--out-dir", str(out)])
            self.assertEqual(exc.exception.code, 1)
            self.assertIn("--out-dir must resolve inside", error.getvalue())
            self.assertIn("--force", error.getvalue())
            self.assertFalse(out.exists())
        self.http.assert_not_called()

    def test_cli_batches_and_waits_between_each_request(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        ids = [str(999999999800 + offset) for offset in range(101)]
        self.events.opener.open.side_effect = [io.BytesIO(search_xml(ids)),
                                              io.BytesIO(b"<PubmedArticleSet/>"),
                                              io.BytesIO(b"<PubmedArticleSet/>")]
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary, redirect_stdout(stdout), redirect_stderr(stderr):
            main(["fetch", "--query", "fictional batching", "--retmax", "101",
                  "--out-dir", temporary, "--force"])
            self.assertTrue((Path(temporary) / "efetch-002.xml").is_file())

        self.assertEqual(stdout.getvalue(), "Matched 101 records, retrieved 0.\n")
        self.assertIn("Warning: fewer records were retrieved than matched", stderr.getvalue())
        requests = self.events.opener.open.call_args_list
        self.assertEqual(self.events.mock_calls, [
            call.opener.open(*requests[0].args, **requests[0].kwargs), call.sleep(1 / 3),
            call.opener.open(*requests[1].args, **requests[1].kwargs), call.sleep(1 / 3),
            call.opener.open(*requests[2].args, **requests[2].kwargs),
        ])
        _, first_batch, second_batch = self.request_params()
        self.assertEqual(first_batch["id"][0].split(","), ids[:100])
        self.assertEqual(second_batch["id"], ids[100:])

    def test_cli_zero_hits_uses_config_retmax_and_skips_efetch(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        esearch = search_xml([])
        self.events.opener.open.return_value = io.BytesIO(esearch)
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary, redirect_stdout(stdout), redirect_stderr(stderr):
            out = Path(temporary)
            (out / "efetch-001.xml").write_bytes(EFETCH_XML)
            main(["fetch", "--query", "fictional no matches", "--out-dir", temporary, "--force"])
            self.assertEqual((out / "esearch.xml").read_bytes(), esearch)
            self.assertEqual((out / "records.jsonl").read_bytes(), b"")
            self.assertEqual((out / "public.jsonl").read_bytes(), b"")
            manifest = read_manifest(out)
            self.assertEqual((manifest["matched"], manifest["retrieved"]), (0, 0))
            self.assertFalse(list(out.glob("efetch-*.xml")))
        self.assertEqual(stdout.getvalue(), "Matched 0 records, retrieved 0.\n")
        self.assertEqual(stderr.getvalue(), "")
        self.events.sleep.assert_not_called()
        search, = self.request_params()
        self.assertEqual(search["email"], [TEST_EMAIL])
        self.assertEqual(search["retmax"], ["20"])
        self.assertNotIn("api_key", search)

    def test_cli_refuses_placeholder_and_missing_config_email(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            directory = Path(temporary)
            (directory / "fetch.yaml").write_text(
                "tool: neuro-lit-triage\ndatabase: pubmed\n", encoding="utf-8")
            out = directory / "pubmed"
            for config_dir in (CONFIG, directory):
                with self.subTest(using_default_config=config_dir == CONFIG):
                    error = io.StringIO()
                    with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                        main(["fetch", "--config", str(config_dir), "--query", "fictional zigzag",
                              "--out-dir", str(out), "--force"])
                    self.assertEqual(exc.exception.code, 1)
                    self.assertIn("Set NCBI_EMAIL to a real email address you own.", error.getvalue())
                    self.assertFalse(out.exists())
        self.http.assert_not_called()

    def test_cli_refuses_empty_or_reserved_env_email_even_with_config_email(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            directory = Path(temporary)
            (directory / "fetch.yaml").write_text(
                f"tool: neuro-lit-triage\ndatabase: pubmed\nemail: {TEST_EMAIL}\n", encoding="utf-8")
            out = directory / "pubmed"
            reserved_domains = ("EXAMPLE.COM", "example.org", "sub.example.net.", "site.example",
                                "site.invalid", "site.test", "site.localhost", "localhost")
            emails = ["", "tester", "tester @" + "example.com",
                      *(f"tester@{domain}" for domain in reserved_domains)]
            for email in emails:
                with self.subTest(email=email), patch.dict(os.environ, {"NCBI_EMAIL": email}):
                    error = io.StringIO()
                    with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                        main(["fetch", "--config", temporary, "--query", "fictional zigzag",
                              "--out-dir", str(out), "--force"])
                    self.assertEqual(exc.exception.code, 1)
                    self.assertIn("Set NCBI_EMAIL to a real email address you own.", error.getvalue())
                    self.assertFalse(out.exists())
        self.http.assert_not_called()

    def test_cli_request_error_hides_credentials(self):
        os.environ.update(NCBI_EMAIL=TEST_EMAIL, NCBI_API_KEY=TEST_KEY)

        def fail(url, **kwargs):
            raise OSError(f"fictional failure at {url}")

        self.events.opener.open.side_effect = fail
        error = io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                main(["fetch", "--query", "fictional failure", "--out-dir", temporary, "--force"])
            self.assertFalse(list(Path(temporary).iterdir()))
        self.assertEqual(exc.exception.code, 1)
        self.assertEqual(error.getvalue(), "error: PubMed esearch request failed\n")

    def test_cli_retries_search_and_fetch_and_respects_retry_after(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        limited = http_error(429, "5")
        unavailable = http_error(503, "Thu, 01 Jan 1970 00:00:07 GMT")
        self.events.opener.open.side_effect = [URLError(socket.timeout("Fictional timeout")), limited,
                                               io.BytesIO(search_xml(PMIDS)), unavailable, io.BytesIO(EFETCH_XML)]
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary, redirect_stdout(stdout), \
             patch("neuro_lit_triage.pubmed.time.time", return_value=0):
            main(["fetch", "--query", "fictional retry", "--out-dir", temporary, "--force"])
            self.assertEqual(read_jsonl(Path(temporary) / "records.jsonl"), parse_efetch(EFETCH_XML))

        search, fetch = self.events.opener.open.call_args_list[0], self.events.opener.open.call_args_list[3]
        self.assertEqual(self.events.mock_calls, [
            call.opener.open(*search.args, **search.kwargs), call.sleep(1),
            call.opener.open(*search.args, **search.kwargs), call.sleep(5),
            call.opener.open(*search.args, **search.kwargs), call.sleep(1 / 3),
            call.opener.open(*fetch.args, **fetch.kwargs), call.sleep(7),
            call.opener.open(*fetch.args, **fetch.kwargs),
        ])
        self.assertTrue(limited.fp.closed)
        self.assertTrue(unavailable.fp.closed)
        self.assertEqual(stdout.getvalue(), "Matched 3 records, retrieved 3.\n")

    def test_cli_retry_limit_and_wait_cap_preserve_previous_outputs(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        self.events.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS)), http_error(503, "120"),
                                               http_error(500, "invalid delay"), http_error(502), http_error(504)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary, redirect_stdout(stdout), redirect_stderr(stderr):
            out = Path(temporary)
            existing = {"esearch.xml": search_xml([]), "records.jsonl": b"", "public.jsonl": b"",
                        "manifest.json": b'{"mode": "offline", "source": {"xml_name": "fictional.xml"}}'}
            for name, content in existing.items():
                (out / name).write_bytes(content)
            with self.assertRaises(SystemExit) as exc:
                main(["fetch", "--query", "fictional retry", "--out-dir", temporary, "--force"])
            self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, existing)

        self.assertEqual(exc.exception.code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "error: PubMed efetch failed (HTTP 504)\n")
        self.assertEqual(self.events.opener.open.call_count, 5)
        self.assertEqual(self.events.sleep.call_args_list, [call(1 / 3), call(30), call(2), call(4)])

    def test_cli_does_not_retry_permanent_request_errors(self):
        os.environ["NCBI_EMAIL"] = TEST_EMAIL
        for failure, expected in (
            (http_error(400, "20"), "PubMed esearch failed (HTTP 400)"),
            (http_error(404), "PubMed esearch failed (HTTP 404)"),
            (URLError(socket.gaierror(socket.EAI_NONAME, "Fictional unknown host")), "PubMed esearch request failed"),
        ):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory(dir=ROOT) as temporary:
                self.events.opener.open.reset_mock()
                self.events.opener.open.side_effect = failure
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
                    main(["fetch", "--query", "fictional request", "--out-dir", temporary, "--force"])
                self.assertEqual(exc.exception.code, 1)
                self.assertEqual(stderr.getvalue(), f"error: {expected}\n")
                self.events.opener.open.assert_called_once()
                self.events.sleep.assert_not_called()


class OfflineFetchTests(unittest.TestCase):
    def setUp(self):
        http = patch("neuro_lit_triage.pubmed.build_opener",
                     side_effect=AssertionError("offline modes must not initialize HTTP"))
        self.http = http.start()
        self.addCleanup(http.stop)

    def test_dry_run_uses_config_defaults_and_writes_nothing(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            out = Path(temporary) / "pubmed"
            with patch.dict(os.environ, {}, clear=True), redirect_stdout(stdout), redirect_stderr(stderr):
                main(["fetch", "--dry-run", "--query", "fictional zigzag", "--out-dir", str(out)])
            self.assertFalse(out.exists())

        self.http.assert_not_called()
        self.assertIn("Warning: online fetch would refuse", stderr.getvalue())
        self.assertIn("Set NCBI_EMAIL to a real email address you own.", stderr.getvalue())
        output = stdout.getvalue()
        self.assertIn("Query: fictional zigzag\n", output)
        self.assertIn("retmax: 20\n", output)
        self.assertIn("Hit count: only available online\n", output)
        self.assertIn("Estimated requests: at most 2 ", output)
        self.assertIn("Throttle: at least 1/3 second", output)

    def test_dry_run_without_any_contact_email_preserves_query(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            (Path(temporary) / "fetch.yaml").write_text(
                "tool: neuro-lit-triage\ndatabase: pubmed\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True), redirect_stdout(stdout), redirect_stderr(stderr):
                main(["fetch", "--dry-run", "--config", temporary, "--query", "fictional zigzag"])

        self.http.assert_not_called()
        self.assertIn("Warning: online fetch would refuse", stderr.getvalue())
        self.assertIn("Query: fictional zigzag\n", stdout.getvalue())

    def test_dry_run_warns_and_redacts_credentials_in_query(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        config_email = load_pubmed_config(CONFIG / "fetch.yaml")["email"]
        encoded_key = quote_plus(TEST_KEY)
        with patch.dict(os.environ, {"NCBI_EMAIL": TEST_EMAIL, "NCBI_API_KEY": TEST_KEY}):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                main(["fetch", "--dry-run", "--retmax", "10000", "--query",
                      f"fictional zigzag {TEST_EMAIL} {TEST_KEY} {encoded_key} {config_email}"])

        self.http.assert_not_called()
        self.assertIn("Query: fictional zigzag " + " ".join(["[redacted]"] * 4), stdout.getvalue())
        self.assertIn("retmax: 10000\n", stdout.getvalue())
        self.assertIn("Estimated requests: at most 101 ", stdout.getvalue())
        self.assertIn("Warning: this PubMed fetch plans 101 HTTP requests", stderr.getvalue())
        self.assertNotIn("online fetch would refuse", stderr.getvalue())
        for credential in (TEST_EMAIL, TEST_KEY, encoded_key, config_email):
            self.assertNotIn(credential, stdout.getvalue() + stderr.getvalue())

    def test_offline_writes_public_projection_and_fixture_without_query(self):
        reserved_email = "tester@" + "example.test"
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            data_dir = Path(temporary) / "data"
            out = data_dir / "pubmed"
            args = ["fetch", "--offline", "--from-xml", str(EFETCH_FIXTURE), "--out-dir", str(out)]
            with patch.dict(os.environ, {"NCBI_EMAIL": reserved_email, "NCBI_API_KEY": TEST_KEY}), \
                 patch("neuro_lit_triage.__main__.DATA_DIR", data_dir):
                main(args)
                main(args)

            self.assertEqual({path.name for path in out.iterdir()},
                             {"efetch-001.xml", "records.jsonl", "public.jsonl", "manifest.json"})
            self.assertEqual((out / "efetch-001.xml").read_bytes(), EFETCH_XML)
            self.assertEqual(read_jsonl(out / "records.jsonl"), parse_efetch(EFETCH_XML))
            manifest = read_manifest(out)
            self.assertEqual(manifest["mode"], "offline")
            self.assertEqual(manifest["source"], {
                "xml_name": EFETCH_FIXTURE.name, "xml_sha256": sha256(EFETCH_XML).hexdigest(),
            })
            self.assertEqual((manifest["matched"], manifest["retrieved"]), (None, 3))
            public = read_jsonl(out / "public.jsonl")
            self.assertEqual([record["pmid"] for record in public], PMIDS)
            self.assertEqual(public[0], {"pmid": PMIDS[0], "doi": "10.0000/fictional.paper-fold", "labels": {}})
            self.assertIsNone(public[1]["doi"])
            for record in public:
                self.assertEqual(set(record), {"pmid", "doi", "labels"})
                self.assertEqual(record["labels"], {})
            for path in out.iterdir():
                self.assertNotIn(reserved_email.encode(), path.read_bytes())
                self.assertNotIn(TEST_KEY.encode(), path.read_bytes())
        self.http.assert_not_called()

    def test_offline_refuses_changed_xml_name_or_contents_without_force(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            data_dir = Path(temporary)
            out = data_dir / "pubmed"
            renamed = data_dir / "renamed.xml"
            renamed.write_bytes(EFETCH_XML)
            changed = data_dir / EFETCH_FIXTURE.name
            changed.write_bytes(b"<PubmedArticleSet/>")
            args = ["fetch", "--offline", "--out-dir", str(out), "--from-xml"]
            with patch("neuro_lit_triage.__main__.DATA_DIR", data_dir):
                main([*args, str(EFETCH_FIXTURE)])
                existing = {path.name: path.read_bytes() for path in out.iterdir()}
                for source in (renamed, changed):
                    error = io.StringIO()
                    with self.subTest(source=source.name), redirect_stderr(error), \
                         self.assertRaises(SystemExit) as exc:
                        main([*args, str(source)])
                    self.assertEqual(exc.exception.code, 1)
                    self.assertIn("different mode or source", error.getvalue())
                    self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, existing)
                main([*args, str(changed), "--force"])
                self.assertEqual(read_manifest(out)["retrieved"], 0)
                self.assertEqual((out / "efetch-001.xml").read_bytes(), changed.read_bytes())
        self.http.assert_not_called()

    def test_offline_requires_force_for_an_unreadable_manifest(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            out = Path(temporary)
            path = out / "manifest.json"
            path.write_bytes(b"{")
            args = ["fetch", "--offline", "--out-dir", str(out), "--from-xml", str(EFETCH_FIXTURE)]
            error = io.StringIO()
            with patch("neuro_lit_triage.__main__.DATA_DIR", out), redirect_stderr(error):
                with self.assertRaises(SystemExit) as exc:
                    main(args)
                self.assertEqual(exc.exception.code, 1)
                self.assertIn("unreadable", error.getvalue())
                self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()}, {"manifest.json": b"{"})
                main([*args, "--force"])
                self.assertEqual(read_manifest(out)["mode"], "offline")
        self.http.assert_not_called()

    def test_offline_cannot_write_during_another_fetch_even_with_force(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            out = Path(temporary)
            (out / ".fetch-in-progress").mkdir()
            error = io.StringIO()
            with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                main(["fetch", "--offline", "--out-dir", str(out),
                      "--from-xml", str(EFETCH_FIXTURE), "--force"])
            self.assertEqual(exc.exception.code, 1)
            self.assertIn("locked by a fetch", error.getvalue())
            self.assertEqual({path.name for path in out.iterdir()}, {".fetch-in-progress"})
        self.http.assert_not_called()

    def test_offline_refuses_a_symlink_to_an_output_directory_outside_data(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            directory = Path(temporary)
            data_dir = directory / "data"
            data_dir.mkdir()
            outside = directory / "outside"
            outside.mkdir()
            link = data_dir / "pubmed"
            link.symlink_to(outside, target_is_directory=True)
            error = io.StringIO()
            with patch("neuro_lit_triage.__main__.DATA_DIR", data_dir), redirect_stderr(error), \
                 self.assertRaises(SystemExit) as exc:
                main(["fetch", "--offline", "--from-xml", str(EFETCH_FIXTURE), "--out-dir", str(link)])
            self.assertEqual(exc.exception.code, 1)
            self.assertIn("--out-dir must resolve inside", error.getvalue())
            self.assertFalse(list(outside.iterdir()))

    def test_offline_refuses_stale_xml_without_force_and_preserves_it_with_force(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            out = Path(temporary) / "data" / "pubmed"
            out.mkdir(parents=True)
            existing = {"esearch.xml": search_xml(PMIDS), "efetch-002.xml": EFETCH_XML,
                        "efetch-extra.xml": EFETCH_XML, "notes.txt": b"keep these notes"}
            for name, content in existing.items():
                (out / name).write_bytes(content)
            args = ["fetch", "--offline", "--from-xml", str(EFETCH_FIXTURE), "--out-dir", str(out)]
            with patch("neuro_lit_triage.__main__.DATA_DIR", out.parent):
                error = io.StringIO()
                with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                    main(args)
                self.assertEqual(exc.exception.code, 1)
                self.assertIn("contains stale XML", error.getvalue())
                self.assertIn("--force", error.getvalue())
                for name in ("esearch.xml", "efetch-002.xml", "efetch-extra.xml"):
                    self.assertIn(name, error.getvalue())
                self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, existing)

                warning = io.StringIO()
                with redirect_stderr(warning):
                    main([*args, "--force"])
                self.assertIn("keeping stale XML", warning.getvalue())
                for name, content in existing.items():
                    self.assertEqual((out / name).read_bytes(), content)
                self.assertEqual((out / "efetch-001.xml").read_bytes(), EFETCH_XML)
                self.assertEqual(read_jsonl(out / "records.jsonl"), parse_efetch(EFETCH_XML))
                self.assertTrue((out / "public.jsonl").is_file())
        self.http.assert_not_called()

    def test_invalid_mode_options_fail_before_http(self):
        for flags, message in (
            (["--dry-run", "--offline"], "not allowed with argument"),
            (["--dry-run"], "--query is required"),
            (["--offline"], "--offline requires --from-xml"),
            (["--query", "fictional zigzag", "--from-xml", str(EFETCH_FIXTURE)], "--from-xml requires --offline"),
            (["--offline", "--from-xml", str(EFETCH_FIXTURE), "--retmax", "1"], "--retmax applies only"),
            (["--offline", "--from-xml", str(EFETCH_FIXTURE)], "--out-dir is required"),
        ):
            with self.subTest(flags=flags):
                error = io.StringIO()
                with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                    main(["fetch", *flags])
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(message, error.getvalue())
        self.http.assert_not_called()

    def test_offline_invalid_xml_preserves_previous_outputs(self):
        error = io.StringIO()
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            source = Path(temporary) / "invalid.xml"
            source.write_bytes(b"<PubmedArticleSet>")
            out = Path(temporary) / "pubmed"
            main(["fetch", "--offline", "--from-xml", str(EFETCH_FIXTURE), "--out-dir", str(out), "--force"])
            existing = {path.name: path.read_bytes() for path in out.iterdir()}
            with redirect_stderr(error), self.assertRaises(SystemExit) as exc:
                main(["fetch", "--offline", "--from-xml", str(source), "--out-dir", str(out), "--force"])
            self.assertEqual({path.name: path.read_bytes() for path in out.iterdir()}, existing)
        self.http.assert_not_called()
        self.assertEqual(exc.exception.code, 1)
        self.assertIn("invalid XML", error.getvalue())
