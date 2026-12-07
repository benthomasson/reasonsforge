"""Post-processing validation of belief IDs cited in code review reports.

Checks cited belief IDs against the actual belief network to catch
hallucinated IDs, suggest corrections, and flag retracted beliefs.
"""

from __future__ import annotations

import re

BELIEF_REF_PATTERN = re.compile(
    r"\[BELIEF:\s*(?:VIOLATES|FIXES|CONSISTENT)\s*(?:—\s*)?([^\]]+)\]"
    r"|`([a-z][a-z0-9-]+(?:-[a-z0-9]+)+)`"
)

BELIEF_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]+(?:-[a-z0-9]+)+$")


def extract_cited_belief_ids(reviews) -> set[str]:
    """Extract all belief IDs cited in review changes."""
    cited = set()
    for review in reviews:
        for change in review.changes:
            if not change.reasoning:
                continue
            for match in BELIEF_REF_PATTERN.finditer(change.reasoning):
                bid = (match.group(1) or match.group(2) or "").strip()
                if bid and BELIEF_ID_PATTERN.match(bid):
                    cited.add(bid)
    return cited


def validate_belief_ids(
    cited_ids: set[str],
    db_path: str,
) -> dict[str, dict]:
    """Validate cited belief IDs against the belief network.

    Returns a dict mapping each cited ID to its validation result:
    - {"status": "valid", "truth_value": "IN"|"OUT"}
    - {"status": "retracted", "truth_value": "OUT"}
    - {"status": "corrected", "suggested_id": "...", "truth_value": "..."}
    - {"status": "not_found"}
    """
    from reasonsforge.api import _with_network, search

    if not cited_ids:
        return {}

    with _with_network(db_path) as net:
        all_ids = set(net.nodes.keys())
        results = {}

        for bid in cited_ids:
            if bid in net.nodes:
                node = net.nodes[bid]
                if node.truth_value == "OUT":
                    results[bid] = {
                        "status": "retracted",
                        "truth_value": "OUT",
                    }
                else:
                    results[bid] = {
                        "status": "valid",
                        "truth_value": node.truth_value,
                    }
            else:
                suggestion = _find_closest_id(bid, all_ids)
                if suggestion:
                    suggested_node = net.nodes[suggestion]
                    results[bid] = {
                        "status": "corrected",
                        "suggested_id": suggestion,
                        "truth_value": suggested_node.truth_value,
                    }
                else:
                    search_result = search(
                        query=bid.replace("-", " "),
                        db_path=db_path,
                        format="names-only",
                        include_out=True,
                    )
                    candidate = _extract_first_id(search_result)
                    if candidate and candidate in net.nodes:
                        suggested_node = net.nodes[candidate]
                        results[bid] = {
                            "status": "corrected",
                            "suggested_id": candidate,
                            "truth_value": suggested_node.truth_value,
                        }
                    else:
                        results[bid] = {"status": "not_found"}

        return results


def _find_closest_id(target: str, all_ids: set[str]) -> str | None:
    """Find the closest matching belief ID using word overlap."""
    target_words = set(target.split("-"))
    best_id = None
    best_score = 0

    for candidate in all_ids:
        candidate_words = set(candidate.split("-"))
        overlap = len(target_words & candidate_words)
        total = len(target_words | candidate_words)
        if total == 0:
            continue
        score = overlap / total
        if score > best_score and score >= 0.5:
            best_score = score
            best_id = candidate

    return best_id


def _extract_first_id(search_result: str) -> str | None:
    """Extract the first belief ID from a names-only search result."""
    for line in search_result.strip().split("\n"):
        line = line.strip().lstrip("- ")
        if BELIEF_ID_PATTERN.match(line):
            return line
    return None


def annotate_reviews(reviews, validation: dict[str, dict]) -> None:
    """Annotate review change reasoning with validation results in-place."""
    if not validation:
        return

    for review in reviews:
        for change in review.changes:
            if not change.reasoning:
                continue
            annotations = []
            for bid, result in validation.items():
                if bid not in change.reasoning:
                    continue
                status = result["status"]
                if status == "retracted":
                    annotations.append(f"⚠ `{bid}` is retracted (OUT)")
                elif status == "corrected":
                    suggested = result["suggested_id"]
                    annotations.append(
                        f"⚠ `{bid}` not found — did you mean `{suggested}`?"
                    )
                elif status == "not_found":
                    annotations.append(f"⚠ `{bid}` not found in belief network")
            if annotations:
                change.reasoning += "\n" + "\n".join(annotations)


def format_validation_summary(validation: dict[str, dict]) -> str:
    """Format validation results as a report section."""
    if not validation:
        return ""

    valid = [bid for bid, r in validation.items() if r["status"] == "valid"]
    retracted = [bid for bid, r in validation.items() if r["status"] == "retracted"]
    corrected = {
        bid: r["suggested_id"]
        for bid, r in validation.items()
        if r["status"] == "corrected"
    }
    not_found = [bid for bid, r in validation.items() if r["status"] == "not_found"]

    lines = ["## Belief ID Validation", ""]
    lines.append(
        f"Cited {len(validation)} belief(s): "
        f"{len(valid)} valid, "
        f"{len(retracted)} retracted, "
        f"{len(corrected)} corrected, "
        f"{len(not_found)} not found"
    )
    lines.append("")

    if retracted:
        lines.append("**Retracted beliefs cited as active:**")
        for bid in retracted:
            lines.append(f"- `{bid}` — this belief has been retracted (OUT)")
        lines.append("")

    if corrected:
        lines.append("**Incorrect IDs (suggested corrections):**")
        for bid, suggested in corrected.items():
            lines.append(f"- `{bid}` → `{suggested}`")
        lines.append("")

    if not_found:
        lines.append("**Hallucinated IDs (not in belief network):**")
        for bid in not_found:
            lines.append(f"- `{bid}`")
        lines.append("")

    return "\n".join(lines)
