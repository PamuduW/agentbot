import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from src.skill_packaging import prepared_checkout
from src.skills_sources import SkillSourceEntry


class NativeSkillPackagingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.checkout = Path(temporary.name)

    def skill(self, name, body):
        path = self.checkout / "skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: Fixture\n---\n\n{body}\n")
        return path

    def source(self, name):
        return SkillSourceEntry(id="fixture", repo="Akindu23/my-agent-skills", skills=[name])

    def test_council_packages_native_routing_without_changing_upstream(self):
        path = self.skill("council", "Read [`references/task-workflow.md`](references/task-workflow.md).")
        support = path.parent / "references/task-workflow.md"
        support.parent.mkdir()
        original = "# Portable task / Agent spawn workflow\n\n## Enum / tool probe (required)\n\nLegacy routing.\n"
        support.write_text(original)
        with prepared_checkout(self.source("council"), self.checkout, "a" * 40) as prepared:
            output = prepared / "skills/council"
            routing = (output / "references/task-workflow.md").read_text()
            self.assertIn("collaboration.spawn_agent", routing)
            self.assertIn("available child slots", routing)
            self.assertIn("never invent", routing)
            receipt = json.loads((output / ".agentbot-packaging.json").read_text())
            self.assertEqual(
                hashlib.sha256(original.encode()).hexdigest(),
                receipt["inputs"]["skills/council/references/task-workflow.md"],
            )
        self.assertEqual(original, support.read_text())

    def test_specialists_are_batched_and_original_is_preserved(self):
        original = "4. **Specialists.** In **one** message, four parallel Task/Agent calls (each gets the package + council brief):"
        path = self.skill("council-code-review", original)
        before = path.read_text()
        with prepared_checkout(self.source("council-code-review"), self.checkout, None) as prepared:
            output = (prepared / "skills/council-code-review/SKILL.md").read_text()
            self.assertNotIn("four parallel Task/Agent calls", output)
            self.assertIn("all four specialists", output)
            self.assertIn("available child slots", output)
        self.assertEqual(before, path.read_text())

    def test_baseline_repairs_do_not_require_unauthorized_commits(self):
        path = self.skill("implement-plan", "\n".join([
            "repair the baseline, run `/commit-msg` on that repair only, then re-run verify.",
            "File changes from that fix go through `/commit-msg` before later steps, same gate as Fix first.",
        ]))
        before = path.read_text()
        with prepared_checkout(self.source("implement-plan"), self.checkout, None) as prepared:
            output = (prepared / "skills/implement-plan/SKILL.md").read_text()
            self.assertNotIn("run `/commit-msg` on that repair only", output)
            self.assertNotIn("go through `/commit-msg` before later steps", output)
            self.assertIn("explicit authorization for this task", output)
            self.assertIn("request_user_input_async", output)
        self.assertEqual(before, path.read_text())

    def test_unknown_specialist_or_commit_wording_stops_preparation(self):
        for name in ("council-code-review", "implement-plan"):
            with self.subTest(name=name):
                self.skill(name, "Upstream replaced this workflow.")
                with self.assertRaisesRegex(ValueError, "review its packaging"):
                    with prepared_checkout(self.source(name), self.checkout, None):
                        pass

    def test_unknown_council_routing_stops_preparation(self):
        path = self.skill("council", "New routing.")
        support = path.parent / "references/task-workflow.md"
        support.parent.mkdir()
        support.write_text("# Different native contract\n")
        with self.assertRaisesRegex(ValueError, "review its packaging"):
            with prepared_checkout(self.source("council"), self.checkout, None):
                pass
