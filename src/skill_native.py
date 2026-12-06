"""Reviewed portability adaptations for the curated orchestration workflows."""

from __future__ import annotations

import re

NATIVE_WORKFLOW = """## Agentbot native workflow adaptation

For routing, concurrency, questions and authorization, apply this section
before the upstream workflow below. Discover the active native tool schema.
Do not emulate missing delegation with another agent CLI process.

- If `collaboration.spawn_agent` exists, use its declared fields only. Put the
  objective, scope, read/write authority, constraints, evidence and return
  format in the worker message. If a `description`, `subagent_type`, permission
  or usage field is absent, never invent it or claim that it was enforced.
- Respect the available child slots, including already active workers. Batch
  independent work and collect results before launching the next batch. Keep
  every required review lens. If delegation is unavailable, do the work in
  the parent and disclose the lack of an independent review.
- Use model overrides only when authorized by the session and supported by the
  schema. Otherwise inherit and report that inheritance. When a workflow
  explicitly requires a model or tier, stop that workflow if the requirement
  cannot be enforced. Never silently weaken co-council's routing contract.
- If a full-history fork cannot accept model overrides, use the documented
  compatible fork mode with a self-contained brief. Never invent usage or
  cost measurements from requested routing settings.
- For necessary questions, discover the active structured input tool. This
  includes `request_user_input_async` where available, not only Claude/Cursor
  question tools. Follow its required-versus-optional semantics. If none is
  usable, ask in chat. Do not ask again for an already authorized action or
  interpret time without a reply as required approval.
- Committing, pushing, merging, deleting user content and global installation
  each require explicit authorization for this task. A plan step or skill
  reference grants no such authority. Keep authorized local fixes uncommitted
  when commit authorization is absent, and continue permitted validation.

"""

_EDITS = {
    "council-code-review": (
        (
            "In **one** message, four parallel Task/Agent calls",
            "Run all four specialists in batches within the available child slots",
        ),
    ),
    "implement-plan": (
        (
            "repair the baseline, run `/commit-msg` on that repair only, then re-run verify.",
            "repair the baseline, then re-run verify. Leave the repair uncommitted unless "
            "committing has explicit authorization for this task.",
        ),
        (
            "File changes from that fix go through `/commit-msg` before later steps, same gate as Fix first.",
            "Validate those file changes before later steps. Commit only with explicit "
            "authorization for this task. An uncommitted repair does not block later steps.",
        ),
    ),
}


def adapt_native_skill(name: str, text: str) -> str:
    for old, new in _EDITS.get(name, ()):
        if text.count(old) != 1:
            raise ValueError(f"{name} native instructions changed; review its packaging")
        text = text.replace(old, new)
    frontmatter = re.match(r"\A---\n.*?\n---\n", text, re.DOTALL)
    if frontmatter is None:
        raise ValueError(f"{name} front matter changed; review its packaging")
    offset = frontmatter.end()
    return text[:offset] + "\n" + NATIVE_WORKFLOW + text[offset:].lstrip("\n")


def adapt_native_routing(text: str) -> str:
    if not text.startswith("# Portable task / Agent spawn workflow\n") or text.count(
        "## Enum / tool probe (required)"
    ) != 1:
        raise ValueError("council native routing changed; review its packaging")
    return (
        NATIVE_WORKFLOW
        + "If collaboration.spawn_agent is available, the native rules above are the\n"
        "routing contract. Do not apply the legacy lane tables below to it.\n"
        "Otherwise use the matching supported harness below after schema discovery.\n\n"
        + text
    )
