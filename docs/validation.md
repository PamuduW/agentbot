# Validation

Run the complete repository gate from the Agentbot checkout:

```bash
env -u NO_COLOR bash tests/run.sh
```

The gate runs Ruff and mypy, the Python suite under coverage, the shell suites,
Bash syntax, ShellCheck and shfmt, `zizmor` over the workflows, the
shared-contract check, and `git diff --check`. A missing tool fails the gate
unless `AGENTBOT_ALLOW_SKIP=1`.

The Python suite runs one process per test file, up to four at a time
(`AGENTBOT_TEST_JOBS` sets the number). More do not help: most of the time goes
into starting Git, which the kernel limits. A passing test's output is buffered
and a failing file's is printed in full. The seeded memory stress test, about
a minute and a half on its own, is a slow lane: it runs when
`AGENTBOT_SLOW_TESTS=1`, which CI sets on its daily and dispatched runs but not
on a push. Run it locally before changing the sync engine:

```bash
AGENTBOT_SLOW_TESTS=1 env -u NO_COLOR bash tests/run.sh
```

CI runs the gate on every push to `main` and `development`, on Python 3.10,
and daily on 3.10 and 3.12 with the slow lane.
A second job runs it on an Apple Silicon Mac with Homebrew's Python. On a Mac
the gate also needs the Homebrew packages the product does, and `shellcheck`,
`shfmt` and `ripgrep`; it names a missing one.

It needs a `dotfiles-shared` checkout: Agentbot resolves it as a sibling, at
`$HOME/dotfiles-shared`, or wherever `DOTFILES_SHARED_DIR` points. The
`Shared contract` step fails early and names the revision mismatch if the two
have drifted apart, rather than letting a suite die on a missing source.

## Complexity limits are a ratchet

`C901`, `PLR0912` and `PLR0915` are in the Ruff selection with their limits set
to the worst function in each category at the time they were added — 24
branches of complexity, 23 branches, 103 statements. Nothing existing had to be
rewritten, and nothing new may exceed them.

They are not a target. Twenty-one functions sit above the conventional
complexity of 10, and the worst of them — `apply_reconcile_plan`,
`_handle_gitlab_token`, `apply_prune` — are the reconciliation, token
validation and removal paths, where a refactor trades behaviour for a number.
Lower a limit when a function that set it is split for a reason of its own;
raising one is the thing the ratchet exists to stop.

To match CI's Ruff and coverage checks, install development tools locally:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt
PATH="$PWD/.venv/bin:$PATH" env -u NO_COLOR bash tests/run.sh
```

Useful focused checks are:

```bash
python3 -m unittest discover -s tests
python3 -m unittest tests.test_cli
bash tests/shell/test_public_commands.sh
bash tests/test_menu_parity.sh
./install.sh doctor
```

Suite names under `tests/` and `tests/shell/` are authoritative; list the
directories rather than trusting a name quoted here. Doctor is a runtime
diagnostic and does not replace the repository gate.

## Workflow syntax and dependency locks

The separate Workflow syntax check runs actionlint 1.7.12 for workflow changes
on pull requests and pushes. It uses a versioned Go module invocation. Local
validation uses the same version:

```bash
go run github.com/rhysd/actionlint/cmd/actionlint@v1.7.12 -color
```

Keep zizmor in the main gate. It covers workflow security. Actionlint covers
workflow structure, expressions, contexts, matrices and embedded shell issues.

The live descriptor job installs `requirements-ci.lock` with hashes and no
dependency resolution. Ordinary tests continue to exercise supported ranges.
Review the frozen set monthly and after changes to either requirements file
or a relevant advisory. From this repository, regenerate with uv:

```bash
uv pip compile --upgrade --generate-hashes --python-version 3.12 \
  --python-platform x86_64-unknown-linux-gnu \
  --output-file requirements-ci.lock requirements.txt requirements-dev.txt
git diff -- requirements-ci.lock
lock_review_dir="$(mktemp -d /tmp/agentbot-lock-review.XXXXXX)"
python3.12 -m venv "$lock_review_dir"
"$lock_review_dir/bin/python" -m pip install --require-hashes --no-deps \
  -r requirements-ci.lock
"$lock_review_dir/bin/python" -m pip check
```

The temporary directory preserves existing environments. The upgrade flag
advances existing pins. Without it, compilation can retain the old set.
Review dependency and hash changes before publication. Run the normal gate,
Python 3.10 compatibility and the Python 3.12 descriptor job afterward. A local
dependency install does not prove the token-bearing live descriptor check ran.
