import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    path = ROOT / "templates/github-workflows" / (name + ".yml")
    try:
        import yaml
    except ImportError:
        if not shutil.which("yq"):
            raise unittest.SkipTest("Install PyYAML or jq-based yq for workflow tests")
        return json.loads(subprocess.check_output(["yq", ".", str(path)]))
    return yaml.safe_load(path.read_text())


class TemplateTests(unittest.TestCase):
    def test_workflows(self):
        caller = workflow("on-beads-queue")
        self.assertEqual(caller["on"]["push"]["branches"], ["beads-queue"])
        for job, name in (("pages", "pages"), ("issues", "beads-sync")):
            self.assertEqual(caller["jobs"][job]["uses"],
                             f"OWNER/REPO/.github/workflows/{name}.yml@main")
            data = workflow(name)
            self.assertIn("workflow_call", data["on"])
            self.assertIn("workflow_dispatch", data["on"])
            self.assertTrue(data["name"])
            for spec in data["jobs"].values():
                self.assertTrue(spec["runs-on"])
                self.assertTrue(spec["steps"])
        pages = workflow("pages")["jobs"]
        self.assertEqual(pages["deploy"]["needs"], "build")
        self.assertEqual(pages["deploy"]["environment"]["name"], "github-pages")
        sync = workflow("beads-sync")["jobs"]
        self.assertIn("no-beads-on-main", sync)
        self.assertEqual(sync["sync"]["permissions"]["issues"], "write")

    def test_script_help(self):
        for script, option in (("render_queue", "--prs-json"),
                               ("sync_beads_to_github", "--check-only")):
            with self.subTest(script=script):
                help_text = subprocess.check_output(
                    [sys.executable, ROOT / "scripts" / (script + ".py"), "--help"],
                    text=True)
                for flag in ("--jsonl", "--repo", option):
                    self.assertIn(flag, help_text)
