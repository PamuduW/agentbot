import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.skill_packaging import prepared_checkout
from src.skills_installer import InstallResult, _skill_folder_hash, install_source
from src.skills_sources import SkillSourceEntry

WRITING_RULE = """This applies to NEW skills AND EDITS to existing skills.

Write skill before testing? Delete it. Start over.
Edit skill without testing? Same violation.

**No exceptions:**
- Not for "simple additions"
- Not for "just adding a section"
- Not for "documentation updates"
- Don't keep untested changes as "reference"
- Don't "adapt" while running tests
- Delete means delete
"""

RESET_IMPORT = '''sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hooks"))
from session_start import state_directory
'''

WORKTREE_CHECK = "git check-ignore -q .worktrees 2>/dev/null || git check-ignore -q worktrees 2>/dev/null"

SDD_OWNS = '''owns() {
  if [ -e "$1/plan-path" ]; then
    [ "$(cat "$1/plan-path")" = "$plan_id" ]
  else
    mkdir -p "$1"
    printf '%s\\n' "$plan_id" > "$1/plan-path"
  fi
}'''

SDD_FINISH = '''When the final whole-branch review is clean and its fixes are merged,
delete this plan's workspace (`rm -rf <workspace>`) — the git history is
the record now. Sibling directories belong to other plans; leave them
alone.'''

INLINE_FINISH = '''When the final review is clean and its fixes are committed, delete this
plan's workspace directory — the git history is the record now. Sibling
directories belong to other plans; leave them alone.'''

SDD_LEGACY = """# plan's parent-directory name, then a counter. A workspace with no marker
# predates the marker scheme and is adopted for the current plan so in-flight
# workspaces keep resolving — which means the first collision on such a
# legacy workspace adopts instead of detecting; acceptable, marker-less
# workspaces age out as plans finish.
# marker must name this plan; a missing marker means a new workspace or a
# pre-marker legacy one, and either way the plan claims it by writing one.
"""

SDD_71_WORKSPACE = '''#!/usr/bin/env bash
set -euo pipefail
root=$PWD
base="$root/.superpowers/sdd"
# plan's parent-directory name, then a counter up to 100. Each candidate is
# claimed lock-free by staging a populated .plan-path.<pid> file and atomically
# linking it to plan-path (falling back to noclobber creation on filesystems
# without hardlinks). A workspace with no marker
# predates the marker scheme and is adopted for the current plan so in-flight
# workspaces keep resolving — which means the first collision on such a
# legacy workspace adopts instead of detecting; acceptable, marker-less
# workspaces age out as plans finish.
slug=plan
parent=docs
plan_id=docs/plan.md
plan_abs="$root/$plan_id"
print_dir() { printf '%s\\n' "$1"; }
find_claimed() {
  local cand="$base/$slug"
  if [ -f "$cand/plan-path" ] && [ "$(cat "$cand/plan-path")" = "$plan_id" ]; then
    printf '%s\\n' "$cand"; return 0
  fi
  cand="$base/$slug-$parent"
  if [ -f "$cand/plan-path" ] && [ "$(cat "$cand/plan-path")" = "$plan_id" ]; then
    printf '%s\\n' "$cand"; return 0
  fi
  local n=2
  while [ "$n" -le 100 ]; do
    cand="$base/$slug-$parent-$n"
    if [ -f "$cand/plan-path" ] && [ "$(cat "$cand/plan-path")" = "$plan_id" ]; then
      printf '%s\\n' "$cand"; return 0
    fi
    n=$((n + 1))
  done
  return 1
}

if [ ! -f "$plan_abs" ]; then
  if [ -d "$base" ] && dir=$(find_claimed); then
    print_dir "$dir"
    exit 0
  fi
  echo "no such plan file: $plan" >&2
  exit 2
fi


mkdir -p "$base"
# True when the workspace at $1 is (or becomes) this plan's: an existing
# marker must name this plan; a missing marker means a new workspace or a
# pre-marker legacy one, and either way the plan claims it atomically by
# staging a populated marker file and linking it into place.
claim_candidate() {
  local cand=$1
  if [ -e "$cand" ] && [ ! -d "$cand" ]; then
    return 1
  fi
  mkdir -p "$cand" 2>/dev/null || return 1
  if [ -f "$cand/plan-path" ]; then
    [ "$(cat "$cand/plan-path")" = "$plan_id" ] && { dir=$cand; return 0; }
    return 1
  fi
  printf '%s\\n' "$plan_id" > "$cand/plan-path"
  [ -f "$cand/plan-path" ] && [ "$(cat "$cand/plan-path")" = "$plan_id" ] && { dir=$cand; return 0; }
}
claim_candidate "$base/$slug" || claim_candidate "$base/$slug-$parent"
print_dir "$dir"
'''

GOLDEN_PATH = '''#!/bin/bash
# create-service.sh - Golden path for new services

SERVICE=$1
LANG=$2

# Create from template
gh repo create "org/$SERVICE" --template "org/template-$LANG"
git clone "git@github.com:org/$SERVICE.git"
cd "$SERVICE"

# Setup CI/CD
cat > .github/workflows/ci.yml <<EOF
name: CI/CD
on: [push]
jobs:
  pipeline:
    uses: org/workflows/.github/workflows/standard.yml@v1
    with:
      service_name: $SERVICE
EOF

# Create infrastructure
cat > terraform/main.tf <<EOF
module "service" {
  source = "git::https://github.com/org/terraform//service"
  name   = "$SERVICE"
}
EOF

git add . && git commit -m "Golden path init" && git push

echo "✓ Service created! Merge to main to deploy."
'''


class SkillPackagingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.checkout = self.root / "source"
        self.checkout.mkdir()
        self.lock = self.root / ".agents" / ".skill-lock.json"

    def write(self, relative, text):
        path = self.checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def install(self, repo, names):
        source = SkillSourceEntry(id="source", repo=repo, skills=names)

        def skills_cli(argv, **kwargs):
            checkout = Path(argv[4])
            for name in names:
                shutil.copytree(checkout / "skills" / name, self.lock.parent / "skills" / name)
            return InstallResult("source", argv, 0, "", "")

        with (
            patch("src.skills_installer._checkout_revision", return_value="a" * 40),
            patch("src.skills_installer.run_install_command", side_effect=skills_cli),
        ):
            install_source(source, agents=["codex"], checkout=self.checkout, global_lock_file=self.lock)
        return self.lock.parent / "skills"

    def test_writing_skill_installs_its_support_without_the_meta_policy(self):
        for name in ("codex-tools.md", "gemini-tools.md"):
            self.write(f"skills/using-superpowers/references/{name}", f"# {name}\n")
        self.write("skills/using-superpowers/SKILL.md", "# excluded policy\n")
        original = "---\nname: writing-skills\n---\n" + "\n".join(
            f"[{name}](../using-superpowers/references/{name})"
            for name in ("codex-tools.md", "gemini-tools.md")
        )
        self.write("skills/writing-skills/SKILL.md", original)

        installed = self.install("obra/superpowers", ["writing-skills"])

        skill = installed / "writing-skills"
        for name in ("codex-tools.md", "gemini-tools.md"):
            self.assertEqual(f"# {name}\n", (skill / "references" / name).read_text())
            self.assertIn(f"](references/{name})", (skill / "SKILL.md").read_text())
        self.assertFalse((installed / "using-superpowers").exists())
        self.assertEqual(original, (self.checkout / "skills/writing-skills/SKILL.md").read_text())
        receipt = json.loads(self.lock.read_text())["skills"]["writing-skills"]
        self.assertEqual(_skill_folder_hash(skill), receipt["skillFolderHash"])
        self.assertEqual("a" * 40, receipt["sourceRevision"])
        provenance = json.loads((skill / ".agentbot-packaging.json").read_text())
        self.assertEqual("obra/superpowers", provenance["upstream"])
        self.assertEqual("a" * 40, provenance["revision"])

    def inline_fixture(self):
        original = (
            "---\nname: executing-plans\n---\n"
            "Read the per-platform guidance in `../using-superpowers/references/`.\n"
            + "Final review clean: delete this plan's workspace\n" * 3
            + INLINE_FINISH
        )
        self.write("skills/executing-plans/SKILL.md", original)
        return original

    def test_executing_plans_directory_reference_is_self_contained(self):
        original = self.inline_fixture()
        for name in ("codex-tools.md", "gemini-tools.md"):
            self.write(f"skills/using-superpowers/references/{name}", f"# {name}\n")
        self.write("skills/using-superpowers/SKILL.md", "# Excluded meta-policy\n")

        installed = self.install("obra/superpowers", ["executing-plans"])
        skill = installed / "executing-plans"
        self.assertIn("`references/`", (skill / "SKILL.md").read_text())
        self.assertNotIn("../using-superpowers/", (skill / "SKILL.md").read_text())
        self.assertFalse((installed / "using-superpowers").exists())
        provenance = json.loads((skill / ".agentbot-packaging.json").read_text())
        for name in ("codex-tools.md", "gemini-tools.md"):
            self.assertEqual(f"# {name}\n", (skill / "references" / name).read_text())
            self.assertIn(f"skills/using-superpowers/references/{name}", provenance["inputs"])
        self.assertEqual(original, (self.checkout / "skills/executing-plans/SKILL.md").read_text())
        self.assertEqual(
            _skill_folder_hash(skill),
            json.loads(self.lock.read_text())["skills"]["executing-plans"]["skillFolderHash"],
        )

    def test_executing_plans_missing_platform_guidance_stops_installation(self):
        self.inline_fixture()
        self.write("skills/using-superpowers/references/codex-tools.md", "# Codex\n")
        with self.assertRaisesRegex(ValueError, "gemini-tools.md"):
            self.install("obra/superpowers", ["executing-plans"])
        self.assertFalse(self.lock.exists())

    def test_packaged_skill_safety_preserves_source_and_provenance(self):
        originals = {
            "writing-skills": WRITING_RULE + "\n- [ ] Commit skill to git and push to your fork (if configured)\n",
            "using-git-worktrees": (
                "**If NOT ignored:** Add to .gitignore, commit the change, then proceed.\n"
                "| Directory not ignored | Add to .gitignore + commit |\n"
                + "```bash\n" + WORKTREE_CHECK + "\n```\n"
            ),
        }
        for name, original in originals.items():
            self.write(f"skills/{name}/SKILL.md", original)
        installed = self.install("obra/superpowers", list(originals))
        for name, original in originals.items():
            skill = installed / name
            self.assertEqual(original, (self.checkout / "skills" / name / "SKILL.md").read_text())
            text = (skill / "SKILL.md").read_text()
            self.assertIn("authorization", text)
            self.assertNotIn("Delete means delete", text)
            self.assertNotIn("Add to .gitignore + commit", text)
            provenance = json.loads((skill / ".agentbot-packaging.json").read_text())
            self.assertEqual("a" * 40, provenance["revision"])
            self.assertIn(f"skills/{name}/SKILL.md", provenance["inputs"])

    def test_changed_unsafe_skill_rule_stops_before_install(self):
        self.write("skills/writing-skills/SKILL.md", WRITING_RULE.replace("Start over.", "Restart now."))
        with self.assertRaisesRegex(ValueError, "safety instructions changed"):
            self.install("obra/superpowers", ["writing-skills"])
        self.assertFalse(self.lock.exists())

    def test_worktree_ignore_check_uses_only_the_selected_directory(self):
        self.write("skills/using-git-worktrees/SKILL.md",
                   "---\nname: using-git-worktrees\n---\n```bash\n" + WORKTREE_CHECK + "\n```\n")
        installed = self.install("obra/superpowers", ["using-git-worktrees"])
        text = (installed / "using-git-worktrees/SKILL.md").read_text()
        script = text.split("```bash\n", 1)[1].split("```", 1)[0]
        project = self.root / "project"
        project.mkdir()
        (project / ".worktrees").mkdir()
        (project / "worktrees").mkdir()
        (project / ".gitignore").write_text("worktrees/\n")
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        subprocess.run(["git", "init", "--quiet", str(project)], check=True, env=env)
        for location, expected in ((".worktrees", 1), ("worktrees", 0), ("", 1)):
            with self.subTest(location=location):
                run = subprocess.run(["bash", "-c", script], cwd=project, capture_output=True,
                                     env={**env, "LOCATION": location})
                self.assertEqual(expected == 0, run.returncode == 0, run.stderr)

    def test_changed_worktree_ignore_check_stops_before_install(self):
        self.write("skills/using-git-worktrees/SKILL.md",
                   "---\nname: using-git-worktrees\n---\n" + WORKTREE_CHECK.replace("2>/dev/null", ""))
        with self.assertRaisesRegex(ValueError, "ignore check changed"):
            self.install("obra/superpowers", ["using-git-worktrees"])
        self.assertFalse(self.lock.exists())

    def test_superpowers_71_worktree_rule_requires_commit_authorization(self):
        self.write("skills/using-git-worktrees/SKILL.md", """---
name: using-git-worktrees
---
```bash
git check-ignore -q "<project-local-worktree-dir>/"
```

**If NOT ignored (exit 1):** Add to `.gitignore`, commit the change, then proceed.
""")
        installed = self.install("obra/superpowers", ["using-git-worktrees"])
        text = (installed / "using-git-worktrees/SKILL.md").read_text()
        self.assertIn('git check-ignore -q -- "${LOCATION:', text)
        self.assertIn("Commit only with explicit task\nauthorization", text)
        self.assertNotIn("commit the change, then proceed", text)

    def test_gitlab_root_skill_preserves_failed_verification_exit(self):
        self.write("SKILL.md", "---\nname: gitlab-ci-skill\n---\n# Verify\n")
        fake = self.root / "bin"
        fake.mkdir()
        (fake / "glci").write_text("#!/bin/sh\nexit 37\n")
        (fake / "glci").chmod(0o755)
        source = SkillSourceEntry(id="gitlab", repo="gitlab.com/gitlab-org/ci-cd/gitlab-ci-skill", skills=["gitlab-ci-skill"])
        for command in (
            'if ! glci show -f "$FILE"; then\n      exit $?\n    fi',
            'glci show -f "$FILE" || exit $?',
        ):
            with self.subTest(command=command):
                script = "#!/bin/bash\n" + command + "\necho should-not-run\n"
                self.write("scripts/verify.sh", script)
                with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
                    run = subprocess.run(["bash", str(prepared / "scripts/verify.sh")], capture_output=True,
                                         env={**os.environ, "PATH": f"{fake}:/usr/bin:/bin"})
                    self.assertEqual(37, run.returncode)
                    self.assertEqual(b"", run.stdout)
                    provenance = json.loads((prepared / ".agentbot-packaging.json").read_text())
                    self.assertIn("scripts/verify.sh", provenance["inputs"])
                self.assertEqual(script, (self.checkout / "scripts/verify.sh").read_text())

    def test_gitlab_unknown_or_ambiguous_verification_stops_before_install(self):
        self.write("SKILL.md", "---\nname: gitlab-ci-skill\n---\n# Verify\n")
        source = SkillSourceEntry(id="gitlab", repo="gitlab.com/gitlab-org/ci-cd/gitlab-ci-skill", skills=["gitlab-ci-skill"])
        old = 'if ! glci show -f "$FILE"; then\n      exit $?\n    fi'
        new = 'glci show -f "$FILE" || exit $?'
        for script in ('glci show -f "$FILE"', new + "\n" + new, old + "\n" + new):
            with self.subTest(script=script):
                self.write("scripts/verify.sh", script)
                with self.assertRaisesRegex(ValueError, "safety script changed"):
                    with prepared_checkout(source, self.checkout, "a" * 40):
                        self.fail("Unsafe verification was accepted")

    def test_claudex_review_commands_disable_native_hooks(self):
        self.write("skills/claudex-loop/SKILL.md", "---\nname: claudex-loop\n---\n# Review\n")
        self.write("skills/claudex-loop/scripts/runner.py", 'def command(review=True, mcp_off=()):\n    args = []\n    if True:\n        if review:\n            for name in mcp_off:\n                args.append(name)\n    return args\n')
        source = SkillSourceEntry(id="claudex", repo="chaseai-yt/claudex-loop", skills=["claudex-loop"])
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            namespace = {}
            exec((prepared / "skills/claudex-loop/scripts/runner.py").read_text(), namespace)
            self.assertIn("features.hooks=false", namespace["command"]())
            self.assertEqual([], namespace["command"](review=False))

    def test_each_devops_skill_has_its_own_report_format(self):
        names = ["github-actions", "owasp"]
        self.write("_docs/REVIEW-REPORT.md", "# Report format\n")
        for name in names:
            self.write(f"skills/{name}/SKILL.md", f"---\nname: {name}\n---\n[format](../../_docs/REVIEW-REPORT.md)\n")

        installed = self.install("anmolnagpal/devops-skills", names)

        for name in names:
            skill = installed / name
            self.assertEqual("# Report format\n", (skill / "references/REVIEW-REPORT.md").read_text())
            self.assertIn("](references/REVIEW-REPORT.md)", (skill / "SKILL.md").read_text())

    def test_model_invocable_skills_lose_only_the_manual_only_flag(self):
        flagged = "---\nname: {0}\ndescription: d\ndisable-model-invocation: true\n---\n# Body\n"
        for name in ("to-spec", "teach"):
            self.write(f"skills/{name}/SKILL.md", flagged.format(name))
        self.write("skills/pr/SKILL.md", "---\nname: pr\ndescription: d\n---\n# Body\n")
        source = SkillSourceEntry(
            id="akindu", repo="Akindu23/my-agent-skills",
            skills=["to-spec", "teach", "pr"], model_invocable=["to-spec", "pr"],
        )
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            spec = (prepared / "skills/to-spec/SKILL.md").read_text()
            pr = (prepared / "skills/pr/SKILL.md").read_text()
            teach = (prepared / "skills/teach/SKILL.md").read_text()
        self.assertEqual("---\nname: to-spec\ndescription: d\n---\n# Body\n", spec)
        self.assertEqual("---\nname: pr\ndescription: d\n---\n# Body\n", pr)
        self.assertIn("disable-model-invocation: true", teach)
        self.assertNotIn("Agentbot native workflow", spec)

    def test_unexpected_invocation_setting_stops_packaging(self):
        self.write(
            "skills/to-spec/SKILL.md",
            "---\nname: to-spec\ndisable-model-invocation: \"true\"\n---\n# Body\n",
        )
        source = SkillSourceEntry(
            id="akindu", repo="Akindu23/my-agent-skills",
            skills=["to-spec"], model_invocable=["to-spec"],
        )
        with self.assertRaisesRegex(ValueError, "invocation setting changed"):
            with prepared_checkout(source, self.checkout, "a" * 40):
                pass

    def test_citation_verifier_is_stateless_and_keeps_other_sections(self):
        self.write("skills/verify-citations/SKILL.md", "---\nname: verify-citations\n---\n# Verify\nRun scripts/verify.py\n\n## Memory\nRead .paper-memory and ../paper-profile/references/paper-memory-convention.md\nRun reflect-and-improve reflect_log.py\n\n## References\nKeep this section.\n")
        self.write("skills/verify-citations/scripts/verify.py", "print('verify')\n")

        installed = self.install("ShaishavMaisuria/research-paper-lifecycle-skills", ["verify-citations"])

        skill = installed / "verify-citations"
        text = (skill / "SKILL.md").read_text()
        self.assertNotIn(".paper-memory", text)
        self.assertNotIn("paper-profile", text)
        self.assertNotIn("reflect-and-improve", text)
        self.assertIn("stateless", text)
        self.assertIn("Keep this section.", text)
        self.assertTrue((skill / "scripts/verify.py").is_file())

    def test_missing_support_fails_before_installing(self):
        self.write("skills/writing-skills/SKILL.md", "---\nname: writing-skills\n---\n[tools](../using-superpowers/references/codex-tools.md)\n")
        with self.assertRaisesRegex(ValueError, "codex-tools.md"):
            self.install("obra/superpowers", ["writing-skills"])
        self.assertFalse(self.lock.exists())

    def test_readonly_checkouts_can_be_packaged_without_changing_permissions(self):
        self.write("skills/writing-skills/SKILL.md", "---\nname: writing-skills\n---\n[tools](../using-superpowers/references/codex-tools.md)\n")
        self.write("skills/using-superpowers/references/codex-tools.md", "# Tools\n")
        directories = [self.checkout, *(p for p in self.checkout.rglob("*") if p.is_dir())]
        try:
            for directory in directories:
                directory.chmod(0o555)
            installed = self.install("obra/superpowers", ["writing-skills"])
            self.assertTrue((installed / "writing-skills/references/codex-tools.md").is_file())
            self.assertTrue(all(p.stat().st_mode & 0o777 == 0o555 for p in directories))
        finally:
            for directory in directories:
                directory.chmod(0o755)

    def test_reset_works_without_the_upstream_plugin_tree(self):
        self.write("skills/reset/SKILL.md", "---\nname: reset\n---\nRun reset.py\n")
        self.write("skills/reset/reset.py", "import sys\nfrom pathlib import Path\n" + RESET_IMPORT
                   + "print(state_directory(Path(sys.argv[1])))\n")
        hook = Path(__file__).resolve().parents[1] / "global/claude/hooks/vibe-wise-session-start.py"
        self.write("hooks/session_start.py", hook.read_text())
        project = self.root / "project"
        (project / ".vibe-wise").mkdir(parents=True)
        installed = self.install("nykooi1/vibe-wise", ["reset"])
        self.checkout.rename(self.root / "detached-source")
        run = subprocess.run(["python3", str(installed / "reset/reset.py"), str(project)],
                             capture_output=True, text=True,
                             env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(0, run.returncode, run.stderr)
        self.assertEqual(str(project / ".vibe-wise"), run.stdout.strip())
        provenance = json.loads((installed / "reset/.agentbot-packaging.json").read_text())
        self.assertIn("hooks/session_start.py", provenance["inputs"])
        self.assertIn("skills/reset/reset.py", provenance["inputs"])

    def workspace_fixture(self):
        self.write("skills/subagent-driven-development/SKILL.md",
                   "---\nname: subagent-driven-development\n---\nWorkspace\n"
                   + "Final review clean: delete this plan's workspace\n" * 3)
        script = ('#!/bin/bash\nset -euo pipefail\nroot=$PWD\n'
                  'base="$root/.superpowers/sdd"\nslug=plan\nplan_id=plan.md\n'
                  + SDD_LEGACY + SDD_OWNS + '\ndir="$base/$slug"\n'
                  'if ! owns "$dir"; then\n  dir="$base/$slug-project"\n  owns "$dir"\nfi\n'
                  '[ -e "$base/.gitignore" ] || printf "*\\n" > "$base/.gitignore"\n'
                  'cd "$dir"\npwd\n')
        self.write("skills/subagent-driven-development/scripts/sdd-workspace", script)
        self.write("skills/subagent-driven-development/references/final-review.md", SDD_FINISH)
        return SkillSourceEntry(id="sdd", repo="obra/superpowers",
                                skills=["subagent-driven-development"])

    def test_workspace_rejects_linked_roots_without_external_writes(self):
        source = self.workspace_fixture()
        outside = self.root / "user-data"
        outside.mkdir()
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            for linked in (".superpowers", ".superpowers/sdd", ".superpowers/sdd/.gitignore"):
                with self.subTest(linked=linked):
                    project = self.root / linked.replace("/", "-")
                    project.mkdir()
                    link = project / linked
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.symlink_to(outside, target_is_directory=True)
                    run = subprocess.run(["bash", str(prepared / "skills/subagent-driven-development/scripts/sdd-workspace")],
                                         cwd=project, capture_output=True)
                    self.assertNotEqual(0, run.returncode)
                    self.assertEqual([], list(outside.iterdir()))

    def test_workspace_does_not_claim_unmarked_or_linked_plan_directories(self):
        source = self.workspace_fixture()
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            for linked in (False, True):
                with self.subTest(linked=linked):
                    project = self.root / f"project-{linked}"
                    base = project / ".superpowers/sdd"
                    base.mkdir(parents=True)
                    previous = self.root / f"existing-{linked}"
                    previous.mkdir()
                    (previous / "sentinel").write_text("user-owned")
                    if linked:
                        (base / "plan").symlink_to(previous, target_is_directory=True)
                    else:
                        previous.rename(base / "plan")
                        previous = base / "plan"
                    run = subprocess.run(["bash", str(prepared / "skills/subagent-driven-development/scripts/sdd-workspace")],
                                         cwd=project, capture_output=True, text=True)
                    self.assertEqual(0, run.returncode, run.stderr)
                    self.assertEqual(str(base / "plan-project"), run.stdout.strip())
                    self.assertEqual(["sentinel"], [p.name for p in previous.iterdir()])

    def test_superpowers_71_workspace_ignores_unowned_candidates(self):
        source = self.workspace_fixture()
        self.write("skills/subagent-driven-development/scripts/sdd-workspace", SDD_71_WORKSPACE)
        project = self.root / "project"
        docs = project / "docs"
        docs.mkdir(parents=True)
        plan = docs / "plan.md"
        plan.touch()
        base = project / ".superpowers/sdd"
        existing = base / "plan"
        existing.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        marker = outside / "plan-path"
        marker.write_text("docs/plan.md\n")

        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            script = prepared / "skills/subagent-driven-development/scripts/sdd-workspace"
            for linked in ("unmarked", "directory", "marker"):
                with self.subTest(linked=linked):
                    if linked == "directory":
                        existing.rmdir()
                        existing.symlink_to(outside, target_is_directory=True)
                    elif linked == "marker":
                        existing.unlink()
                        existing.mkdir()
                        (existing / "plan-path").symlink_to(marker)
                    run = subprocess.run(["bash", str(script)], cwd=project, capture_output=True, text=True)
                    self.assertEqual(0, run.returncode, run.stderr)
                    self.assertEqual(str(base / "plan-docs"), run.stdout.strip())
                    if linked == "unmarked":
                        self.assertFalse((existing / "plan-path").exists())
                    if linked == "directory":
                        self.assertTrue(existing.is_symlink())
            plan.unlink()
            run = subprocess.run(["bash", str(script)], cwd=project, capture_output=True, text=True)
            self.assertEqual(0, run.returncode, run.stderr)
            self.assertEqual(str(base / "plan-docs"), run.stdout.strip())
            self.assertTrue((existing / "plan-path").is_symlink())
            self.assertEqual("docs/plan.md\n", marker.read_text())


    def test_golden_path_clone_failure_preserves_the_callers_files(self):
        self.write("skills/devops-engineer/SKILL.md", "---\nname: devops-engineer\n---\nPlatform guide\n")
        self.write("skills/devops-engineer/references/platform-engineering.md", "```bash\n" + GOLDEN_PATH + "```\n")
        source = SkillSourceEntry(id="devops", repo="jeffallan/claude-skills", skills=["devops-engineer"])
        project = self.root / "project"
        for relative in (".github/workflows/ci.yml", "terraform/main.tf"):
            path = project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("user-owned")
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            guide = (prepared / "skills/devops-engineer/references/platform-engineering.md").read_text()
            script = guide.split("```bash\n", 1)[1].split("```", 1)[0]
            run = subprocess.run(["bash", "-s", "--", "missing-service", "python"],
                                 input='gh() { return 9; }; git() { return 9; };\n' + script,
                                 cwd=project, capture_output=True, text=True)
            self.assertNotEqual(0, run.returncode)
        for relative in (".github/workflows/ci.yml", "terraform/main.tf"):
            self.assertEqual("user-owned", (project / relative).read_text())

    def test_golden_path_preparation_never_creates_commits_or_remote_repositories(self):
        self.write("skills/devops-engineer/SKILL.md", "---\nname: devops-engineer\n---\nPlatform guide\n")
        self.write("skills/devops-engineer/references/platform-engineering.md", "```bash\n" + GOLDEN_PATH + "```\n")
        source = SkillSourceEntry(id="devops", repo="jeffallan/claude-skills", skills=["devops-engineer"])
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            guide = (prepared / "skills/devops-engineer/references/platform-engineering.md").read_text()
            script = guide.split("```bash\n", 1)[1].split("```", 1)[0]
            prelude = '''gh() { echo remote-create >> "$EFFECTS"; }
git() {
  if [[ "$1" == clone ]]; then
    mkdir -p service/.github/workflows service/terraform
  else
    echo "$*" >> "$EFFECTS"
  fi
}
'''
            effects = self.root / "effects"
            run = subprocess.run(["bash", "-s", "--", "service", "python"],
                                 input=prelude + script, cwd=self.root, capture_output=True, text=True,
                                 env={**os.environ, "EFFECTS": str(effects)})
            self.assertEqual(0, run.returncode, run.stderr)
            self.assertTrue((self.root / "service/.github/workflows/ci.yml").is_file())
            self.assertFalse(effects.exists())

    def test_changed_workspace_safety_block_stops_before_install(self):
        self.workspace_fixture()
        path = self.checkout / "skills/subagent-driven-development/scripts/sdd-workspace"
        path.write_text(path.read_text().replace('mkdir -p "$1"', 'mkdir -- "$1"'))
        with self.assertRaisesRegex(ValueError, "safety support changed"):
            self.install("obra/superpowers", ["subagent-driven-development"])
        self.assertFalse(self.lock.exists())

    def test_changed_sdd_cleanup_diagram_stops_before_install(self):
        self.workspace_fixture()
        path = self.checkout / "skills/subagent-driven-development/SKILL.md"
        path.write_text(path.read_text().replace("delete this plan's workspace", "discard workspace", 1))
        with self.assertRaisesRegex(ValueError, "cleanup instructions changed"):
            self.install("obra/superpowers", ["subagent-driven-development"])
        self.assertFalse(self.lock.exists())

    def test_missing_reset_helper_stops_before_install(self):
        self.write("skills/reset/SKILL.md", "---\nname: reset\n---\nRun reset.py\n")
        self.write("skills/reset/reset.py", RESET_IMPORT)
        with self.assertRaisesRegex(ValueError, "reset support file"):
            self.install("nykooi1/vibe-wise", ["reset"])
        self.assertFalse(self.lock.exists())

    def test_changed_golden_path_stops_before_install(self):
        self.write("skills/devops-engineer/SKILL.md", "---\nname: devops-engineer\n---\nPlatform guide\n")
        self.write("skills/devops-engineer/references/platform-engineering.md",
                   GOLDEN_PATH.replace('cd "$SERVICE"', 'cd "${SERVICE}"'))
        with self.assertRaisesRegex(ValueError, "safety support changed"):
            self.install("jeffallan/claude-skills", ["devops-engineer"])
        self.assertFalse(self.lock.exists())

    def test_playwright_skill_names_its_owner_instead_of_a_global_install(self):
        install = (
            "When local version is available, use `npx playwright cli` in all commands. Otherwise, "
            "install `playwright-cli` as a global command:\n\n```bash\n"
            "npm install -g @playwright/cli@latest\n```"
        )
        self.write("SKILL.md", "---\nname: playwright-cli\nallowed-tools: Bash(playwright-cli:*) "
                   "Bash(npx playwright:*) Bash(npx --no-install playwright:*)\n---\n## Installation\n\n"
                   + install + "\n")
        source = SkillSourceEntry(id="playwright-cli", repo="microsoft/playwright-cli",
                                  skills=["playwright-cli"])
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            text = (prepared / "SKILL.md").read_text()
            self.assertIn("allowed-tools: Bash(playwright-cli:*) Bash(npx --no-install playwright:*)\n", text)
            self.assertNotIn("npm install -g @playwright/cli", text.replace("Never install it with `npm install -g`", ""))
            self.assertIn("optional Playwright CLI component", text)
            self.assertIn("-s=NAME close", text)
        self.assertIn("npm install -g @playwright/cli@latest", (self.checkout / "SKILL.md").read_text())

    def test_changed_playwright_install_advice_is_refused(self):
        self.write("SKILL.md", "---\nname: playwright-cli\n---\nnpx playwright install\n")
        source = SkillSourceEntry(id="playwright-cli", repo="microsoft/playwright-cli",
                                  skills=["playwright-cli"])
        with self.assertRaisesRegex(ValueError, "installation instructions changed"), prepared_checkout(
            source, self.checkout, "a" * 40,
        ):
            self.fail("unreviewed install advice must not reach installation")

    def test_archify_previous_reviewed_pin_remains_packageable(self):
        instruction = (
            "to the global rules file of the current agent (such as `~/.claude/CLAUDE.md`, "
            "`~/.codex/AGENTS.md` or `~/.config/devin/AGENTS.md`) and name the file; "
            "deleting the line turns it off."
        )
        self.write("SKILL.md", "---\nname: archify\n---\n" + instruction + "\n")
        source = SkillSourceEntry(id="archify", repo="tt-a1i/archify", skills=["archify"])
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            text = (prepared / "SKILL.md").read_text()
            self.assertIn("canonical user-authored rules source", text)
            self.assertIn("without changing instructions", text)
        self.write("SKILL.md", (self.checkout / "SKILL.md").read_text() + instruction)
        with self.assertRaisesRegex(ValueError, "safety support changed"), prepared_checkout(
            source, self.checkout, "a" * 40,
        ):
            self.fail("duplicate legacy instructions must not reach installation")

    def test_archify_mode_changes_use_canonical_rules_and_preserve_upstream(self):
        instruction = "- To change the mode, only when the user asks (“只在我要求时做页面”, “always make a page”), write or replace one `[archify explainer: <mode>]` line in the current agent's global rules file (such as `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md` or `~/.config/devin/AGENTS.md`) and name the file, for example `[archify explainer: on-demand] Make Archify explainer pages only when I ask for one.`; deleting the line restores `proactive`. Never switch to `always-on` unasked."
        original = "---\nname: archify\n---\n# Modes\n" + instruction + "\n"
        self.write("SKILL.md", original)
        source = SkillSourceEntry(id="archify", repo="tt-a1i/archify", skills=["archify"])
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            text = (prepared / "SKILL.md").read_text()
            self.assertIn("canonical user-authored rules source", text)
            self.assertIn("never edit a generated instruction adapter directly", text)
            self.assertIn("use its documented renderer", text)
            self.assertIn("without changing instructions", text)
            self.assertIn("deleting the line restores `proactive`", text)
            self.assertIn("Never switch to `always-on` unasked", text)
            provenance = json.loads((prepared / ".agentbot-packaging.json").read_text())
            self.assertIn("SKILL.md", provenance["inputs"])
        self.assertEqual(original, (self.checkout / "SKILL.md").read_text())
        legacy = (
            "to the global rules file of the current agent (such as `~/.claude/CLAUDE.md`, "
            "`~/.codex/AGENTS.md` or `~/.config/devin/AGENTS.md`) and name the file; "
            "deleting the line turns it off."
        )
        for extra in (instruction, legacy):
            with self.subTest(extra=extra):
                self.write("SKILL.md", original + extra + "\n")
                with self.assertRaisesRegex(ValueError, "safety support changed"), prepared_checkout(
                    source, self.checkout, "a" * 40,
                ):
                    self.fail("duplicate or mixed instructions must not reach installation")

    def test_archify_offer_mode_uses_canonical_rules_and_rejects_mixed_guidance(self):
        instruction = "- Only when the user asks to switch modes, write or replace one `[archify explainer: <mode>]` line in the current agent's global rules file (such as `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md` or `~/.config/devin/AGENTS.md`) and name the file. Use `[archify explainer: on-demand]` for “关闭 explainer 提示” or “only make pages when I ask”, `[archify explainer: proactive]` for “以后复杂问答默认自动生成” or “auto-make explainer pages for complex answers”, and `[archify explainer: always-on]` for “always make a page”. Deleting the line restores `offer`. Never switch to `proactive` or `always-on` unasked."
        original = "---\nname: archify\n---\n# Modes\n" + instruction + "\n"
        self.write("SKILL.md", original)
        source = SkillSourceEntry(id="archify", repo="tt-a1i/archify", skills=["archify"])
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            text = (prepared / "SKILL.md").read_text()
            self.assertIn("canonical user-authored rules source", text)
            self.assertIn("never edit a generated instruction adapter directly", text)
            self.assertIn("without changing instructions", text)
            self.assertIn("Deleting the line restores `offer`", text)
            self.assertIn("Never switch to `proactive` or `always-on` unasked", text)
            provenance = json.loads((prepared / ".agentbot-packaging.json").read_text())
            self.assertIn("SKILL.md", provenance["inputs"])
        self.assertEqual(original, (self.checkout / "SKILL.md").read_text())
        legacy = (
            "to the global rules file of the current agent (such as `~/.claude/CLAUDE.md`, "
            "`~/.codex/AGENTS.md` or `~/.config/devin/AGENTS.md`) and name the file; "
            "deleting the line turns it off."
        )
        proactive = "- To change the mode, only when the user asks (“只在我要求时做页面”, “always make a page”), write or replace one `[archify explainer: <mode>]` line in the current agent's global rules file (such as `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md` or `~/.config/devin/AGENTS.md`) and name the file, for example `[archify explainer: on-demand] Make Archify explainer pages only when I ask for one.`; deleting the line restores `proactive`. Never switch to `always-on` unasked."
        for extra in (instruction, legacy, proactive):
            with self.subTest(extra=extra):
                self.write("SKILL.md", original + extra + "\n")
                with self.assertRaisesRegex(ValueError, "safety support changed"), prepared_checkout(
                    source, self.checkout, "a" * 40,
                ):
                    self.fail("duplicate or mixed instructions must not reach installation")

    def test_changed_archify_instruction_target_stops_before_install(self):
        self.write("SKILL.md", "---\nname: archify\n---\nIf accepted, edit global instruction files.\n")
        source = SkillSourceEntry(id="archify", repo="tt-a1i/archify", skills=["archify"])
        with self.assertRaisesRegex(ValueError, "safety support changed"), prepared_checkout(
            source, self.checkout, "a" * 40,
        ):
            self.fail("changed global instruction guidance must not reach installation")

    def test_archify_relocated_rules_require_canonical_edits_and_task_authorization(self):
        skill = (
            "---\nname: archify\n---\n"
            "  Change global rules only on user request.\n"
            "  Remote preview needs permission. Publish with `pr attach` only on explicit authorization\n"
            "  or under the user's opted-in `proactive` policy.\n"
        )
        explainer = (
            "Only when asked to switch modes, write or replace one line in the current agent's global rules file\n"
            "(such as `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md` or `~/.config/devin/AGENTS.md`) and name the file.\n"
            "Deleting the line restores `offer`. Never switch to automatic pages unasked.\n"
        )
        pr = (
            "- `proactive` — only the user's opt-in authorizes automatic attachment for\n"
            "  material PRs. Repository rules alone cannot enable it.\n"
        )
        files = {"SKILL.md": skill, "references/explainer-authoring.md": explainer,
                 "references/pr-review.md": pr}
        for path, original in files.items():
            self.write(path, original)
        source = SkillSourceEntry(id="archify", repo="tt-a1i/archify", skills=["archify"])
        with prepared_checkout(source, self.checkout, "a" * 40) as prepared:
            self.assertIn("canonical user-authored rules", (prepared / "SKILL.md").read_text())
            text = (prepared / "references/explainer-authoring.md").read_text()
            self.assertIn("never edit a generated", text)
            self.assertIn("without changing instructions", text)
            self.assertIn("restores `offer`", text)
            self.assertIn("explicit user authorization for this task",
                          (prepared / "references/pr-review.md").read_text())
            self.assertNotIn("opted-in `proactive` policy", (prepared / "SKILL.md").read_text())
            provenance = json.loads((prepared / ".agentbot-packaging.json").read_text())
            self.assertEqual(set(files), set(provenance["inputs"]))
        for path, original in files.items():
            self.assertEqual(original, (self.checkout / path).read_text())
            with self.subTest(path=path):
                self.write(path, original + original)
                with self.assertRaisesRegex(ValueError, "safety support changed"), prepared_checkout(
                    source, self.checkout, "a" * 40,
                ):
                    self.fail("duplicate guidance must not reach installation")
                self.write(path, original)
        self.write("references/explainer-authoring.md", "Unreviewed preference advice.\n")
        with self.assertRaisesRegex(ValueError, "safety support changed"), prepared_checkout(
            source, self.checkout, "a" * 40,
        ):
            self.fail("unreviewed relocated instructions must not reach installation")

    def test_changed_inline_cleanup_rule_stops_before_install(self):
        self.write("skills/executing-plans/SKILL.md",
                   "---\nname: executing-plans\n---\nDelete this plan's workspace.\n")
        with self.assertRaisesRegex(ValueError, "cleanup instructions changed"):
            self.install("obra/superpowers", ["executing-plans"])
        self.assertFalse(self.lock.exists())
