"""JSON-based code review: parsing, belief validation, and report rendering.

Replaces the regex-based parse/format pipeline with structured JSON
that enables in-loop belief ID validation and template-based output.
"""

from __future__ import annotations

import json
import re

from . import (
    ChangeVerdict,
    Correctness,
    Integration,
    ModelReview,
    SelfReview,
    SpecCompliance,
    TestCoverage,
    Verdict,
)


def parse_json_review(model: str, response: str) -> ModelReview:
    """Parse a JSON review response into a ModelReview."""
    data = _extract_json(response)
    if data is None:
        return ModelReview(
            model=model,
            gate=Verdict.CONCERN,
            changes=[],
            raw_response=response,
        )

    changes = []
    for item in data.get("changes", []):
        bc = item.get("belief_compliance", {})
        if isinstance(bc, str):
            bc = {"status": bc, "belief_ids": [], "details": ""}

        belief_ids = bc.get("belief_ids", []) if isinstance(bc, dict) else []
        bc_status = bc.get("status", "N/A") if isinstance(bc, dict) else str(bc)
        bc_details = bc.get("details", "") if isinstance(bc, dict) else ""

        reasoning = item.get("reasoning", "")
        if bc_status.upper() not in ("N/A", "CONSISTENT") and belief_ids:
            ids_str = ", ".join(f"`{bid}`" for bid in belief_ids)
            reasoning = f"[BELIEF: {bc_status} — {ids_str}] {reasoning}"
            if bc_details:
                reasoning += f"\n{bc_details}"

        changes.append(
            ChangeVerdict(
                change_id=item.get("id", "unknown"),
                verdict=_parse_verdict(item.get("verdict", "CONCERN")),
                correctness=_parse_enum(item.get("correctness"), Correctness),
                spec_compliance=_parse_spec(item.get("spec_compliance")),
                test_coverage=_parse_enum(item.get("test_coverage"), TestCoverage),
                integration=_parse_enum(item.get("integration"), Integration),
                reasoning=reasoning,
            )
        )

    gate = Verdict.PASS
    for change in changes:
        if change.verdict == Verdict.BLOCK:
            gate = Verdict.BLOCK
            break
        elif change.verdict == Verdict.CONCERN:
            gate = Verdict.CONCERN

    if not changes:
        gate = Verdict.CONCERN

    sr_data = data.get("self_review", {})
    self_review = SelfReview(
        limitations=sr_data.get("limitations", "") if isinstance(sr_data, dict) else ""
    )

    feature_requests = data.get("feature_requests", [])
    if not isinstance(feature_requests, list):
        feature_requests = []

    summary = data.get("summary", "")
    if not isinstance(summary, str):
        summary = ""

    return ModelReview(
        model=model,
        gate=gate,
        changes=changes,
        raw_response=response,
        summary=summary,
        self_review=self_review,
        feature_requests=feature_requests,
    )


def extract_cited_belief_ids_from_json(response: str) -> set[str]:
    """Extract all belief IDs from the JSON review response."""
    data = _extract_json(response)
    if data is None:
        return set()

    cited = set()
    for item in data.get("changes", []):
        bc = item.get("belief_compliance", {})
        if isinstance(bc, dict):
            for bid in bc.get("belief_ids", []):
                if isinstance(bid, str) and bid:
                    cited.add(bid)
    return cited


def build_belief_feedback(validation: dict[str, dict]) -> str | None:
    """Build feedback text for invalid belief IDs to send back to the LLM."""
    issues = []
    for bid, result in validation.items():
        status = result["status"]
        if status == "retracted":
            issues.append(
                f"- `{bid}` exists but is RETRACTED (OUT). "
                f"Note this in your review or remove the citation."
            )
        elif status == "corrected":
            suggested = result["suggested_id"]
            issues.append(
                f"- `{bid}` does not exist. "
                f"The closest match is `{suggested}` — use that ID instead."
            )
        elif status == "not_found":
            issues.append(
                f"- `{bid}` does not exist in the belief network. "
                f"Remove this citation or find the correct ID from the beliefs list."
            )

    if not issues:
        return None

    return "\n".join(issues)


def format_json_review_report(
    reviews: list[ModelReview],
    diff_ref: str,
    gate: Verdict,
    disagreements: list[dict],
    spec_file: str | None = None,
    belief_validation: dict[str, dict] | None = None,
) -> str:
    """Render a review report from structured data."""
    lines = [
        "# Code Review Report",
        "",
        f"**Branch:** {diff_ref}",
        f"**Models:** {', '.join(r.model for r in reviews)}",
        f"**Gate:** [{gate.value}] {gate.value}",
    ]
    if spec_file:
        lines.append(f"**Spec:** {spec_file}")
    lines.append("")

    if disagreements:
        lines.append("## Disagreements")
        lines.append("")
        lines.append("The following changes have different verdicts across models:")
        lines.append("")
        for d in disagreements:
            verdict_str = ", ".join(f"{m}: {v}" for m, v in d["verdicts"].items())
            lines.append(f"- **{d['change_id']}** [{d['severity']}]: {verdict_str}")
        lines.append("")

    for review in reviews:
        lines.append(f"## {review.model} [{review.gate.value}]")
        lines.append("")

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

        if review.self_review and review.self_review.limitations:
            lines.append("### Self-Review")
            lines.append(f"**Limitations:** {review.self_review.limitations}")
            lines.append("")

        if review.feature_requests:
            lines.append("### Feature Requests")
            for req in review.feature_requests:
                lines.append(f"- {req}")
            lines.append("")

    if belief_validation:
        invalid = {
            bid: r for bid, r in belief_validation.items() if r["status"] != "valid"
        }
        if invalid:
            lines.append("## Belief ID Validation")
            lines.append("")
            valid_count = len(belief_validation) - len(invalid)
            lines.append(
                f"Cited {len(belief_validation)} belief(s): "
                f"{valid_count} valid, {len(invalid)} need attention"
            )
            lines.append("")
            for bid, result in invalid.items():
                status = result["status"]
                if status == "retracted":
                    lines.append(f"- `{bid}` — retracted (OUT)")
                elif status == "corrected":
                    lines.append(f"- `{bid}` → `{result['suggested_id']}`")
                elif status == "not_found":
                    lines.append(f"- `{bid}` — not found in belief network")
            lines.append("")

    return "\n".join(lines)


# --- Internal helpers ---


def _extract_json(response: str) -> dict | None:
    """Extract the JSON object from an LLM response."""
    fence = re.search(r"```(?:json)?\s*\n(.*?)\n\s*```", response, re.DOTALL)
    if fence:
        try:
            return json.loads(fence.group(1))
        except json.JSONDecodeError:
            pass

    try:
        return json.loads(response.strip())
    except json.JSONDecodeError:
        pass

    match = re.search(r"\{.*\}", response, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass

    return None


def _parse_verdict(text: str) -> Verdict:
    text = text.strip().upper()
    if text == "PASS":
        return Verdict.PASS
    elif text == "BLOCK":
        return Verdict.BLOCK
    return Verdict.CONCERN


_CORRECTNESS_MAP = {
    "VALID": Correctness.VALID,
    "QUESTIONABLE": Correctness.QUESTIONABLE,
    "BROKEN": Correctness.BROKEN,
}

_SPEC_MAP = {
    "MEETS": SpecCompliance.MEETS,
    "PARTIAL": SpecCompliance.PARTIAL,
    "VIOLATES": SpecCompliance.VIOLATES,
    "N/A": SpecCompliance.NA,
    "NA": SpecCompliance.NA,
}

_TEST_MAP = {
    "COVERED": TestCoverage.COVERED,
    "PARTIAL": TestCoverage.PARTIAL,
    "UNTESTED": TestCoverage.UNTESTED,
}

_INTEGRATION_MAP = {
    "WIRED": Integration.WIRED,
    "PARTIAL": Integration.PARTIAL,
    "MISSING": Integration.MISSING,
}


def _parse_enum(text, enum_cls):
    if not text:
        return None
    mapping = {
        Correctness: _CORRECTNESS_MAP,
        TestCoverage: _TEST_MAP,
        Integration: _INTEGRATION_MAP,
    }.get(enum_cls, {})
    return mapping.get(text.strip().upper())


def _parse_spec(text):
    if not text:
        return None
    return _SPEC_MAP.get(text.strip().upper())
