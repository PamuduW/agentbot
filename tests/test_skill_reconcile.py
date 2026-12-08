import tempfile
import unittest
from pathlib import Path


class SkillReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _config(self):
        from src.skills_sources import validate_skills_sources

        return validate_skills_sources(
            {
                "version": 1,
                "agents": ["codex"],
                "scope": "global",
                "sources": [
                    {"id": "explicit", "repo": "owner/explicit", "skills": ["alpha", "gone"]},
                    {"id": "wildcard", "repo": "owner/wildcard", "skills": "all"},
                ],
            }
        )

    def test_discover_checkout_skill_names_uses_frontmatter_or_directory(self) -> None:
        # From the module that defines it. Importing it through
        # src.skill_reconcile worked only while that module happened to import
        # it for a helper of its own, and broke when the helper was removed.
        from src.skill_catalog import discover_checkout_skills

        checkout = self.root / "checkout"
        (checkout / "nested" / "alpha").mkdir(parents=True)
        (checkout / "nested" / "alpha" / "SKILL.md").write_text(
            "---\nname: alpha-renamed\n---\n", encoding="utf-8"
        )
        (checkout / "beta").mkdir()
        (checkout / "beta" / "SKILL.md").write_text("# beta\n", encoding="utf-8")

        self.assertEqual(("alpha-renamed", "beta"), discover_checkout_skills(checkout))

    def test_build_plan_tracks_explicit_and_wildcard_deltas_stably(self) -> None:
        from src.skill_reconcile import build_reconcile_plan

        lock = {
            "skills": {
                "wild-old": {"source": "owner/wildcard"},
                "manual": {"source": "other/repo"},
            }
        }
        plan = build_reconcile_plan(
            self._config(),
            discovered={
                "explicit": ("alpha", "newly-discovered"),
                "wildcard": ("wild-new",),
            },
            lock=lock,
        )

        self.assertEqual(("explicit", "wildcard"), plan.updates)
        self.assertEqual(("wild-new",), plan.wildcard_additions)
        self.assertEqual(("wild-old",), plan.wildcard_removals)
        self.assertEqual(("gone",), plan.explicit_missing)
        self.assertEqual(("newly-discovered",), plan.explicit_discovered)
        self.assertEqual(
            ("explicit:gone:remove",), tuple(change.key for change in plan.manifest_changes)
        )
        self.assertNotIn("manual", plan.wildcard_removals)

    def test_unchanged_sources_produce_empty_plan(self) -> None:
        from src.skill_reconcile import build_reconcile_plan

        plan = build_reconcile_plan(
            self._config(),
            discovered={"explicit": ("alpha", "gone"), "wildcard": ("wild-live",)},
            lock={"skills": {"wild-live": {"source": "owner/wildcard"}}},
        )
        self.assertEqual((), plan.updates)
        self.assertEqual((), plan.wildcard_additions)
        self.assertEqual((), plan.wildcard_removals)
        self.assertEqual((), plan.explicit_missing)
        self.assertEqual((), plan.explicit_discovered)
        self.assertEqual((), plan.manifest_changes)

    def test_wildcard_exclusions_are_filtered_before_additions_are_planned(self) -> None:
        """Break caught: a source re-adds skills that install-time pruning just removed."""
        from src.skill_reconcile import build_reconcile_plan
        from src.skills_sources import validate_skills_sources

        config = validate_skills_sources(
            {
                "version": 1,
                "agents": ["codex"],
                "scope": "global",
                "sources": [
                    {
                        "id": "wildcard",
                        "repo": "owner/wildcard",
                        "skills": "all",
                        "exclude": ["alpha", "beta"],
                    }
                ],
            }
        )

        plan = build_reconcile_plan(
            config,
            discovered={"wildcard": ("alpha", "beta", "kept")},
            lock={"skills": {"kept": {"source": "owner/wildcard"}}},
        )

        self.assertEqual((), plan.updates)
        self.assertEqual((), plan.wildcard_additions)
        self.assertEqual((), plan.wildcard_removals)

    def test_manifest_removal_keeps_comments_and_layout(self) -> None:
        """Break caught: a YAML round trip deleted all 91 comments of the manifest."""
        from src.skill_reconcile import _manifest_after_removals

        manifest = self.root / "skills.sources.yaml"
        manifest.write_text(
            "# header comment\n"
            "version: 1\n"
            "sources:\n"
            "  - id: explicit\n"
            "    repo: owner/explicit\n"
            "    # why these two\n"
            "    skills:\n"
            "      - alpha\n"
            "      - gone  # upstream dropped it\n"
            "\n"
            "  - id: other\n"
            "    repo: owner/other\n"
            "    skills:\n"
            "      - gone\n"
            "    enabled: false\n",
            encoding="utf-8",
        )

        text = _manifest_after_removals(manifest, {("explicit", "gone"), ("other", "gone")})

        self.assertEqual(
            "# header comment\n"
            "version: 1\n"
            "sources:\n"
            "  - id: explicit\n"
            "    repo: owner/explicit\n"
            "    # why these two\n"
            "    skills:\n"
            "      - alpha\n"
            "\n"
            "  - id: other\n"
            "    repo: owner/other\n"
            "    skills: []\n"
            "    enabled: false\n",
            text,
        )

    def test_manifest_removal_edits_a_flow_list_in_place(self) -> None:
        from src.skill_reconcile import _manifest_after_removals

        manifest = self.root / "skills.sources.yaml"
        manifest.write_text(
            "version: 1\nsources:\n  - id: explicit\n    skills: [alpha, gone, \"keep\"]  # why\n",
            encoding="utf-8",
        )

        self.assertEqual(
            "version: 1\nsources:\n  - id: explicit\n    skills: [alpha, \"keep\"]  # why\n",
            _manifest_after_removals(manifest, {("explicit", "gone")}),
        )

    def test_manifest_removal_refuses_a_layout_it_cannot_edit(self) -> None:
        from src.skill_reconcile import ReconcileError, _manifest_after_removals

        manifest = self.root / "skills.sources.yaml"
        manifest.write_text(
            "version: 1\nsources:\n  - id: explicit\n    skills: [alpha,\n      gone]\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(ReconcileError, "remove gone from explicit by hand"):
            _manifest_after_removals(manifest, {("explicit", "gone")})


if __name__ == "__main__":
    unittest.main()
