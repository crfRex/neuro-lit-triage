import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit, urlunsplit

from neuro_lit_triage.__main__ import main
from neuro_lit_triage.pubmed import parse_efetch

from test_pubmed import EFETCH_FIXTURE, EFETCH_XML, PMIDS, ROOT, http_error, read_jsonl, read_manifest, search_xml


EXTRA_PMID = "999999999994"
EXTRA_XML = EFETCH_XML.replace(PMIDS[0].encode(), EXTRA_PMID.encode())


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        def start(patcher):
            self.addCleanup(patcher.stop)
            return patcher.start()

        temporary = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.out = self.data / "pubmed"
        self.state_path = self.out / "state.json"
        self.archive = self.out / "records-all.jsonl"
        self.opener = Mock()
        self.opener.open.side_effect = AssertionError("Unexpected HTTP request")
        self.http = start(patch("neuro_lit_triage.pubmed.build_opener", return_value=self.opener))
        start(patch("neuro_lit_triage.pubmed.time.sleep"))
        start(patch.dict(os.environ, {"NCBI_EMAIL": "contact@" + "example.test"}, clear=True))
        start(patch("neuro_lit_triage.pubmed._usable_contact_email", return_value=True))
        start(patch("neuro_lit_triage.__main__.DATA_DIR", self.data))

    def invoke(self, *args, code=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            if code:
                with self.assertRaises(SystemExit) as exc:
                    main(list(args))
                self.assertEqual(exc.exception.code, code, stderr.getvalue())
            else:
                main(list(args))
        return stdout.getvalue(), stderr.getvalue()

    def live(self, *args, code=0, query="bread[tiab]"):
        return self.invoke("fetch", "--incremental", "--query", query, "--out-dir", str(self.out), *args, code=code)

    def offline(self, *args, code=0, xml=EFETCH_FIXTURE):
        return self.invoke("fetch", "--offline", "--incremental", "--from-xml", str(xml),
                           "--out-dir", str(self.out), *args, code=code)

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def snapshot(self):
        return {path.name: path.read_bytes() for path in self.out.iterdir()}

    def assert_last_run(self, matched, listed, new, already_seen):
        run = self.state()["last_run"]
        timestamp = datetime.fromisoformat(run.pop("timestamp"))
        self.assertEqual(timestamp.utcoffset(), timedelta(0))
        self.assertEqual(run, dict(matched=matched, listed=listed, new=new, already_seen=already_seen))
        manifest = read_manifest(self.out)
        self.assertIs(manifest["incremental"], True)
        self.assertEqual((manifest["matched"], manifest["retrieved"], manifest["new"], manifest["already_seen"]),
                         (matched, new, new, already_seen))
        self.assertEqual(manifest["timestamp"], timestamp.isoformat())

    def test_live_first_repeat_and_one_new_pmid(self):
        def search_with_lock(url, **kwargs):
            self.assertTrue((self.out / ".fetch-in-progress").is_dir())
            return io.BytesIO(search_xml(PMIDS))

        self.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS)), io.BytesIO(EFETCH_XML)]
        self.assertEqual(self.live(), ("Matched 3 records, 0 already seen, fetched 3 new.\n", ""))
        self.assert_last_run(3, 3, 3, 0)
        manifest = read_manifest(self.out)
        original_state = self.state()
        self.assertEqual(original_state, dict(schema_version=1, mode="online", source=manifest["source"],
                                             last_run=original_state["last_run"], seen_pmids=PMIDS, judged_pmids=[]))
        self.assertEqual([record["pmid"] for record in read_jsonl(self.out / "public.jsonl")], PMIDS)
        self.assertEqual(read_jsonl(self.archive), parse_efetch(EFETCH_XML))
        first_batch = (self.out / "efetch-001.xml").read_bytes()

        self.opener.open.reset_mock(side_effect=True)
        self.opener.open.side_effect = search_with_lock
        self.assertEqual(self.live(), ("Matched 3 records, 3 already seen, fetched 0 new.\n", ""))
        self.opener.open.assert_called_once()
        self.assertTrue(urlsplit(self.opener.open.call_args.args[0]).path.endswith("/esearch.fcgi"))
        self.assert_last_run(3, 3, 0, 3)
        self.assertEqual(original_state, dict(self.state(), last_run=original_state["last_run"]))
        self.assertEqual((self.out / "records.jsonl").read_bytes(), b"")
        self.assertEqual((self.out / "public.jsonl").read_bytes(), b"")
        self.assertEqual((self.out / "efetch-001.xml").read_bytes(), first_batch)

        self.opener.open.reset_mock(side_effect=True)
        self.opener.open.side_effect = [io.BytesIO(search_xml([*PMIDS, EXTRA_PMID])), io.BytesIO(EXTRA_XML)]
        self.assertEqual(self.live(), ("Matched 4 records, 3 already seen, fetched 1 new.\n", ""))
        self.assert_last_run(4, 4, 1, 3)
        _, request = self.opener.open.call_args_list
        self.assertEqual(parse_qs(urlsplit(request.args[0]).query)["id"], [EXTRA_PMID])
        self.assertEqual([record["pmid"] for record in read_jsonl(self.out / "records.jsonl")], [EXTRA_PMID])
        self.assertEqual([record["pmid"] for record in read_jsonl(self.out / "public.jsonl")], [EXTRA_PMID])
        self.assertEqual([record["pmid"] for record in read_jsonl(self.archive)], [*PMIDS, EXTRA_PMID])
        self.assertEqual(self.state()["seen_pmids"], [*PMIDS, EXTRA_PMID])

    def test_live_truncation_and_missing_records_can_be_retried(self):
        self.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS, count=5)),
                                       io.BytesIO(b"<PubmedArticleSet/>")]
        stdout, stderr = self.live("--retmax", "3")
        self.assertIn("fetched 0 new", stdout)
        self.assertIn("results truncated by --retmax (3)", stderr)
        self.assertIn("new PMIDs beyond the current --retmax window", stderr)
        self.assertIn("fewer new records", stderr)
        self.assertEqual(self.state()["seen_pmids"], [])
        self.assert_last_run(5, 3, 0, 0)
        self.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS)), io.BytesIO(EFETCH_XML)]
        self.live()
        self.assertEqual(self.state()["seen_pmids"], PMIDS)

    def test_live_efetch_error_leaves_outputs_and_state_untouched(self):
        self.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS)), io.BytesIO(EFETCH_XML)]
        self.live()
        previous = self.snapshot()
        self.opener.open.side_effect = [io.BytesIO(search_xml([*PMIDS, EXTRA_PMID])), http_error(400)]
        _, stderr = self.live(code=1)
        self.assertIn("PubMed efetch failed (HTTP 400)", stderr)
        self.assertEqual(self.snapshot(), previous)

    def test_retry_after_state_write_failure_does_not_duplicate_archive(self):
        self.offline()
        previous = self.state_path.read_bytes()
        changed = self.root / "more.xml"
        changed.write_bytes(EXTRA_XML)
        with patch("neuro_lit_triage.pubmed.write_state", side_effect=OSError("Fictional state write failure")):
            self.offline(xml=changed, code=1)
        self.assertEqual(self.state_path.read_bytes(), previous)
        self.offline(xml=changed)
        self.assertEqual([record["pmid"] for record in read_jsonl(self.archive)], [*PMIDS, EXTRA_PMID])
        self.assertEqual(self.state()["seen_pmids"], [*PMIDS, EXTRA_PMID])

    def test_offline_repeats_and_accepts_changed_xml_provenance(self):
        self.assertEqual(self.offline(), ("Listed 3 records, 0 already seen, fetched 3 new.\n", ""))
        self.assertEqual(self.offline(), ("Listed 3 records, 3 already seen, fetched 0 new.\n", ""))
        self.assertEqual((self.out / "records.jsonl").read_bytes(), b"")
        self.assertEqual((self.out / "public.jsonl").read_bytes(), b"")
        changed = self.root / "more.xml"
        changed.write_bytes(EXTRA_XML)
        self.assertEqual(self.offline(xml=changed), ("Listed 3 records, 2 already seen, fetched 1 new.\n", ""))
        self.assert_last_run(None, 3, 1, 2)
        self.assertEqual(read_manifest(self.out)["source"]["xml_name"], changed.name)
        self.assertNotIn("source", self.state())
        self.assertEqual(self.state()["seen_pmids"], [*PMIDS, EXTRA_PMID])
        self.http.assert_not_called()

    def test_refuses_online_query_endpoint_or_mode_mismatch_unless_forced(self):
        self.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS)), io.BytesIO(EFETCH_XML)]
        self.live()
        previous = self.snapshot()
        config = self.root / "fetch.yaml"
        endpoint = urlunsplit(("https", "pubmed.example.test", "/eutils", "", ""))
        config.write_text(f"tool: neuro-lit-triage\ndatabase: pubmed\nbase_url: {endpoint}\n", encoding="utf-8")
        self.opener.open.reset_mock()
        for call in (lambda: self.live(code=1, query="flour"),
                     lambda: self.live("--config", str(self.root), code=1),
                     lambda: self.offline(code=1)):
            _, stderr = call()
            self.assertIn("Incremental state has a different mode or source", stderr)
            self.assertIn("--force", stderr)
            self.assertEqual(self.snapshot(), previous)
        self.opener.open.assert_not_called()
        self.opener.open.side_effect = [io.BytesIO(search_xml([]))]
        _, stderr = self.live("--force", query="flour")
        self.assertIn("starting fresh incremental state", stderr)
        self.assertEqual(self.state()["source"]["query"], "flour")
        self.assertEqual(self.state()["seen_pmids"], [])
        self.assertEqual(self.archive.read_bytes(), previous[self.archive.name])

    def test_invalid_state_is_refused_and_force_rebuilds_it(self):
        self.offline()
        valid = self.state()
        for invalid in (b"{", json.dumps(dict(valid, schema_version=True)).encode(),
                        json.dumps(dict(valid, judged_pmids=[1])).encode(),
                        json.dumps(dict(valid, last_run=dict(valid["last_run"], matched=5))).encode()):
            with self.subTest(invalid=invalid):
                self.state_path.write_bytes(invalid)
                previous = self.snapshot()
                _, stderr = self.offline(code=1)
                self.assertIn("unreadable, or invalid", stderr)
                self.assertEqual(self.snapshot(), previous)
        stdout, stderr = self.offline("--force")
        self.assertIn("starting fresh incremental state", stderr)
        self.assertIn("fetched 3 new", stdout)
        self.assertEqual(self.state()["seen_pmids"], PMIDS)
        self.assertEqual(len(read_jsonl(self.archive)), 3)

    def test_non_incremental_fetch_leaves_state_and_archive_alone(self):
        self.opener.open.side_effect = [io.BytesIO(search_xml(PMIDS)), io.BytesIO(EFETCH_XML)]
        self.live()
        previous, archive = self.state_path.read_bytes(), self.archive.read_bytes()
        self.opener.open.side_effect = [io.BytesIO(search_xml([]))]
        stdout, stderr = self.invoke("fetch", "--query", "bread[tiab]", "--out-dir", str(self.out))
        self.assertEqual(stdout, "Matched 0 records, retrieved 0.\n")
        self.assertIn("state.json is not updated without --incremental", stderr)
        self.assertEqual(self.state_path.read_bytes(), previous)
        self.assertEqual(self.archive.read_bytes(), archive)
        self.assertEqual((self.out / "efetch-001.xml").read_bytes(), EFETCH_XML)
        self.assertNotIn("incremental", read_manifest(self.out))

    def test_merge_skips_and_updates_state_only_after_success(self):
        self.offline()
        judgments = self.data / "bread.csv"
        output = self.data / "merged.jsonl"
        args = ["merge", "--config", str(ROOT / "configs/toy"), "--records", str(self.archive),
                "--judgments", str(judgments), "--out-judgments", str(output), "--state", str(self.state_path)]
        original_run = self.state()["last_run"]
        judgments.write_text(f"id,topic,R,use\n{PMIDS[0]},BK,3,\n", encoding="utf-8")
        self.invoke(*args)
        self.assertEqual([record["id"] for record in read_jsonl(output)], [PMIDS[0]])
        self.assertEqual(self.state()["judged_pmids"], [PMIDS[0]])

        previous = self.state_path.read_bytes()
        judgments.write_text(f"id,topic,R,use\n{PMIDS[0]},BK,3,\n{PMIDS[1]},ST,0,\n", encoding="utf-8")
        self.invoke(*args, code=1)
        self.assertEqual(self.state_path.read_bytes(), previous)
        self.assertEqual([record["id"] for record in read_jsonl(output)], [PMIDS[0]])

        judgments.write_text(f"id,topic,R,use\n{PMIDS[0]},BK,3,\n{PMIDS[1]},ST,3,\n", encoding="utf-8")
        _, stderr = self.invoke(*args)
        self.assertEqual(stderr.splitlines(), ["Skipped 1 already judged records.",
                                              f"Unmatched record ids: {json.dumps(PMIDS[2:])}",
                                              "Unmatched judgment ids: []"])
        self.assertEqual([record["id"] for record in read_jsonl(output)], [PMIDS[1]])
        self.assertEqual(self.state()["judged_pmids"], PMIDS[:2])
        self.assertEqual(self.state()["last_run"], original_run)
        self.offline()
        self.assertEqual(self.state()["judged_pmids"], PMIDS[:2])

    def test_merge_state_path_guard_and_invalid_state(self):
        self.offline()
        outside = self.root / "state.json"
        outside.write_bytes(b"{}")
        output = self.data / "merged.jsonl"
        args = ["merge", "--config", str(ROOT / "configs/toy"), "--records", str(self.archive),
                "--judgments", str(self.data / "bread.csv"), "--out-judgments", str(output)]
        _, stderr = self.invoke(*args, "--state", str(outside), code=1)
        self.assertIn("--state must resolve inside", stderr)
        _, stderr = self.invoke(*args, "--state", str(outside), "--force", code=1)
        self.assertIn("Incremental state is missing, unreadable, or invalid", stderr)
        self.assertEqual(outside.read_bytes(), b"{}")
        self.assertFalse(output.exists())
        lock = self.out / ".fetch-in-progress"
        lock.mkdir()
        _, stderr = self.invoke(*args, "--state", str(self.state_path), code=1)
        self.assertIn("locked by a fetch", stderr)
        self.assertTrue(lock.is_dir())

    def test_incremental_dry_run_is_rejected(self):
        _, stderr = self.invoke("fetch", "--dry-run", "--incremental", "--query", "bread", code=2)
        self.assertIn("--incremental cannot be used with --dry-run", stderr)
        self.http.assert_not_called()
