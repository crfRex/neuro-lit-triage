import csv
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from neuro_lit_triage import pubmed_doi


ROOT = Path(__file__).resolve().parents[1]
CONTACT = "fixture@" + "synthetic-contact.fictional"
FAKE_KEY = "fictional-key"


def search(*pmids, count=None):
    ids = "".join(f"<Id>{pmid}</Id>" for pmid in pmids)
    return f"<eSearchResult><Count>{len(pmids) if count is None else count}</Count><IdList>{ids}</IdList></eSearchResult>".encode()


def articles(*entries):
    body = "".join(
        f"<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>"
        f"<ArticleTitle>Fictional Record</ArticleTitle><Abstract><AbstractText>{abstract}"
        f"</AbstractText></Abstract></Article></MedlineCitation><PubmedData><ArticleIdList>"
        f'<ArticleId IdType="doi">{doi}</ArticleId></ArticleIdList></PubmedData></PubmedArticle>'
        for pmid, doi, abstract in entries
    )
    return f"<PubmedArticleSet>{body}</PubmedArticleSet>".encode()


class PubmedDoiTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory(dir=ROOT)
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.data = self.root / "data"
        self.out = self.data / "doi"
        self.input = self.root / "input.csv"
        self.input.write_text("id,doi,extra\nrow-a,https://doi.org/10.0000/a,private-extra\n", encoding="utf-8")
        self.opener = Mock()
        for target, options in (
            ("neuro_lit_triage.evaluation.DATA_DIR", {"new": self.data}),
            ("neuro_lit_triage.pubmed.build_opener", {"return_value": self.opener}),
            ("neuro_lit_triage.pubmed.time.sleep", {}),
        ):
            guard = patch(target, **options)
            handle = guard.start()
            self.addCleanup(guard.stop)
            if target.endswith(".sleep"):
                self.sleep = handle
        env = patch.dict(os.environ, {"NCBI_EMAIL": CONTACT, "NCBI_API_KEY": FAKE_KEY}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.stdout, self.stderr = io.StringIO(), io.StringIO()

    def run_lookup(self, *extra, out=None):
        with redirect_stdout(self.stdout), redirect_stderr(self.stderr):
            return pubmed_doi.main(["--input", str(self.input), "--out-dir", str(out or self.out), *extra])

    def respond(self, *responses):
        self.opener.open.side_effect = [io.BytesIO(response) if isinstance(response, bytes) else response
                                        for response in responses]

    def snapshot(self):
        return {path.relative_to(self.out): path.read_bytes() for path in self.out.rglob("*") if path.is_file()}

    def test_statuses_normalization_requests_and_raw_responses(self):
        self.input.write_text(
            "id,doi,extra\n"
            "row-a, HTTPS://DOI.ORG/10.0000/A ,private-extra\n"
            "row-b,HTTP://DOI.ORG/10.0000/A,private-extra\n"
            "row-c,doi: 10.0000/C,private-extra\n"
            "row-d,10.0000/d,private-extra\n"
            "row-e,10.0000/e,private-extra\n"
            "row-f,10.0000/f,private-extra\n"
            "row-g,10.0000/g,private-extra\n"
            "row-h,   ,private-extra\n", encoding="utf-8-sig",
        )
        efetch = articles(("101", "10.0000/A", "Fictional abstract"), ("103", "10.0000/z", "Other abstract"))
        self.respond(search("101"), search(), search("111", "112", count=8), search("103"),
                     search("104"), search("105"), efetch, articles(("104", "10.0000/f", " ")))
        self.assertEqual(self.run_lookup("--batch-size", "2"), 0)

        params = [parse_qs(urlsplit(call.args[0]).query) for call in self.opener.open.call_args_list]
        self.assertEqual(len(params), 8)
        for param in params:
            self.assertEqual(param["email"], [CONTACT])
            self.assertEqual(param["api_key"], [FAKE_KEY])
            self.assertEqual(param["tool"], ["neuro-lit-triage"])
            self.assertEqual(param["retmode"], ["xml"])
        self.assertEqual([param["term"][0] for param in params[:6]],
                         [f'"10.0000/{suffix}"[doi]' for suffix in "acdefg"])
        self.assertTrue(all(param["retmax"] == ["5"] for param in params[:6]))
        self.assertEqual([param["id"][0] for param in params[6:]], ["101,103", "104,105"])
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(1 / 3,)] * 8)

        with (self.out / pubmed_doi.MATCHES).open(encoding="utf-8", newline="") as source:
            matches = list(csv.DictReader(source))
        self.assertEqual([row["status"] for row in matches],
                         ["matched", "matched", "not_found", "ambiguous", "doi_mismatch",
                          "no_abstract", "fetch_missing", "no_doi"])
        self.assertIn("111;112", matches[3]["note"])
        self.assertEqual(matches[6]["pmid"], "105")
        records = [json.loads(line) for line in (self.out / pubmed_doi.RECORDS).read_text().splitlines()]
        self.assertEqual([row["id"] for row in records], ["row-a", "row-b"])
        self.assertEqual(records[0]["doi"], "10.0000/a")
        self.assertEqual(records[0]["abstract"], "Fictional abstract")
        self.assertNotIn("extra", records[0])
        summary = json.loads((self.out / pubmed_doi.SUMMARY).read_text())
        self.assertEqual(summary["total"], 8)
        self.assertEqual(summary["counts"]["matched"], 2)
        self.assertEqual((self.out / "raw" / "efetch-001.xml").read_bytes(), efetch)
        self.assertIn("esearch-006.xml", summary["raw_files"])
        self.assertIn("matched: 2", self.stdout.getvalue())
        for content in self.snapshot().values():
            self.assertNotIn(CONTACT.encode(), content)
            self.assertNotIn(FAKE_KEY.encode(), content)
            self.assertNotIn(b"private-extra", content)

    def test_path_guard_and_existing_outputs(self):
        self.assertEqual(self.run_lookup(out=self.root / "outside"), 1)
        self.assertIn("must resolve inside", self.stderr.getvalue())
        self.opener.open.assert_not_called()
        self.respond(search())
        self.assertEqual(self.run_lookup(), 0)
        before = self.snapshot()
        self.assertEqual(self.run_lookup(), 1)
        self.assertEqual(self.opener.open.call_count, 1)
        self.assertEqual(self.snapshot(), before)

    def test_network_failure_leaves_no_new_files_and_preserves_previous_run(self):
        self.respond(search("101"), URLError("Fictional failure"))
        self.assertEqual(self.run_lookup(), 1)
        self.assertEqual(self.snapshot(), {})
        self.assertEqual(list(self.out.iterdir()), [])
        self.respond(search())
        self.assertEqual(self.run_lookup(), 0)
        before = self.snapshot()
        self.respond(search("101"), URLError("Fictional failure"))
        self.assertEqual(self.run_lookup("--force"), 1)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("error: PubMed efetch request failed", self.stderr.getvalue())

    def test_placeholder_email_is_refused_before_any_request(self):
        with patch.dict(os.environ, {"NCBI_EMAIL": "fixture@" + "example.test"}):
            self.assertEqual(self.run_lookup(), 1)
        self.assertIn("NCBI_EMAIL", self.stderr.getvalue())
        self.opener.open.assert_not_called()
        self.assertEqual(self.snapshot(), {})

    def test_empty_dois_make_no_requests(self):
        self.input.write_text("id,doi\nrow-a,doi:\n", encoding="utf-8")
        with patch.dict(os.environ, {"NCBI_EMAIL": "fixture@" + "example.test"}):
            self.assertEqual(self.run_lookup(), 0)
        self.opener.open.assert_not_called()
        self.assertEqual(json.loads((self.out / pubmed_doi.SUMMARY).read_text())["counts"]["no_doi"], 1)
