import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

from neuro_lit_triage.__main__ import main
from neuro_lit_triage.config import load_taxonomy
from neuro_lit_triage.ris import render_ris


ROOT = Path(__file__).resolve().parents[1]
TOY = ROOT / "configs/toy"


class RisAuthorTests(unittest.TestCase):
    def test_author_lines_preserve_folded_names_and_skip_blanks(self):
        taxonomy = load_taxonomy(TOY / "taxonomy.yaml")
        record = {
            "id": "fictional-01", "title": "Fictional paper", "topic": "BK", "R": 3, "use": [],
            "authors": ["  Fictional\nCollective  ", "Example, Author One", "Example,", None, "", " \n\t"],
        }
        lines = render_ris([record], taxonomy).splitlines()
        self.assertEqual([line for line in lines if line.startswith("AU  -")], [
            "AU  - Fictional Collective",
            "AU  - Example, Author One",
            "AU  - Example,",
        ])


class ValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.config = self.directory / "config"
        shutil.copytree(TOY, self.config)
        self.judgments = self.directory / "judgments.jsonl"
        self.output = self.directory / "output.ris"
        self.output.write_text("previous output", encoding="utf-8")
        self.record = {"id": "fictional-01", "title": "Fictional bread experiment",
                       "topic": "BK", "R": 3, "use": []}
        self.write_judgment(self.record)

    def write_judgment(self, record):
        self.judgments.write_text("\n" + json.dumps(record) + "\n", encoding="utf-8")

    def write_species_config(self, yaml):
        taxonomy = (TOY / "taxonomy.yaml").read_text(encoding="utf-8")
        (self.config / "taxonomy.yaml").write_text(taxonomy + yaml, encoding="utf-8")

    def run_judgments(self):
        main(["run", "--config", str(self.config), "--judgments", str(self.judgments),
              "--out-ris", str(self.output), "--force"])

    def assert_cli_error(self, message):
        stderr = StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
            self.run_judgments()
        self.assertEqual(exc.exception.code, 1)
        self.assertTrue(stderr.getvalue().startswith("error: "), stderr.getvalue())
        self.assertIn(message, stderr.getvalue())
        self.assertEqual(self.output.read_text(encoding="utf-8"), "previous output")

    def test_malformed_json_reports_file_and_line(self):
        self.judgments.write_text('\n{"id":\n', encoding="utf-8")
        self.assert_cli_error(f"{self.judgments}:2: invalid JSON:")

    def test_required_judgment_fields(self):
        for field, message in {
            "id": "id must be a nonempty string",
            "title": "title must be a nonempty string",
            "topic": "topic must be a nonempty string",
            "R": "R must be an integer level in the taxonomy",
            "use": "use must be a list of known badge codes",
        }.items():
            with self.subTest(field=field):
                record = dict(self.record)
                del record[field]
                self.write_judgment(record)
                self.assert_cli_error(f"{self.judgments}:2: {message}")

    def test_unknown_judgment_codes_and_invalid_levels(self):
        for field, value, message in (
            ("topic", "UNKNOWN", "unknown topic: UNKNOWN"),
            ("alt", "UNKNOWN", "alt must be a known topic"),
            ("use", ["UNKNOWN"], "use must be a list of known badge codes"),
            ("badge_primary_results", ["UNKNOWN"], "badge_primary_results must be a list of known badge codes"),
            ("R", 9, "R must be an integer level in the taxonomy"),
            ("R", "3", "R must be an integer level in the taxonomy"),
            ("R", 3.0, "R must be an integer level in the taxonomy"),
            ("R", True, "R must be an integer level in the taxonomy"),
        ):
            with self.subTest(field=field, value=value):
                self.write_judgment(dict(self.record, **{field: value}))
                self.assert_cli_error(f"{self.judgments}:2: {message}")

    def test_optional_template_fields(self):
        for updates, message in (
            ({"why": None}, "why must be a nonempty string"),
            ({"why": ["fictional"]}, "why must be a nonempty string"),
            ({"why": " \t"}, "why must be a nonempty string"),
            ({"use": ["CR"], "why_use": 1}, "why_use must be a nonempty string"),
            ({"use": ["CR"], "why_use": None}, "why_use must be a nonempty string"),
            ({"why_use": "Fictional reason"}, "why_use must be null when use is empty"),
        ):
            with self.subTest(updates=updates):
                self.write_judgment(dict(self.record, **updates))
                self.assert_cli_error(f"{self.judgments}:2: {message}")

    def test_species_codes_from_taxonomy(self):
        self.write_species_config("species:\n  sp_b: Fictional B\n  sp_a: Fictional A\n")
        self.write_judgment(dict(self.record, species=["sp_a", "sp_c"]))
        self.assert_cli_error(f"{self.judgments}:2: species must be a list of configured codes: sp_a, sp_b")

        self.write_judgment(dict(self.record, species=["sp_a", "sp_b"]))
        self.run_judgments()
        self.assertIn("ID  - fictional-01", self.output.read_text(encoding="utf-8"))

    def test_species_codes_without_mapping(self):
        for value in (None, "sp_a", [1], [""], ["sp a"], ["sp/a"], ["类别"]):
            with self.subTest(value=value):
                self.write_judgment(dict(self.record, species=value))
                self.assert_cli_error(f"{self.judgments}:2: species must be a list of nonempty codes")

        self.write_judgment(dict(self.record, species=["sp_a", "sp-b2"]))
        self.run_judgments()
        self.assertIn("ID  - fictional-01", self.output.read_text(encoding="utf-8"))

    def test_empty_species_mapping(self):
        self.write_species_config("species: {}\n")
        self.write_judgment(dict(self.record, species=["sp_a"]))
        self.assert_cli_error(f"{self.judgments}:2: species must be a list of configured codes: (none configured)")

        self.write_judgment(dict(self.record, species=[]))
        self.run_judgments()
        self.assertIn("ID  - fictional-01", self.output.read_text(encoding="utf-8"))

    def test_csv_merge_preserves_species_codes(self):
        self.write_species_config("species:\n  sp_a: Fictional A\n  sp_b: Fictional B\n")
        csv_path = self.directory / "judgments.csv"
        csv_path.write_text("id,topic,R,species\nfictional-01,BK,3,sp_a; sp_b\n", encoding="utf-8")
        merged = self.directory / "merged.jsonl"
        with redirect_stderr(StringIO()):
            main(["merge", "--config", str(self.config), "--records", str(self.judgments),
                  "--judgments", str(csv_path), "--out-judgments", str(merged), "--force"])
        self.assertEqual(json.loads(merged.read_text(encoding="utf-8"))["species"], ["sp_a", "sp_b"])

    def test_unsafe_source_tags(self):
        for value in ("with space", "with\nnewline", "with/slash", "with:colon", "文献", 3):
            with self.subTest(value=value):
                self.write_judgment(dict(self.record, src=value))
                self.assert_cli_error(f"{self.judgments}:2: src must contain only ASCII")

    def test_invalid_taxonomy(self):
        path = self.config / "taxonomy.yaml"
        for content, message in (
            ("topics: [BK, ST]\n", "line 1: unsupported YAML syntax"),
            ("topics: {}\n", "expected exactly these fields: topics scale badges tags"),
            ("topics:\n  BK: {}\n  BK: {}\n", "line 3: duplicate key 'BK'"),
            ("badges:\n  CR: first\n  CR: second\n", "line 3: duplicate key 'CR'"),
        ):
            with self.subTest(message=message):
                path.write_text(content, encoding="utf-8")
                self.assert_cli_error(f"{path}: {message}")

    def test_invalid_species_config(self):
        for content, message in (
            ("species: []\n", "species must map codes to nonempty display names"),
            ("species: null\n", "species must map codes to nonempty display names"),
            ('species:\n  sp_a: " "\n', "species must map codes to nonempty display names"),
            ("species:\n  sp_a: 1\n", "species must map codes to nonempty display names"),
            ("species:\n  类别: Fictional A\n", "species codes must contain only ASCII"),
            ("species:\n  sp_a: Fictional A\n  sp_a: Fictional B\n", "duplicate key 'sp_a'"),
        ):
            with self.subTest(content=content):
                self.write_species_config(content)
                self.assert_cli_error(message)

    def test_invalid_rules(self):
        path = self.config / "rules.yaml"
        valid = path.read_text(encoding="utf-8")
        for content, message in (
            (valid.replace("redirects: {}\n", ""), "expected exactly these fields: redirects relevance badges"),
            (valid.replace("- CR", "- CR\n    - CR"), "badge priority must list every badge once"),
            (valid.replace("ST: 2", "ST: 2.0"), "caps must map known non-lowest topics to levels"),
        ):
            with self.subTest(message=message):
                path.write_text(content, encoding="utf-8")
                self.assert_cli_error(f"{path}: {message}")

    def test_unsafe_taxonomy_tag_components(self):
        path = self.config / "taxonomy.yaml"
        valid = path.read_text(encoding="utf-8")
        for original, replacement, message in (
            ("BK:", "面包:", "topic codes must contain only ASCII"),
            ("CR:", "徽章:", "badge codes must contain only ASCII"),
            ("breadTopic_", r'"bread\nTopic_"', "tag prefixes must be nonempty strings"),
        ):
            with self.subTest(message=message):
                path.write_text(valid.replace(original, replacement), encoding="utf-8")
                self.assert_cli_error(f"{path}: {message}")
