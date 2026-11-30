import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ReadmeTests(unittest.TestCase):
    def test_quick_start_offline_commands(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        quick_start = readme.split("\n## 快速开始\n", 1)[1].split("\n## ", 1)[0]
        blocks = re.findall(r"^```sh\n(.*?)^```$", quick_start, re.MULTILINE | re.DOTALL)
        for block in blocks:
            for command in filter(str.strip, block.replace("\\\n", " ").splitlines()):
                self.assertRegex(command,
                                 r"^(mkdir -p data$|sed |PYTHONPATH=src python3 -m neuro_lit_triage (run|diff) )")

        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            checkout = Path(temporary)
            # The source path determines the CLI's allowed data/ root.
            shutil.copytree(ROOT / "src", checkout / "src", ignore=shutil.ignore_patterns("__pycache__"))
            for directory in ("configs", "fixtures"):
                (checkout / directory).mkdir()
                for example in ("toy", "demo_neuro"):
                    (checkout / directory / example).symlink_to(
                        ROOT / directory / example, target_is_directory=True,
                    )

            diffs = []
            for block in blocks:
                result = subprocess.run(
                    ["sh", "-eu", "-c", block], cwd=checkout, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                if result.stdout:
                    diffs.append(json.loads(result.stdout))

            for filename, keywords in (
                ("toy.ris", ("proofing", "breadTopic_BK", "breadRead_3", "breadMethod_CR")),
                ("demo_neuro.ris", ("release", "demoT_N02", "demoR2", "demoU_EP")),
            ):
                with self.subTest(filename=filename):
                    ris = (checkout / "data" / filename).read_text(encoding="utf-8").splitlines()
                    for keyword in keywords:
                        self.assertIn(f"KW  - {keyword}", ris)
            self.assertEqual(diffs, [
                [{"id": "toy-01", "fields": {"use": {"old": ["CR"], "new": []}}}],
                [{"id": "demo-01", "fields": {"use": {"old": ["CF", "EP"], "new": ["CF"]}}}],
            ])
