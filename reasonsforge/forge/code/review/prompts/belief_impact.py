"""Belief impact prompt — classify how a PR affects existing beliefs."""

from __future__ import annotations

BELIEF_IMPACT_PROMPT = """A pull request is about to merge. Determine which existing beliefs
about the codebase are affected by the code change.

## Diff Summary

{diff_summary}

## Relevant Beliefs

{beliefs}

## Instructions

For each belief listed above, determine whether the PR changes the code in a way
that makes the belief incorrect, incomplete, or obsolete. Only flag beliefs that
are **directly affected** by the code change — do not flag beliefs about unrelated
subsystems or speculate about indirect effects.

Classify each affected belief as:

- **RETRACT** — belief becomes false after merge (the code no longer behaves this way)
- **UPDATE** — belief is partially invalidated and needs rewording
- **NEW** — the PR introduces behavior that should be captured as a new belief

Beliefs that are unaffected do not need to appear in the output.

For RETRACT and UPDATE, explain what changed and why the belief no longer holds.
For UPDATE, suggest the corrected belief text.
For NEW, suggest the belief ID (kebab-case) and text.

## Output Format

Output a JSON array. Only include affected beliefs:

```json
[
  {{"id": "belief-id", "verdict": "RETRACT", "reason": "Function was removed in this PR"}},
  {{"id": "belief-id", "verdict": "UPDATE", "reason": "Return type changed from list to dict", "suggested_text": "Updated belief text here"}},
  {{"id": null, "verdict": "NEW", "suggested_id": "new-belief-id", "suggested_text": "Description of new behavior introduced by this PR"}}
]
```

If no beliefs are affected, output `[]`.
"""


def build_belief_impact_prompt(
    diff_summary: str,
    beliefs_content: str,
) -> str | None:
    if not beliefs_content or not beliefs_content.strip():
        return None
    return BELIEF_IMPACT_PROMPT.format(
        diff_summary=diff_summary,
        beliefs=beliefs_content,
    )
