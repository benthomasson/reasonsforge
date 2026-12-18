"""Review derived beliefs for validity, sufficiency, and necessity.

Feeds each derived belief and its full justification chain back to an
LLM to evaluate whether the derivation is semantically sound, not just
structurally valid. Each antecedent and outlist node is annotated with
its current truth value so the reviewer also consults blocker/gate
state: a justification only supports a belief while its antecedents are
IN and its outlist nodes are OUT.
"""

import json
import sys
from collections import Counter

from .llm import invoke_model

REVIEW_BATCH_SIZE = 20

REVIEW_PROMPT = """\
You are auditing derived beliefs in a Truth Maintenance System (TMS).
Each belief below was derived from its antecedents by an earlier LLM pass.
The system validated that the antecedents exist, but did not verify that
the reasoning from antecedents to conclusion is sound.

For each belief, evaluate three axes:

1. **Valid**: Does this conclusion logically follow from its antecedents?
   The antecedent texts are provided. Does the claim represent a sound
   inference, or is it a plausible-sounding leap?
   You must also consult the gate (outlist) state reported for each
   antecedent and outlist node. An antecedent that is currently OUT
   cannot support the conclusion, and an outlist node that is currently
   IN is an active blocker: a justification whose gate is violated is
   NOT valid support for the belief.

2. **Sufficient**: Are the listed antecedents enough to support this
   conclusion, or does the derivation require additional unstated
   assumptions? Take the gate state into account: a justification only
   counts as support while every one of its outlist nodes is OUT.

3. **Necessary**: Are all antecedents load-bearing? Could any be removed
   without weakening the conclusion? Also report outlist nodes that are
   load-bearing gates: an outlist node whose IN/OUT state determines
   whether the belief holds is necessary to the justification.

Return ONLY a JSON array. For each belief, one object:

```json
[
  {{
    "id": "belief-id",
    "valid": true,
    "sufficient": true,
    "necessary": false,
    "unnecessary_antecedents": ["ant-id-1"],
    "comment": "brief explanation",
    "scope_findings": [],
    "missing_property": "",
    "defeat_reason_type": ""
  }}
]
```

Rules:
- Return one object per belief reviewed, in the same order as presented.
- A belief may have multiple justifications (alternative support paths).
  It is valid if ANY justification is sound. Evaluate each independently.
- A justification is sound only if its gate is satisfied: every antecedent
  must be IN and every outlist node must be OUT. If an antecedent is OUT
  or an outlist node is IN (an active blocker), that justification does
  not support the belief.
- "unnecessary_antecedents" should be empty [] if all are necessary.
- "comment" should be a single sentence explaining the most important finding.
- Be rigorous: a conclusion that sounds reasonable but doesn't follow
  strictly from the antecedents is NOT valid.
- When "valid" is false, you MUST populate "scope_findings" and
  "missing_property". For each antecedent you examined, add an entry to
  "scope_findings" with:
    - "antecedent": the antecedent belief ID
    - "establishes": what that antecedent actually establishes
    - "does_not_establish": what the derived belief claims but this
      antecedent does not cover
  Set "missing_property" to the property the derived belief claims but
  no antecedent establishes. These fields enable structured defeaters
  that can be audited through the graph.
- When "valid" is false, also set "defeat_reason_type" to classify
  the logical failure mode. Use exactly one of:
    - "unsupported-conjunct": conclusion claims a property no antecedent establishes
    - "over-generalizes": conclusion universalizes from bounded evidence
    - "false-causal-claim": conclusion asserts causation from co-occurrence
    - "internal-contradiction": conclusion contradicts its own antecedents
    - "circular-reasoning": antecedent presupposes the conclusion
    - "missing-bridge": gap between subsystems not connected by antecedents
    - "scope-mismatch": antecedents cover a narrower scope than conclusion claims

## Beliefs to review

{beliefs}"""


DEFEAT_REASON_TYPES = [
    "unsupported-conjunct",
    "over-generalizes",
    "false-causal-claim",
    "internal-contradiction",
    "circular-reasoning",
    "missing-bridge",
    "scope-mismatch",
]

CLASSIFY_DEFEAT_REASON_PROMPT = """\
You are classifying the logical failure mode of a defeat verdict in a \
Truth Maintenance System. The defeater explains why a derived belief's \
justification is invalid.

Classify the failure mode as exactly one of:
- unsupported-conjunct: conclusion claims a property no antecedent establishes
- over-generalizes: conclusion universalizes from bounded evidence
- false-causal-claim: conclusion asserts causation from co-occurrence
- internal-contradiction: conclusion contradicts its own antecedents
- circular-reasoning: antecedent presupposes the conclusion
- missing-bridge: gap between subsystems not connected by antecedents
- scope-mismatch: antecedents cover a narrower scope than conclusion claims

Defeater text: {defeater_text}
Defeated belief: {defeated_text}

Respond with exactly one type from the list above, nothing else."""


def classify_defeat_reason(defeater_text, defeated_text, model, timeout):
    """Classify a defeater's logical failure mode via LLM.

    Returns one of the DEFEAT_REASON_TYPES or empty string on failure.
    """
    prompt = CLASSIFY_DEFEAT_REASON_PROMPT.format(
        defeater_text=defeater_text,
        defeated_text=defeated_text,
    )
    try:
        result = invoke_model(prompt, model=model, timeout=timeout)
    except Exception as e:
        print(f"  WARN: classification failed: {e}", file=sys.stderr)
        return ""
    result = result.strip().lower()
    if result in DEFEAT_REASON_TYPES:
        return result
    for t in DEFEAT_REASON_TYPES:
        if t in result:
            return t
    return ""


def _format_node_state(node, outlist_member=False):
    """Summarize a referenced node's current blocker/gate state.

    Returns a short parenthesized state for the LLM: whether the node is
    currently IN, OUT, or unknown. For outlist members the state is
    phrased in terms of gate satisfaction, since an IN outlist node is an
    active blocker that defeats the justification.
    """
    if not node:
        return "(state: unknown)"
    truth_value = node.get("truth_value", "")
    if truth_value == "IN":
        if outlist_member:
            return "(currently IN — ACTIVE BLOCKER: gate NOT satisfied)"
        return "(currently IN)"
    if truth_value == "OUT":
        if outlist_member:
            return "(currently OUT — gate satisfied)"
        return "(currently OUT)"
    return f"(state: {truth_value or 'unknown'})"


def gate_state(justification, nodes):
    """Evaluate whether a justification's gate is currently satisfied.

    A justification supports its belief only while every antecedent is IN
    and every outlist node is OUT. An IN outlist node is an active
    blocker; an OUT antecedent cannot support the conclusion.

    Returns: {"satisfied": bool, "active_blockers": [ids],
              "antecedents_not_in": [ids]}
    """
    antecedents = justification.get("antecedents", []) if justification else []
    outlist = justification.get("outlist", []) if justification else []
    active_blockers = [
        out_id
        for out_id in outlist
        if nodes.get(out_id, {}).get("truth_value") == "IN"
    ]
    antecedents_not_in = [
        ant_id
        for ant_id in antecedents
        if nodes.get(ant_id, {}).get("truth_value") != "IN"
    ]
    return {
        "satisfied": not active_blockers and not antecedents_not_in,
        "active_blockers": active_blockers,
        "antecedents_not_in": antecedents_not_in,
    }


def _format_gate_state(justification, nodes):
    """Format one justification's gate satisfaction for the review prompt."""
    state = gate_state(justification, nodes)
    if state["satisfied"]:
        return "Gate state: satisfied (all antecedents IN, all outlist nodes OUT)"
    reasons = []
    if state["active_blockers"]:
        reasons.append(
            "active blockers (IN outlist nodes): "
            + ", ".join(state["active_blockers"])
        )
    if state["antecedents_not_in"]:
        reasons.append(
            "antecedents not IN: " + ", ".join(state["antecedents_not_in"])
        )
    return "Gate state: NOT satisfied — " + "; ".join(reasons)


def format_belief_for_review(node_id, nodes):
    """Format one derived belief with antecedent texts for LLM review.

    Antecedent and outlist entries are annotated with each referenced
    node's current truth value, and each justification reports its gate
    state, so the reviewer consults blocker/gate state: an antecedent
    that is OUT cannot support the conclusion, and an outlist node that
    is IN is an active blocker that defeats the justification.
    """
    node = nodes.get(node_id)
    if not node:
        return ""

    lines = [f"### {node_id}"]
    lines.append(f"Claim: {node.get('text', '')}")
    lines.append(f"Current truth value: {node.get('truth_value', 'unknown')}")

    justs = node.get("justifications", [])
    for ji, j in enumerate(justs):
        antecedents = j.get("antecedents", [])
        outlist = j.get("outlist", [])
        label = j.get("label", "")

        if len(justs) > 1:
            lines.append(f"Justification {ji + 1}/{len(justs)}:")

        if antecedents:
            lines.append("Antecedents:")
            for ant_id in antecedents:
                ant_node = nodes.get(ant_id)
                if ant_node:
                    lines.append(
                        f"- {ant_id}: {ant_node.get('text', '')} "
                        f"{_format_node_state(ant_node)}"
                    )
                else:
                    lines.append(f"- {ant_id}: (not found in network)")

        if outlist:
            lines.append("Unless (must be OUT):")
            for out_id in outlist:
                out_node = nodes.get(out_id)
                if out_node:
                    lines.append(
                        f"- {out_id}: {out_node.get('text', '')} "
                        f"{_format_node_state(out_node, outlist_member=True)}"
                    )
                else:
                    lines.append(f"- {out_id}: (not found in network)")

        lines.append(_format_gate_state(j, nodes))

        if label:
            lines.append(f"Label: {label}")

    return "\n".join(lines)


def parse_review_response(response):
    """Extract review results JSON array from LLM response.

    Tries json.JSONDecoder.raw_decode at each '[' position to handle
    prose brackets before the JSON array and trailing text after it.
    """
    decoder = json.JSONDecoder()
    for i, ch in enumerate(response):
        if ch != "[":
            continue
        try:
            items, _ = decoder.raw_decode(response, i)
        except json.JSONDecodeError:
            continue
        if not isinstance(items, list):
            continue
        results = []
        for item in items:
            if not isinstance(item, dict) or "id" not in item:
                continue
            results.append(
                {
                    "id": item["id"],
                    "valid": item.get("valid", True),
                    "sufficient": item.get("sufficient", True),
                    "necessary": item.get("necessary", True),
                    "unnecessary_antecedents": item.get("unnecessary_antecedents", []),
                    "comment": item.get("comment", ""),
                    "scope_findings": item.get("scope_findings", []),
                    "missing_property": item.get("missing_property", ""),
                    "defeat_reason_type": item.get("defeat_reason_type", ""),
                }
            )
        if results:
            return results
    return []


def review_beliefs(
    nodes,
    belief_ids=None,
    model="claude",
    timeout=300,
    batch_size=REVIEW_BATCH_SIZE,
    on_batch=None,
):
    """Review derived beliefs for validity, sufficiency, and necessity.

    Args:
        nodes: Dict of node_id -> node data from export_network().
        belief_ids: Optional list of specific IDs to review.
            If None, reviews all derived IN beliefs.
        model: LLM model to use for review.
        timeout: LLM timeout in seconds.
        batch_size: Number of beliefs per LLM call.

    Returns: list of review result dicts.
    """
    if belief_ids is None:
        belief_ids = [
            nid
            for nid, node in sorted(nodes.items())
            if node.get("truth_value") == "IN"
            and node.get("justifications")
            and len(node["justifications"]) > 0
        ]
    else:
        belief_ids = [
            nid
            for nid in belief_ids
            if nid in nodes
            and nodes[nid].get("justifications")
            and len(nodes[nid]["justifications"]) > 0
        ]

    if not belief_ids:
        return []

    all_results = []
    total_batches = (len(belief_ids) + batch_size - 1) // batch_size

    for i in range(0, len(belief_ids), batch_size):
        batch = belief_ids[i : i + batch_size]
        batch_num = i // batch_size + 1
        print(
            f"  Reviewing batch {batch_num}/{total_batches} ({len(batch)} beliefs)...",
            file=sys.stderr,
        )

        beliefs_text = "\n\n".join(
            format_belief_for_review(nid, nodes) for nid in batch
        )
        prompt = REVIEW_PROMPT.format(beliefs=beliefs_text)

        try:
            response = invoke_model(prompt, model=model, timeout=timeout)
            results = parse_review_response(response)
            returned_ids = [result["id"] for result in results]
            if Counter(returned_ids) != Counter(batch):
                missing = list((Counter(batch) - Counter(returned_ids)).elements())
                unexpected = list((Counter(returned_ids) - Counter(batch)).elements())
                print(
                    "  WARN: batch %d returned mismatched belief IDs "
                    "(expected %d, got %d; missing=%s, unexpected=%s); "
                    "discarding batch"
                    % (batch_num, len(batch), len(returned_ids), missing, unexpected),
                    file=sys.stderr,
                )
                continue
            results_by_id = {}
            for result in results:
                results_by_id.setdefault(result["id"], []).append(result)
            results = [results_by_id[nid].pop(0) for nid in batch]
            all_results.extend(results)
            if on_batch is not None:
                on_batch(all_results)
        except Exception as e:
            print(f"  WARN: batch {batch_num} failed: {e}", file=sys.stderr)

    return all_results
