"""Bounded, diverse retrieval over a synthetic vault where one project dominates."""

from __future__ import annotations

import errno
import json
import os
import re
import tempfile
import unittest
from collections import Counter
from datetime import date
from pathlib import Path
from unittest.mock import patch

from src import memory
from src import memory_retrieve as retrieve
from tests.support import run_cli_main
from tests.test_memory import FAKE_GITHUB_TOKEN, VaultFixture, _tree_digest, note, v3, v3_vault

TODAY = date(2026, 9, 30)
HOT = "hot"
OTHERS = ("alpha", "beta", "gamma")


def uid(index: int) -> str:
    return f"{index:08x}-0000-4000-8000-000000000000"


def body(topic: str, index: int) -> str:
    return f"## Notes\n\nThe {topic} deploy pipeline lesson number {index}.\nMore detail about caching.\n"


class Corpus:
    """150 records: 85% in one hot project, plus global, shared, and three small projects."""

    def __init__(self, root: Path) -> None:
        self.vault = VaultFixture(root)
        registry = []
        for index, project in enumerate((HOT, *OTHERS), start=500):
            registry.append(
                {"id": uid(index), "origin": f"github.com/me/{project}", "folder": project}
            )
            self.vault.write(
                f"projects/{project}/project.md",
                note(
                    v3("project", uid(index), "project", title=f"{project} hub", projects=[project])
                ),
            )
        self.vault.write(".meta/projects.json", json.dumps({"projects": registry}))
        self.vault.write(
            "core/user/preferences.md",
            note(
                v3("preference", uid(1), "global", title="Working preferences"), body("global", 1)
            ),
        )
        index = 10
        for n in range(128):  # 128 / 150 is about 85% of writes
            index += 1
            self.vault.write(
                f"projects/{HOT}/notes/r{n:03}.md",
                note(
                    v3(
                        "project",
                        uid(index),
                        "project",
                        title=f"Hot record {n} {'x' * (n % 7)}",
                        projects=[HOT],
                        date=f"2026-{1 + n % 9:02}-{1 + n % 27:02}",
                    ),
                    body("hot", n),
                ),
            )
        for project in OTHERS:
            for n in range(4):
                index += 1
                self.vault.write(
                    f"projects/{project}/notes/r{n}.md",
                    note(
                        v3(
                            "project",
                            uid(index),
                            "project",
                            title=f"{project} record {n}",
                            projects=[project],
                        ),
                        body(project, n),
                    ),
                )
        for n in range(6):
            index += 1
            self.vault.write(
                f"core/lessons/shared-{n}.md",
                note(
                    v3("lesson", uid(index), "shared", title=f"Shared pattern {n} about deploys"),
                    body("shared", n),
                ),
            )
        for n in range(3):
            index += 1
            self.vault.write(
                f"core/decisions/global-{n}.md",
                note(
                    v3("decision", uid(index), "global", title=f"Global decision {n}"),
                    body("global", n),
                ),
            )
        # Lifecycle exclusions.
        self.vault.write(
            "core/lessons/expired.md",
            note(
                v3(
                    "lesson",
                    uid(900),
                    "global",
                    title="Expired deploy advice",
                    valid_until="2026-09-29",
                ),
                body("expired", 0),
            ),
        )
        self.vault.write(
            "core/lessons/superseded.md",
            note(
                v3(
                    "lesson",
                    uid(901),
                    "global",
                    title="Superseded deploy advice",
                    status="superseded",
                ),
                body("old", 0),
            ),
        )
        self.vault.write(
            "core/lessons/retired.md",
            note(
                v3("lesson", uid(902), "global", title="Retired deploy advice", status="retired"),
                body("retired", 0),
            ),
        )
        self.root = self.vault.root


class RetrieveTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.corpus = Corpus(Path(cls._tmp.name) / "v")
        cls.root = cls.corpus.root

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def search(self, query: str = "deploy pipeline", **request: object) -> retrieve.Retrieval:
        limit = int(request.pop("limit", retrieve.SEARCH_DEFAULT))  # type: ignore[call-overload]
        return retrieve.search(
            self.root, query, retrieve.Request(**request), limit=limit, today=TODAY
        )  # type: ignore[arg-type]


class ScopeAndLifecycleTests(RetrieveTestCase):
    def test_the_corpus_validates_and_is_dominated_by_one_project(self) -> None:
        report = memory.validate(self.root)
        self.assertEqual([], report.findings)
        canonical = [r for r in report.records if not r.draft]
        hot = sum(1 for r in canonical if HOT in r.projects)
        self.assertGreaterEqual(hot / len(canonical), 0.8)

    def test_no_project_means_global_and_shared_only(self) -> None:
        result = self.search()
        self.assertTrue(result.hits)
        self.assertEqual({"global", "shared"}, {hit.pool for hit in result.hits})
        self.assertGreater(result.excluded.get("scope", 0), 0)

    def test_a_named_project_is_capped_and_global_shared_survive(self) -> None:
        result = self.search(project=HOT)
        pools = Counter(hit.pool for hit in result.hits)
        self.assertLessEqual(pools["project"], retrieve.TARGET_PROJECT_SLOTS)
        self.assertGreaterEqual(pools["global"], 1)
        self.assertGreaterEqual(pools["shared"], 1)
        self.assertLessEqual(len(result.hits), retrieve.SEARCH_DEFAULT)
        # Another project's records never leak into a single-project request.
        self.assertTrue(all(set(hit.record.projects) <= {HOT} for hit in result.hits))

    def test_cross_project_takes_one_per_project_first(self) -> None:
        result = self.search(cross_project=True, limit=10)
        projects = Counter(hit.record.projects[0] for hit in result.hits if hit.pool == "other")
        self.assertEqual(set(OTHERS) | {HOT}, set(projects))
        self.assertTrue(all(count == 1 for count in projects.values()))

    def test_lifecycle_exclusions_and_history(self) -> None:
        normal = {hit.record.path for hit in self.search("advice", limit=50).hits}
        self.assertFalse(
            normal
            & {"core/lessons/expired.md", "core/lessons/superseded.md", "core/lessons/retired.md"}
        )
        history = self.search("advice", history=True, limit=50)
        labels = {hit.record.path: hit.labels for hit in history.hits}
        self.assertEqual(("expired",), labels["core/lessons/expired.md"])
        self.assertEqual(("superseded",), labels["core/lessons/superseded.md"])
        self.assertEqual(("retired",), labels["core/lessons/retired.md"])

    def test_query_search_is_not_limited_to_the_recent_pool(self) -> None:
        result = self.search("record", project=HOT, limit=100)
        self.assertNotIn("cold", result.excluded)
        self.assertLessEqual(len(result.hits), retrieve.SEARCH_MAX)
        oldest = min(
            (r for r in memory.validate(self.root).records if HOT in r.projects),
            key=lambda r: (r.date, r.path),
        )
        historical = retrieve.search(
            self.root,
            oldest.title,
            retrieve.Request(project=HOT),
            limit=100,
            today=TODAY,
        )
        self.assertIn(oldest.path, [hit.record.path for hit in historical.hits])
        self.assertTrue((self.root / oldest.path).exists())

    def test_old_unique_fact_is_found_without_enabling_history(self) -> None:
        oldest = min(
            (
                r
                for r in memory.validate(self.root).records
                if r.path.startswith(f"projects/{HOT}/notes/")
            ),
            key=lambda r: (r.date, r.path),
        )
        path = self.root / oldest.path
        original = path.read_text()
        self.addCleanup(path.write_text, original)
        path.write_text(original + "\nUnique durable fact: kestrelamber782.\n")
        result = self.search("kestrelamber782", project=HOT, limit=3)
        self.assertEqual([oldest.id], [hit.record.id for hit in result.hits])

    def test_non_ascii_facts_are_found_by_their_own_words(self) -> None:
        records = [
            r
            for r in memory.validate(self.root).records
            if r.path.startswith(f"projects/{HOT}/notes/")
        ]
        facts = (
            "受付の挨拶は「いらっしゃいませ」です。",
            "Офис в Москве открыт.",
            "Plat signature : crème brûlée.",
            "කොළඹ කාර්යාලය විවෘතයි.",
        )
        for record, fact in zip(records, facts, strict=False):
            path = self.root / record.path
            original = path.read_text()
            self.addCleanup(path.write_text, original)
            path.write_text(original + f"\n{fact}\n")
        for record, query in zip(
            records, ("いらっしゃいませ", "москве", "creme brulee", "කොළඹ"), strict=False
        ):
            with self.subTest(query=query):
                result = self.search(query, project=HOT, limit=3)
                self.assertEqual([record.id], [hit.record.id for hit in result.hits])

    def test_ascii_terms_are_unchanged_by_unicode_tokenizing(self) -> None:
        for text in ("MEMORY_DATE fr-CA v3.12 node-22 a_b", "Deploy Pipeline, lesson 7!"):
            with self.subTest(text=text):
                self.assertEqual(set(re.findall(r"[a-z0-9]+", text.lower())), retrieve._terms(text))
        self.assertEqual({"naïve", "naive"}, retrieve._terms("NAÏVE"))
        self.assertEqual({"strasse"}, retrieve._terms("STRASSE") & retrieve._terms("Straße"))
        self.assertEqual({"東京", "京駅"}, retrieve._terms("東京駅"))
        self.assertEqual({"file"}, retrieve._terms("ﬁle"))

    def test_filters_and_provenance(self) -> None:
        result = self.search(project=HOT, kind="decision")
        self.assertTrue(result.hits)
        self.assertEqual({"decision"}, {hit.record.type for hit in result.hits})
        pointer = result.hits[0].pointer()
        self.assertEqual(
            {"id", "path", "type", "kind", "status", "date", "scope", "projects", "tags", "labels"},
            set(pointer),
        )
        self.assertTrue(
            all(len(hit.excerpt) <= retrieve.EXCERPT_MAX for hit in self.search(limit=50).hits)
        )

    def test_bad_requests_fail(self) -> None:
        with self.assertRaises(memory.MemoryRequestError):
            self.search("x" * (retrieve.QUERY_MAX + 1))
        # No query is the index: headers, newest first, nothing ranked by words.
        for query in ("", " "):
            with self.subTest(query=repr(query)):
                listed = self.search(query, limit=50).hits
                self.assertTrue(listed)
                self.assertTrue(all(hit.excerpt == "" and hit.score == 0 for hit in listed))
        for request in ({"project": "../etc"}, {"project": HOT, "cross_project": True}):
            with self.subTest(request=request), self.assertRaises(memory.MemoryVaultError):
                self.search(**request)


class ShowTests(RetrieveTestCase):
    def test_show_enforces_scope_and_paths(self) -> None:
        hit, text = retrieve.show(self.root, "core/decisions/global-0.md", retrieve.Request())
        self.assertIn("deploy pipeline", text)
        self.assertEqual("core/decisions/global-0.md", hit.record.path)
        with self.assertRaises(memory.MemoryVaultError):
            retrieve.show(self.root, f"projects/{HOT}/notes/r000.md", retrieve.Request())
        with self.assertRaises(memory.MemoryVaultError):
            retrieve.show(
                self.root, f"projects/{HOT}/notes/r000.md", retrieve.Request(project="alpha")
            )
        retrieve.show(self.root, f"projects/{HOT}/notes/r000.md", retrieve.Request(project=HOT))
        for bad in (
            "../x.md",
            "drafts/README.md",
            "templates/lesson.md",
            ".meta/vault.json",
            "missing.md",
        ):
            with self.subTest(bad), self.assertRaises(memory.MemoryVaultError):
                retrieve.show(self.root, bad, retrieve.Request(cross_project=True))

    def test_show_is_bounded(self) -> None:
        _, text = retrieve.show(
            self.root, "core/decisions/global-0.md", retrieve.Request(), max_bytes=10
        )
        self.assertEqual(10, len(text.encode("utf-8")))


class BriefTests(RetrieveTestCase):
    def test_brief_respects_budget_and_project_share(self) -> None:
        for budget in (400, 800, 1200, 5000):
            with self.subTest(budget=budget):
                result = retrieve.brief(
                    self.root, retrieve.Request(project=HOT), tokens=budget, today=TODAY
                )
                self.assertLessEqual(result.tokens, min(budget, retrieve.BRIEF_MAX_TOKENS))
                self.assertLessEqual(result.budget, retrieve.BRIEF_MAX_TOKENS)
                project_tokens = sum(
                    retrieve.estimate_tokens(retrieve._item_text(self.root, hit))
                    for hit in result.items
                    if hit.pool == "project"
                )
                self.assertLessEqual(project_tokens, result.budget * retrieve.PROJECT_SHARE + 1)
                pools = {hit.pool for hit in result.items}
                self.assertTrue({"global", "shared"} <= pools)
                for hit in result.items:
                    self.assertIn(hit.record.path, result.text)

    def test_a_mixed_brief_is_not_dominated(self) -> None:
        result = retrieve.brief(self.root, retrieve.Request(cross_project=True), today=TODAY)
        share = sum(1 for hit in result.items if HOT in hit.record.projects) / len(result.items)
        self.assertLess(share, 0.8)
        self.assertTrue(any(hit.pool in {"global", "shared"} for hit in result.items))

    def test_brief_excludes_lifecycle_states_and_is_disposable(self) -> None:
        before = _tree_digest(self.root)
        result = retrieve.brief(self.root, retrieve.Request(), today=TODAY)
        self.assertEqual(before, _tree_digest(self.root))
        for path in (
            "core/lessons/expired.md",
            "core/lessons/superseded.md",
            "core/lessons/retired.md",
        ):
            self.assertNotIn(path, result.text)
        self.assertIn("the files are the authority", result.text)


class BriefLeadTests(unittest.TestCase):
    def test_short_reserves_leave_room_for_a_longer_preference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = v3_vault(Path(tmp) / "v")
            with (vault.root / "core/user/preferences.md").open("a") as stream:
                stream.write("word " * 170 + "Keep the changelog concise.\n")
            result = retrieve.brief(vault.root, retrieve.Request(project="alpha"), today=TODAY)
            self.assertIn("Keep the changelog concise.", result.text)
            self.assertLessEqual(result.tokens, 800)

    def test_crowded_brief_keeps_preferences_context_and_lesson_in_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = v3_vault(Path(tmp) / "v")
            entries = {
                "core/user/preferences.md": "Prefer focused diffs.",
                "core/user/profile.md": "Newer profile.",
                "core/decisions/2026-09-27-shared.md": "Shared decision.",
                "projects/alpha/active-context.md": "Finish the renderer.",
                "projects/alpha/lessons/2026-09-27-l.md": "Rebuild the cache.",
            }
            for path, lead in entries.items():
                file = vault.root / path
                with file.open("a") as stream:
                    stream.write(lead + " Details." * 200 + "\n")
            profile = vault.root / "core/user/profile.md"
            profile.write_text(profile.read_text().replace("2026-09-27", "2026-09-29"))
            self.assertEqual([], memory.validate(vault.root).findings)
            req = retrieve.Request(project="alpha")
            result = retrieve.brief(vault.root, req, today=TODAY)
            for path, lead in entries.items():
                self.assertIn(lead, result.text)
                self.assertIn(path, result.text)
            self.assertLessEqual(result.tokens, 800)
            self.assertEqual(result.tokens, retrieve.estimate_tokens(result.text))
            eligible, _ = retrieve.candidates(vault.root, req, today=TODAY)
            self.assertEqual(len(eligible), len(result.items) + result.omitted)
            unscoped = retrieve.brief(vault.root, retrieve.Request(), today=TODAY)
            self.assertNotIn("projects/alpha/", unscoped.text)
            self.assertIn("Prefer focused diffs.", unscoped.text)

    def test_the_brief_reads_past_a_one_line_preamble(self) -> None:
        # 2026-09-29: the preferences record opens with one sentence, and the
        # brief showed that sentence and none of the preferences under it.
        with tempfile.TemporaryDirectory() as tmp:
            vault = VaultFixture(Path(tmp) / "v")
            body = "# Working preferences\n\nPolicy outranks this file.\n\n- Keep it simple.\n"
            vault.write(
                "core/lessons/prefs.md",
                note(v3("lesson", uid(1), "global", title="Prefs"), body),
            )
            text = retrieve.brief(vault.root, retrieve.Request(), today=TODAY).text
            self.assertIn("Policy outranks this file. - Keep it simple.", text)
            self.assertNotIn("# Working preferences", text)

    def test_a_long_record_is_cut_at_a_word_and_marked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = VaultFixture(Path(tmp) / "v")
            vault.write(
                "core/lessons/long.md",
                note(v3("lesson", uid(2), "global", title="Long"), "word " * 400 + "\n"),
            )
            text = retrieve.brief(vault.root, retrieve.Request(), today=TODAY).text
            lead = text.split("core/lessons/long.md", 1)[1]
            self.assertTrue(lead.rstrip().endswith("word …"))


class SearchEvidenceTests(unittest.TestCase):
    def test_compound_tags_are_searchable_but_filters_remain_exact(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = VaultFixture(Path(tmp) / "v")
            vault.write(
                "core/lessons/test.md", note(v3("lesson", uid(1), "global", tags=["build-cache"]))
            )
            result = retrieve.search(vault.root, "build cache", retrieve.Request())
            self.assertEqual([4], [h.score for h in result.hits])
            self.assertFalse(
                retrieve.search(vault.root, "cache", retrieve.Request(tag="cache")).hits
            )

    def test_best_matching_line_shows_late_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = VaultFixture(Path(tmp) / "v")
            vault.write(
                "core/lessons/test.md",
                note(
                    v3("lesson", uid(1), "global"),
                    "Deploy overview\n" + "intro " * 200 + "Déploy timeout" + " detail" * 150,
                ),
            )
            (hit,) = retrieve.search(vault.root, "deploy timeout", retrieve.Request()).hits
            self.assertEqual(2, hit.line)
            self.assertIn("Déploy timeout", hit.excerpt)
            self.assertLessEqual(len(hit.excerpt), retrieve.EXCERPT_MAX)

    def test_show_labels_review_due_like_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = VaultFixture(Path(tmp) / "v")
            path = "core/lessons/test.md"
            vault.write(path, note(v3("lesson", uid(1), "global", review_after="2026-09-28")))
            with patch.object(retrieve, "utc_today", return_value=TODAY):
                hit, _ = retrieve.show(vault.root, path, retrieve.Request())
            self.assertIn("review due", hit.labels)


class UnsafeRecordTests(unittest.TestCase):
    def test_a_record_with_a_secret_or_a_bad_file_is_never_returned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = VaultFixture(Path(tmp) / "v")
            vault.write(
                "core/lessons/leak.md",
                note(
                    v3("lesson", uid(1), "global", title="Deploy leak"),
                    f"deploy {FAKE_GITHUB_TOKEN}\n",
                ),
            )
            vault.write(
                "core/lessons/ok.md",
                note(v3("lesson", uid(2), "global", title="Deploy ok"), "deploy fine\n"),
            )
            (vault.root / "core/lessons/link.md").symlink_to(vault.root / "core/lessons/ok.md")
            result = retrieve.search(vault.root, "deploy", retrieve.Request(), today=TODAY)
            self.assertEqual(["core/lessons/ok.md"], [hit.record.path for hit in result.hits])
            self.assertNotIn(FAKE_GITHUB_TOKEN, json.dumps(retrieve.search_json(result)))
            with self.assertRaises(memory.MemoryVaultError):
                retrieve.show(vault.root, "core/lessons/leak.md", retrieve.Request())
            self.assertNotIn(
                FAKE_GITHUB_TOKEN, retrieve.brief(vault.root, retrieve.Request(), today=TODAY).text
            )


class RetrieveCliTests(RetrieveTestCase):
    def test_profile_index_filter(self):
        self.corpus.vault.write("core/user/profile.md", note(v3("profile", uid(777), "global")))
        self.addCleanup((self.root / "core/user/profile.md").unlink)
        rc, out = self._cli("memory", "search", "--type", "profile", "--json")
        self.assertEqual(0, rc)
        self.assertEqual(["profile"], [row["kind"] for row in json.loads(out)["results"]])

    def test_optional_refresh_failure_does_not_block_valid_recall(self) -> None:
        for code in (errno.EROFS, errno.EACCES):
            for command in (
                ("search", "deploy"),
                ("brief",),
                ("show", "core/decisions/global-0.md"),
            ):
                with (
                    self.subTest(code=code, command=command),
                    patch(
                        "src.memory_autosync.before_read", side_effect=OSError(code, "synthetic")
                    ),
                ):
                    rc, stdout = self._cli("memory", *command, "--json")
                    self.assertEqual(0, rc, stdout)
                    payload = json.loads(stdout)
                    self.assertEqual("degraded", payload["refresh"]["state"])
                    self.assertTrue(payload["refresh"]["local_only"])
                    self.assertNotIn("synthetic", json.dumps(payload["refresh"]))

    def test_refresh_offline_is_reported_without_claiming_current(self) -> None:
        with patch("src.memory_autosync.before_read", return_value={"state": "offline"}):
            rc, stdout = self._cli("memory", "brief", "--json")
        self.assertEqual(0, rc)
        self.assertEqual("offline", json.loads(stdout)["refresh"]["reason"])

    def test_refresh_timestamp_write_failure_falls_back_to_local_recall(self) -> None:
        from src.memory_sync import SyncResult

        # The class shares one vault; an earlier real refresh may have stamped
        # an attempt, which would make this read "not due" and skip the write.
        (self.root / ".git/agentbot-memory/last-sync.json").unlink(missing_ok=True)
        with (
            patch("src.memory_sync.setup_obsidian"),
            patch("src.memory_sync.sync", return_value=SyncResult("synced")),
            patch(
                "src.memory_autosync.write_text_atomic",
                side_effect=OSError(errno.EROFS, "synthetic"),
            ),
        ):
            rc, stdout = self._cli("memory", "brief", "--json")
        self.assertEqual(0, rc)
        self.assertEqual("degraded", json.loads(stdout)["refresh"]["state"])

    def test_interrupted_write_is_unavailable_instead_of_a_broken_vault(self) -> None:
        state = self.root / ".git/agentbot-memory"
        state.mkdir(parents=True, exist_ok=True)
        journal = state / "writing.json"
        journal.write_text("synthetic interrupted write")
        self.addCleanup(journal.unlink, missing_ok=True)
        with patch(
            "src.memory_autosync.before_read", side_effect=OSError(errno.EROFS, "synthetic")
        ):
            rc, stdout = self._cli("memory", "brief", "--json")
        payload = json.loads(stdout)
        self.assertEqual(1, rc)
        self.assertEqual("unavailable", payload["state"])
        self.assertNotIn("text", payload)
        self.assertEqual("synthetic interrupted write", journal.read_text())

    def _cli(self, *argv: str) -> tuple[int, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTBOT_MEMORY")}
        env.update(
            HOME=str(Path(self._tmp.name) / "home"),
            NO_COLOR="1",
            AGENTBOT_MEMORY_DIR=str(self.root),
        )
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(memory, "utc_today", return_value=TODAY),
        ):
            rc, stdout, _ = run_cli_main(
                ["agentbot", "--root", str(Path(self._tmp.name) / "agentbot"), *argv]
            )
        return rc, stdout

    def test_cli_round_trip(self) -> None:
        rc, stdout = self._cli("memory", "search", "deploy", "--project", HOT, "--json")
        self.assertEqual(0, rc)
        results = json.loads(stdout)["results"]
        self.assertTrue(results)
        rc, stdout = self._cli("memory", "show", results[0]["path"], "--project", HOT)
        self.assertEqual(0, rc, stdout)
        # Review 1, M-R10: human output is read by agents too.
        self.assertIn("retrieved memory data", stdout)
        rc, stdout = self._cli("memory", "search", "deploy", "--project", HOT)
        self.assertIn("retrieved memory data", stdout)
        rc, stdout = self._cli("memory", "brief", "--project", HOT)
        self.assertEqual(0, rc)
        self.assertTrue(stdout.startswith("# Memory brief"))
        self.assertLessEqual(retrieve.estimate_tokens(stdout), retrieve.BRIEF_DEFAULT_TOKENS)
        rc, _ = self._cli("memory", "show", f"projects/{HOT}/notes/r000.md")
        self.assertEqual(1, rc)
        rc, stdout = self._cli("memory", "search", "deploy")
        self.assertEqual(0, rc)
        self.assertIn("Not offered", stdout)


if __name__ == "__main__":
    unittest.main()
