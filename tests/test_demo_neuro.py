import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from neuro_lit_triage.__main__ import main
from neuro_lit_triage.config import load_rules, load_taxonomy
from neuro_lit_triage.engine import correct
from neuro_lit_triage.judgments import load_judgments, read_jsonl, validate_judgment


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs" / "demo_neuro"
FIXTURES = ROOT / "fixtures" / "demo_neuro"
RULES = CONFIG / "rules.yaml"
JUDGMENTS = FIXTURES / "judgments.jsonl"
ABSTRACTS = FIXTURES / "abstracts.jsonl"


class DemoNeuroTests(unittest.TestCase):
    def setUp(self):
        self.taxonomy = load_taxonomy(CONFIG / "taxonomy.yaml")
        self.rules = load_rules(RULES, self.taxonomy)
        self.records = load_judgments(JUDGMENTS, self.taxonomy)

    def test_fictional_metadata_matches_judgments(self):
        abstracts = {record["id"]: record for _, record in read_jsonl(ABSTRACTS)}
        self.assertEqual(set(abstracts), {record["id"] for record in self.records})
        for record in self.records:
            with self.subTest(id=record["id"]):
                metadata = abstracts[record["id"]]
                self.assertIs(metadata["fictional"], True)
                self.assertTrue(metadata["title"].startswith("[FICTIONAL]"))
                self.assertTrue(metadata["doi"].startswith("10.5555/"))
                for field in ("title", "authors", "doi", "keywords"):
                    self.assertEqual(record[field], metadata[field])

    def test_rules_correct_the_fixed_judgments(self):
        expected = {
            "demo-01": {"topic": "N02", "alt": None, "R": 2, "use": ["CF", "EP"]},
            "demo-02": {"R": 4},
            "demo-03": {"R": 2},
            "demo-04": {"topic": "Z01", "alt": "N01", "use": ["CF"]},
            "demo-05": {"R": 1},
            "demo-06": {},
        }
        self.assertEqual({record["id"] for record in self.records}, set(expected))
        for record in self.records:
            with self.subTest(id=record["id"]):
                corrected = {**record, **expected[record["id"]]}
                self.assertEqual(correct(record, self.rules), corrected)

    def test_multiple_topics_can_keep_the_top_relevance_level(self):
        top_topics = set()
        for record in self.records:
            corrected = correct(dict(record, R=5), self.rules)
            if corrected["R"] == 5:
                top_topics.add(corrected["topic"])
        self.assertEqual(top_topics, {"N01", "N02", "N04"})

    def test_run_exports_demo_ris(self):
        golden = ROOT / "tests" / "fixtures" / "ris" / "demo_neuro.golden.ris"
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            output = Path(temporary) / "demo.ris"
            main(["run", "--config", str(CONFIG), "--judgments", str(JUDGMENTS),
                  "--out-ris", str(output), "--force"])
            self.assertEqual(output.read_bytes(), golden.read_bytes())

    def test_diff_detects_a_lower_badge_limit(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            candidate = Path(temporary) / "rules.yaml"
            candidate.write_text(RULES.read_text(encoding="utf-8").replace("  limit: 2\n", "  limit: 1\n"),
                                 encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                main(["diff", "--config", str(CONFIG), "--judgments", str(JUDGMENTS),
                      "--rules-old", str(RULES), "--rules-new", str(candidate)])
        self.assertEqual(json.loads(output.getvalue()), [
            {"id": "demo-01", "fields": {"use": {"old": ["CF", "EP"], "new": ["CF"]}}},
        ])

    def test_merge_joins_a_demo_csv_to_abstract_metadata(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            csv_path = Path(temporary) / "demo.csv"
            csv_path.write_text(
                "id,topic,alt,R,use,species,badge_primary_results,facts\n"
                "demo-04,N01,Z01,1,CF;EM;GM,DM;OI,CF;GM,\n"
                'demo-01,N01,N02,1,GM;EP;CF,DM,,"{""larval_nmj"":true,""primary_focus"":""release""}"\n',
                encoding="utf-8",
            )
            output = Path(temporary) / "merged.jsonl"
            with redirect_stderr(io.StringIO()):
                main(["merge", "--config", str(CONFIG), "--records", str(ABSTRACTS),
                      "--judgments", str(csv_path), "--out-judgments", str(output), "--force"])
            records = load_judgments(output, self.taxonomy)
        self.assertEqual([record["id"] for record in records], ["demo-01", "demo-04"])
        release, outlines = records
        self.assertEqual(release["title"], self.records[0]["title"])
        self.assertEqual(release["doi"], "10.5555/demo-neuro-01")
        self.assertTrue(release["abstract"].startswith("[FICTIONAL ABSTRACT]"))
        self.assertEqual(release["src"], "human")
        self.assertEqual(release["facts"], {"larval_nmj": True, "primary_focus": "release"})
        self.assertEqual(outlines["species"], ["DM", "OI"])
        self.assertEqual(outlines["badge_primary_results"], ["CF", "GM"])
        self.assertEqual(correct(release, self.rules)["topic"], "N02")
        self.assertEqual(correct(outlines, self.rules)["use"], ["CF"])

    def test_species_codes_are_validated_against_the_demo_taxonomy(self):
        codes = ["DM", "OI", "OT", "NONE"]
        self.assertCountEqual(self.taxonomy["species"], codes)
        validate_judgment(dict(self.records[0], species=codes), self.taxonomy)
        with self.assertRaisesRegex(ValueError, "species must be a list of configured codes"):
            validate_judgment(dict(self.records[0], species=["UNLISTED"]), self.taxonomy)
