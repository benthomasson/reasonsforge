"""Review derived beliefs for validity, sufficiency, and necessity.

Feeds each derived belief and its full justification chain back to an
LLM to evaluate whether the derivation is semantically sound, not just
structurally valid.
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

2. **Sufficient**: Are the listed antecedents enough to support this
   conclusion, or does the derivation require additional unstated
   assumptions?

3. **Necessary**: Are all antecedents load-bearing? Could any be removed
   without weakening the conclusion?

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


def format_belief_for_review(node_id, nodes):
    """Format one derived belief with antecedent texts for LLM review."""
    node = nodes.get(node_id)
    if not node:
        return ""

    lines = [f"### {node_id}"]
    lines.append(f"Claim: {node.get('text', '')}")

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
                    lines.append(f"- {ant_id}: {ant_node.get('text', '')}")
                else:
                    lines.append(f"- {ant_id}: (not found in network)")

        if outlist:
            lines.append("Unless (must be OUT):")
            for out_id in outlist:
                out_node = nodes.get(out_id)
                if out_node:
                    lines.append(f"- {out_id}: {out_node.get('text', '')}")
                else:
                    lines.append(f"- {out_id}: (not found in network)")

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


def run_review_batches(
    batches, process_batch, on_batch=None, parallel=0, item_label="items"
):
    """Run review batches under a uniform parallel/batch failure contract.

    Shared by the belief, justification, and premise review workers so
    all review subsystems behave identically:

    - ``process_batch(batch)`` produces the results for one batch.
    - A failed batch (LLM error, unparseable response) logs a WARN to
      stderr and is skipped; it never aborts the remaining batches.
    - Results are returned in requested batch order regardless of
      completion order when ``parallel > 0``.
    - ``on_batch`` (if given) is called after each successful batch with
      the cumulative result list, mirroring ``review_beliefs``.

    Args:
        batches: List of batches (each a list of IDs to review).
        process_batch: Callable(batch) -> list of result dicts.
        on_batch: Optional callback(all_results) after each batch.
        parallel: Number of concurrent workers (0 = sequential).
        item_label: Word used in the per-batch progress message.

    Returns: list of review result dicts in requested order.
    """
    all_results = []
    total_batches = len(batches)

    def _announce_complete(batch_num, results):
        print(
            f"  Batch {batch_num}/{total_batches} complete "
            f"({len(results)} results)",
            file=sys.stderr,
        )

    def _record(batch_num, results, announce=False):
        if announce:
            _announce_complete(batch_num, results)
        all_results.extend(results)
        if on_batch is not None:
            on_batch(all_results)

    if parallel > 0:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=parallel) as executor:
            futures = {
                batch_num: executor.submit(process_batch, batch)
                for batch_num, batch in enumerate(batches, 1)
            }
            # Deterministic: process futures in batch order, not completion
            # order, so callers can rely on the requested ordering.
            for batch_num in sorted(futures):
                try:
                    _record(batch_num, futures[batch_num].result(), announce=True)
                except Exception as e:
                    print(f"  WARN: batch {batch_num} failed: {e}", file=sys.stderr)
    else:
        for batch_num, batch in enumerate(batches, 1):
            print(
                f"  Reviewing batch {batch_num}/{total_batches} "
                f"({len(batch)} {item_label})...",
                file=sys.stderr,
            )
            try:
                _record(batch_num, process_batch(batch))
            except Exception as e:
                print(f"  WARN: batch {batch_num} failed: {e}", file=sys.stderr)

    return all_results


def review_beliefs(
    nodes,
    belief_ids=None,
    model="claude",
    timeout=300,
    batch_size=REVIEW_BATCH_SIZE,
    on_batch=None,
    parallel=0,
):
    """Review derived beliefs for validity, sufficiency, and necessity.

    Args:
        nodes: Dict of node_id -> node data from export_network().
        belief_ids: Optional list of specific IDs to review.
            If None, reviews all derived IN beliefs.
        model: LLM model to use for review.
        timeout: LLM timeout in seconds.
        batch_size: Number of beliefs per LLM call.
        on_batch: Optional callback(all_results) after each batch.
        parallel: Number of concurrent workers (0 = sequential).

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

    batches = [
        belief_ids[i : i + batch_size] for i in range(0, len(belief_ids), batch_size)
    ]

    def _process_batch(batch):
        beliefs_text = "\n\n".join(
            format_belief_for_review(nid, nodes) for nid in batch
        )
        prompt = REVIEW_PROMPT.format(beliefs=beliefs_text)
        response = invoke_model(prompt, model=model, timeout=timeout)
        results = parse_review_response(response)
        returned_ids = [result["id"] for result in results]
        if Counter(returned_ids) != Counter(batch):
            missing = list((Counter(batch) - Counter(returned_ids)).elements())
            unexpected = list((Counter(returned_ids) - Counter(batch)).elements())
            raise ValueError(
                "returned mismatched belief IDs (expected %d, got %d; "
                "missing=%s, unexpected=%s)"
                % (len(batch), len(returned_ids), missing, unexpected)
            )
        results_by_id = {}
        for result in results:
            results_by_id.setdefault(result["id"], []).append(result)
        return [results_by_id[nid].pop(0) for nid in batch]

    return run_review_batches(
        batches,
        _process_batch,
        on_batch=on_batch,
        parallel=parallel,
        item_label="beliefs",
    )
