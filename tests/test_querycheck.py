import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit, urlunsplit

from neuro_lit_triage.__main__ import main
from neuro_lit_triage.config import load_pubmed_config
from neuro_lit_triage.pubmed import parse_esearch_query
from neuro_lit_triage.querycheck import check_query

from test_pubmed import ROOT, search_xml


ESEARCH_XML = b"""<eSearchResult>
    <Count>7</Count><IdList/>
    <QueryTranslation>bread[Title] AND flour[Title]</QueryTranslation>
    <ErrorList><PhraseNotFound>fictional loaf</PhraseNotFound><FieldNotFound>loaf</FieldNotFound></ErrorList>
    <WarningList><QuotedPhraseNotFound>toasted loaf</QuotedPhraseNotFound>
        <OutputMessage>Fictional warning.</OutputMessage></WarningList>
</eSearchResult>"""


class QueryCheckTests(unittest.TestCase):
    def test_good_queries(self):
        fields = ("tiab", "ti", "ab", "mh", "majr", "mesh", "sh", "tw", "all", "au", "ta", "dp", "pdat",
                  "edat", "crdt", "pt", "la", "pmid", "doi", "mhda", "lang", "jour", "Text Word", "MeSH Terms")
        for query in ("bread storage", 'bread* AND ("bread storage"[TIAB] OR flour[mh:noexp]) NOT toast',
                      '"bread and flour (bread [flour])"[tiab]', "bread AND (flour OR toast)[ti]", "bread and",
                      "and bread", " OR ".join(f"bread[{field}]" for field in fields), "bread " * 5000):
            with self.subTest(query=query[:100]):
                self.assertEqual(check_query(query), [])

    def test_findings_with_codes_and_character_positions(self):
        for query, level, code, position in (
            ("  ", "error", "empty-query", 0),
            ("(bread", "error", "unbalanced-parenthesis", 0),
            ("bread)", "error", "unbalanced-parenthesis", 5),
            (")(bread", "error", "unbalanced-parenthesis", 1),
            ("(bread[tiab)]", "error", "unbalanced-bracket", 6),
            ("bread[tiab", "error", "unbalanced-bracket", 5),
            ("bread]", "error", "unbalanced-bracket", 5),
            ('bread "storage', "error", "unbalanced-quote", 6),
            ('bread "', "error", "unbalanced-quote", 6),
            ("bread ( )", "error", "empty-parentheses", 6),
            ('bread " "', "error", "empty-quotes", 6),
            ("bread[ ]", "error", "empty-field-tag", 5),
            ("AND bread", "error", "misplaced-operator", 0),
            ("bread OR", "error", "misplaced-operator", 6),
            ("bread AND AND flour", "error", "misplaced-operator", 10),
            ("bread AND (NOT flour)", "error", "misplaced-operator", 11),
            ("(bread OR) flour", "error", "misplaced-operator", 7),
            ("パン and flour", "warning", "lowercase-operator", 3),
            ("bread or flour", "warning", "lowercase-operator", 6),
            ("bread not (flour)", "warning", "lowercase-operator", 6),
            ("bread[loaf]", "warning", "unknown-field-tag", 5),
            ("[tiab] bread", "error", "field-without-term", 0),
            ("bread AND [tiab] flour", "error", "field-without-term", 10),
            ('bread "flour*"', "warning", "quoted-wildcard", 6),
        ):
            with self.subTest(query=query, code=code):
                findings = [(kind, name, offset) for kind, name, _, offset in check_query(query)]
                self.assertIn((level, code, position), findings)

    def test_parse_esearch_query(self):
        self.assertEqual(parse_esearch_query(ESEARCH_XML), (7, "bread[Title] AND flour[Title]", [
            ("ErrorList", "PhraseNotFound", "fictional loaf"),
            ("ErrorList", "FieldNotFound", "loaf"),
            ("WarningList", "QuotedPhraseNotFound", "toasted loaf"),
            ("WarningList", "OutputMessage", "Fictional warning."),
        ]))
        self.assertEqual(parse_esearch_query(search_xml([])), (0, "", []))
        with self.assertRaisesRegex(ValueError, "missing or invalid Count"):
            parse_esearch_query(b"<eSearchResult><Count>-1</Count></eSearchResult>")


class QueryCheckCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config_path = self.root / "fetch.yaml"
        endpoint = urlunsplit(("https", "pubmed.example.test", "/eutils", "", ""))
        self.settings = f"tool: neuro-lit-triage\ndatabase: pubmed\nbase_url: {endpoint}\n"
        self.config_path.write_text(self.settings, encoding="utf-8")
        network = patch("neuro_lit_triage.pubmed.build_opener")
        self.addCleanup(network.stop)
        self.http = network.start()
        self.opener = Mock()
        self.opener.open.side_effect = AssertionError("Unexpected HTTP request")
        self.http.return_value = self.opener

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

    def test_cli_exit_codes_and_summary(self):
        stdout, stderr = self.invoke("check-query", "--query", "bread[tiab]")
        self.assertEqual(stdout, "Query check: 0 error(s), 0 warning(s).\n")
        self.assertEqual(stderr, "")
        stdout, _ = self.invoke("check-query", "--query", "bread and flour")
        self.assertIn("WARNING lowercase-operator 6: Boolean operators should be uppercase: AND.", stdout)
        self.assertIn("Query check: 0 error(s), 1 warning(s).", stdout)
        stdout, _ = self.invoke("check-query", "--config", str(self.root), "--query", "(bread", "--online", code=1)
        self.assertIn("ERROR unbalanced-parenthesis 0: Opening parenthesis has no closing parenthesis.", stdout)
        self.assertIn("Query check: 1 error(s), 0 warning(s).", stdout)
        self.http.assert_not_called()

    def test_config_query_and_cli_override(self):
        self.config_path.write_text(self.settings + "query: 'bread[tiab] OR flour[tiab]'\n", encoding="utf-8")
        self.assertEqual(load_pubmed_config(self.config_path)["query"], "bread[tiab] OR flour[tiab]")
        stdout, _ = self.invoke("check-query", "--config", str(self.root))
        self.assertEqual(stdout, "Query check: 0 error(s), 0 warning(s).\n")
        stdout, _ = self.invoke("fetch", "--dry-run", "--config", str(self.root))
        self.assertIn("Query: bread[tiab] OR flour[tiab]\n", stdout)
        stdout, _ = self.invoke("fetch", "--dry-run", "--config", str(self.root), "--query", "toast")
        self.assertIn("Query: toast\n", stdout)
        stdout, _ = self.invoke("check-query", "--config", str(self.root), "--query", "toast or bread")
        self.assertIn("WARNING lowercase-operator", stdout)
        for bad_value in ("''", "'  '", "123", "false", "null"):
            with self.subTest(value=bad_value):
                self.config_path.write_text(self.settings + f"query: {bad_value}\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "query must be a nonempty string"):
                    load_pubmed_config(self.config_path)
        self.http.assert_not_called()

    def test_online_gets_count_translation_and_messages_without_writing_files(self):
        self.config_path.write_text(self.settings + "query: bread\n", encoding="utf-8")
        self.opener.open.side_effect = [io.BytesIO(ESEARCH_XML)]
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        email = "contact@" + "example.test"
        key = "demo-key"
        working_dir = Path.cwd()
        try:
            os.chdir(self.root)
            with patch.dict(os.environ, {"NCBI_EMAIL": email, "NCBI_API_KEY": key}, clear=True), \
                 patch("neuro_lit_triage.pubmed._usable_contact_email", return_value=True) as contact_check, \
                 patch("neuro_lit_triage.__main__.DATA_DIR", self.root / "data"):
                stdout, stderr = self.invoke("check-query", "--config", ".", "--online",
                                             "--query", "bread and flour")
        finally:
            os.chdir(working_dir)
        contact_check.assert_called_once_with(email)
        self.opener.open.assert_called_once()
        url = urlsplit(self.opener.open.call_args.args[0])
        self.assertEqual(url.path, "/eutils/esearch.fcgi")
        params = parse_qs(url.query)
        self.assertEqual(params.pop("api_key"), [key])
        self.assertEqual(params, dict(db=["pubmed"], tool=["neuro-lit-triage"], email=[email],
                                      term=["bread and flour"], retmax=["0"], retmode=["xml"]))
        self.assertEqual(stderr, "")
        self.assertIn("WARNING lowercase-operator", stdout)
        self.assertIn("Hit count: 7\nQuery translation: bread[Title] AND flour[Title]\n", stdout)
        self.assertIn("ErrorList/PhraseNotFound: fictional loaf\n", stdout)
        self.assertIn("ErrorList/FieldNotFound: loaf\n", stdout)
        self.assertIn("WarningList/QuotedPhraseNotFound: toasted loaf\n", stdout)
        self.assertIn("WarningList/OutputMessage: Fictional warning.\n", stdout)
        self.assertNotIn(email, stdout)
        self.assertNotIn(key, stdout)
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)

    def test_live_fetch_and_dry_run_abort_on_errors_before_http(self):
        out = self.root / "data"
        for flags in (("--out-dir", str(out), "--force"), ("--dry-run",)):
            with self.subTest(flags=flags):
                stdout, stderr = self.invoke("fetch", "--config", str(self.root), "--query", "(bread", *flags, code=1)
                self.assertEqual(stdout, "")
                self.assertIn("ERROR unbalanced-parenthesis", stderr)
                self.assertIn("Query check failed", stderr)
        self.http.assert_not_called()
        self.assertFalse(out.exists())

    def test_live_fetch_uses_config_query_and_continues_on_warnings(self):
        self.config_path.write_text(self.settings + "query: bread and flour\n", encoding="utf-8")
        self.opener.open.side_effect = [io.BytesIO(search_xml([]))]
        with patch.dict(os.environ, {"NCBI_EMAIL": "contact@" + "example.test"}, clear=True), \
             patch("neuro_lit_triage.pubmed._usable_contact_email", return_value=True):
            stdout, stderr = self.invoke("fetch", "--config", str(self.root), "--out-dir", str(self.root / "data"),
                                         "--force")
        self.opener.open.assert_called_once()
        self.assertEqual(parse_qs(urlsplit(self.opener.open.call_args.args[0]).query)["term"], ["bread and flour"])
        self.assertEqual(stdout, "Matched 0 records, retrieved 0.\n")
        self.assertIn("WARNING lowercase-operator 6", stderr)
