from __future__ import annotations

import unittest

from ruamel.yaml import YAML

from core.layout import ROOT


class WorkflowTests(unittest.TestCase):
    def test_workflows_are_valid_yaml_and_start_only_when_requested(self):
        parser = YAML(typ="safe")
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            with self.subTest(workflow=path.name):
                workflow = parser.load(path.read_text(encoding="utf-8"))
                self.assertEqual(set(workflow["on"]), {"workflow_dispatch"})
                for job in workflow["jobs"].values():
                    for step in job.get("steps", []):
                        if "run" in step:
                            self.assertIsInstance(step["run"], str)


if __name__ == "__main__":
    unittest.main()
