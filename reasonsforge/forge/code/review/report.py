"""Report generation for code review results."""

from . import AggregateReview, ChangeVerdict, ModelReview, Verdict


def format_verdict_badge(verdict: Verdict) -> str:
    if verdict == Verdict.PASS:
        return "[PASS]"
    elif verdict == Verdict.CONCERN:
        return "[CONCERN]"
    elif verdict == Verdict.ERROR:
        return "[ERROR]"
    return "[BLOCK]"


def format_model_review(review: ModelReview) -> str:
    lines = [f"## {review.model} {format_verdict_badge(review.gate)}", ""]

    if review.summary:
        lines.append(f"**Summary:** {review.summary}")
        lines.append("")
        lines.append("")

    if not review.changes and review.raw_response:
        lines.append(review.raw_response.strip())
        lines.append("")
    else:
        for change in review.changes:
            lines.append(f"### {change.change_id}")
            lines.append(f"**Verdict:** {change.verdict.value}")
            if change.correctness:
                lines.append(f"**Correctness:** {change.correctness.value}")
            if change.spec_compliance:
                lines.append(f"**Spec Compliance:** {change.spec_compliance.value}")
            if change.test_coverage:
                lines.append(f"**Test Coverage:** {change.test_coverage.value}")
            if change.integration:
                lines.append(f"**Integration:** {change.integration.value}")
            if change.reasoning:
                lines.append(f"\n{change.reasoning}")
            lines.append("")

    if review.self_review:
        lines.append("### Self-Review")
        if review.self_review.limitations:
            lines.append(f"**Limitations:** {review.self_review.limitations}")
        lines.append("")

    if review.feature_requests:
        lines.append("### Feature Requests")
        for req in review.feature_requests:
            lines.append(f"- {req}")
        lines.append("")

    return "\n".join(lines)


def format_disagreements(disagreements: list[dict]) -> str:
    if not disagreements:
        return ""
    lines = [
        "## Disagreements",
        "",
        "The following changes have different verdicts across models:",
        "",
    ]
    for d in disagreements:
        verdict_str = ", ".join(f"{m}: {v}" for m, v in d["verdicts"].items())
        lines.append(f"- **{d['change_id']}** [{d['severity']}]: {verdict_str}")
    lines.append("")
    return "\n".join(lines)


def format_aggregate_review(review: AggregateReview) -> str:
    lines = [
        "# Code Review Report",
        "",
        f"**Branch:** {review.diff_ref}",
        f"**Models:** {', '.join(review.models)}",
        f"**Gate:** {format_verdict_badge(review.gate)} {review.gate.value}",
    ]
    if review.spec_file:
        lines.append(f"**Spec:** {review.spec_file}")
    lines.append("")
    if review.disagreements:
        lines.append(format_disagreements(review.disagreements))
    for model_review in review.reviews:
        lines.append(format_model_review(model_review))
    return "\n".join(lines)


def format_pr_comment(review: AggregateReview, full_report: str | None = None) -> str:
    """Format review for PR comment: human summary + collapsed full output.

    Args:
        review: The aggregate review result.
        full_report: Pre-formatted full report string (may include appended
            sections like Belief Impact). If None, generates from review.
    """
    lines = [
        f"# Code Review: {format_verdict_badge(review.gate)} {review.gate.value}",
        "",
        f"**Branch:** {review.diff_ref}",
        f"**Models:** {', '.join(review.models)}",
        "",
    ]

    summaries = [mr.summary for mr in review.reviews if mr.summary]
    if summaries:
        lines.append(summaries[0])
        lines.append("")

    if review.disagreements:
        lines.append(format_disagreements(review.disagreements))

    seen: dict[str, ChangeVerdict] = {}
    for mr in review.reviews:
        for change in mr.changes:
            if change.verdict not in (Verdict.CONCERN, Verdict.BLOCK):
                continue
            existing = seen.get(change.change_id)
            if existing is None or (
                change.verdict == Verdict.BLOCK and existing.verdict != Verdict.BLOCK
            ):
                seen[change.change_id] = change
    findings = list(seen.values())

    if findings:
        lines.append("## Findings")
        lines.append("")
        for change in findings:
            badge = format_verdict_badge(change.verdict)
            lines.append(f"- **{change.change_id}** {badge}")
            axes = []
            if change.correctness and change.correctness.value != "VALID":
                axes.append(f"Correctness: {change.correctness.value}")
            if change.spec_compliance and change.spec_compliance.value not in (
                "N/A",
                "MEETS",
            ):
                axes.append(f"Spec: {change.spec_compliance.value}")
            if change.test_coverage and change.test_coverage.value != "COVERED":
                axes.append(f"Tests: {change.test_coverage.value}")
            if change.integration and change.integration.value != "WIRED":
                axes.append(f"Integration: {change.integration.value}")
            if axes:
                lines.append(f"  {' · '.join(axes)}")
        lines.append("")
    else:
        lines.append("No concerns or blockers found.")
        lines.append("")

    if full_report is None:
        full_report = format_aggregate_review(review)
    lines.append("<details>")
    lines.append("<summary>Full review details</summary>")
    lines.append("")
    lines.append(full_report)
    lines.append("")
    lines.append("</details>")

    return "\n".join(lines)


def format_summary(review: AggregateReview) -> str:
    lines = [
        f"Gate: {review.gate.value}",
        f"Models: {', '.join(review.models)}",
    ]
    if review.disagreements:
        high = sum(1 for d in review.disagreements if d["severity"] == "HIGH")
        med = sum(1 for d in review.disagreements if d["severity"] == "MEDIUM")
        low = sum(1 for d in review.disagreements if d["severity"] == "LOW")
        lines.append(f"Disagreements: {high} high, {med} medium, {low} low")

    blocks = concerns = passes = errors = 0
    for mr in review.reviews:
        for change in mr.changes:
            if change.verdict == Verdict.ERROR:
                errors += 1
            elif change.verdict == Verdict.BLOCK:
                blocks += 1
            elif change.verdict == Verdict.CONCERN:
                concerns += 1
            else:
                passes += 1
    verdict_parts = [f"{passes} pass", f"{concerns} concern", f"{blocks} block"]
    if errors:
        verdict_parts.append(f"{errors} error")
    lines.append(f"Verdicts: {', '.join(verdict_parts)}")
    return "\n".join(lines)
