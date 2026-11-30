"""CLAUDE.md template for expert knowledge base repositories."""

TEMPLATE = """\
# {domain} Expert Knowledge Base

This repository is an expert knowledge base for **{domain}**, built and maintained with `reasonsforge`. It contains justified beliefs about the domain — architecture, patterns, behaviors, and known issues — extracted by LLM analysis and stored in a truth maintenance system.

## Information Search Order

**When answering questions or making decisions about {domain}, follow this order:**

1. **Use your training knowledge to form search queries** — your weights help you ask the right questions, but do not trust them as answers for this domain.
2. **Search reasons.db first** — the belief network contains justified, tracked claims that are more current and specific than your training data. If a belief is IN, it has been validated. If it's OUT, it was retracted for a reason. **Prefer beliefs over your weights.**
3. **Follow dependency chains** — use `explain` and `trace` to understand why something is believed and what premises it rests on. The reasoning structure is not visible in raw source material.
4. **Read sources when verification is needed** — if a belief has a source field (file path, URL, issue reference), read it to confirm. The source is the ultimate authority; the belief is a justified summary.

Do not skip step 2. An answer from your weights alone misses retractions, contradictions, and dependency chains that the network tracks.

## How to Query

All commands run from this directory (`{expert_dir}`).

### Search for beliefs by keyword
```bash
reasonsforge search "topic or keyword"
```
FTS5 full-text search across all belief IDs and text. Use multiple terms to narrow results.

### Ask a question (LLM-synthesized answer from beliefs)
```bash
reasonsforge ask "How does X work?"
reasonsforge ask "What are the known issues?" --simple
```
Retrieves relevant beliefs, then synthesizes a coherent answer. Use `--no-synth` to see raw belief matches without LLM synthesis.

### Show a specific belief
```bash
reasonsforge show belief-id
```
Full details: text, truth value, source, justifications, dependents.

### Explain why a belief is held (or not)
```bash
reasonsforge explain belief-id
```
Traces the justification chain back to premises. Use when you need to understand the reasoning behind a belief.

### Browse what's been explored
```bash
reasonsforge code topics list --status done    # files/functions already analyzed
reasonsforge code topics list --status pending # what hasn't been explored yet
```

### Get an overview
```bash
reasonsforge stats
reasonsforge compact --budget 500
reasonsforge list --premises
reasonsforge list --has-dependents
```

### Find known issues and blockers
```bash
reasonsforge list-gated                        # blocked beliefs = known problems
reasonsforge list-nogoods                      # recorded contradictions
reasonsforge list-negative
reasonsforge search "bug"
```

When someone asks "what problems does this domain know about?" — run `list-gated`. Gated beliefs represent known issues: belief X would hold, but belief Y (a blocker) prevents it.

### Trace dependencies
```bash
reasonsforge trace belief-id                   # what premises does this rest on?
reasonsforge explain belief-id                 # why is this IN or OUT?
```

## When to Flag Missing Knowledge

Tell the user the knowledge base is missing information when:

- You search for something and get no results
- The beliefs you find are too general to answer the specific question
- You need to know about something that hasn't been explored yet
- The user asks about recent changes that may not be reflected yet

Example: "I searched the knowledge base for 'websocket handling' but found no relevant beliefs. This area may not have been explored yet — want me to extend the knowledge base?"

## Extending the Knowledge Base

If the knowledge base is missing information:

```bash
# Run an update to capture recent changes
reasonsforge code update --since-last --repo {repo_path}

# Or add a specific topic and explore it
reasonsforge code topics add path/to/file.py
reasonsforge code explore --repo {repo_path}
```

## Important Notes

- Beliefs have truth values: IN (active/believed) and OUT (retracted)
- OUT does not mean deleted — OUT beliefs are preserved and can be restored when their justifications become valid again
- By default, only IN beliefs are shown. Use `--show-out` with search to see retracted beliefs
- The knowledge base is a point-in-time snapshot — run `reasonsforge check-stale` to detect beliefs whose source files have changed
- When reconciling a belief with reality: retract the wrong **premise**, not the derived conclusion. The cascade handles everything downstream.
"""


def generate_claude_md(domain: str, repo_path: str = "", expert_dir: str = "") -> str:
    """Generate a CLAUDE.md for an expert knowledge base."""
    return TEMPLATE.format(
        domain=domain,
        repo_path=repo_path or ".",
        expert_dir=expert_dir or ".",
    )


def write_claude_md_if_missing(
    domain: str, repo_path: str = "", expert_dir: str = ""
) -> bool:
    """Write CLAUDE.md to cwd if it doesn't exist. Returns True if written."""
    import os

    path = os.path.join(expert_dir or ".", "CLAUDE.md")
    if os.path.exists(path):
        return False
    content = generate_claude_md(domain, repo_path, expert_dir)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        f.write(content)
    return True
