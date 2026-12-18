"""Standalone story generation for forge-job container."""

import argparse
import json
import random
import sqlite3
import sys
import urllib.request


def request_api(url, token, data=None, method="GET"):
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        print(f"  API error: {e}", file=sys.stderr)
        return None


def progress(edge_url, token, task_id, tenant_id, stage, percent=0):
    if edge_url and token and task_id:
        request_api(
            f"{edge_url}/tenants/{tenant_id}/tasks/{task_id}/progress",
            token,
            {"stage": stage, "percent": percent},
            "POST",
        )


def load_beliefs(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    nodes = [
        dict(r)
        for r in conn.execute(
            "SELECT id, text, truth_value, source, metadata, created_at, updated_at FROM nodes"
        ).fetchall()
    ]
    for n in nodes:
        n["_meta"] = json.loads(n["metadata"]) if n.get("metadata") else {}
    justs = [
        dict(r)
        for r in conn.execute(
            "SELECT node_id, antecedents_json, outlist_json FROM justifications"
        ).fetchall()
    ]
    for j in justs:
        j["antecedents"] = (
            json.loads(j["antecedents_json"]) if j["antecedents_json"] else []
        )
        j["outlist"] = json.loads(j["outlist_json"]) if j["outlist_json"] else []
    conn.close()
    return nodes, justs


def find_gated(justs, node_map):
    gated, seen = [], set()
    for j in justs:
        if not j["outlist"]:
            continue
        node = node_map.get(j["node_id"])
        if not node or node["truth_value"] != "OUT":
            continue
        if node["_meta"].get("superseded_by") or j["node_id"] in seen:
            continue
        blockers = [
            (bid, node_map[bid]["text"])
            for bid in j["outlist"]
            if bid in node_map and node_map[bid]["truth_value"] == "IN"
        ]
        if not blockers:
            continue
        antecedents = [
            (aid, node_map[aid]["text"]) for aid in j["antecedents"] if aid in node_map
        ]
        gated.append(
            {
                "node_id": node["id"],
                "node_text": node["text"],
                "blockers": blockers,
                "antecedents": antecedents,
            }
        )
        seen.add(j["node_id"])
    return gated


def extract_topics(in_nodes):
    topic_counts = {}
    has_sources = False
    for i, n in enumerate(in_nodes):
        src = n.get("source", "")
        if src:
            has_sources = True
            fname = src.rsplit("/", 1)[-1]
            topic = fname.removesuffix(".md")
            topic_counts.setdefault(topic, []).append(i)
    if not has_sources:
        topic_counts.clear()
        stop = {
            "a",
            "an",
            "the",
            "is",
            "are",
            "was",
            "were",
            "in",
            "on",
            "at",
            "to",
            "for",
            "of",
            "and",
            "or",
            "not",
            "as",
            "by",
            "via",
            "can",
            "with",
            "from",
            "than",
            "that",
            "this",
            "be",
            "has",
            "have",
            "it",
        }
        for i, n in enumerate(in_nodes):
            for w in (
                n["id"].replace("-", " ").replace(".", " ").replace("_", " ").split()
            ):
                if len(w) > 2 and w.lower() not in stop:
                    topic_counts.setdefault(w.lower(), []).append(i)
    topics = [(name, idx) for name, idx in topic_counts.items() if len(idx) >= 3]
    topics.sort(key=lambda t: len(t[1]), reverse=True)
    return topics[:50]


def parse_response(content):
    title, body, belief_ids = "", content.strip(), []
    if "TITLE:" in content:
        after = content.split("TITLE:", 1)[1].strip()
        nl = after.find("\n")
        if nl >= 0:
            title, body = after[:nl].strip(), after[nl:].strip()
        else:
            title, body = after.strip(), ""
    if "BELIEFS:" in body:
        parts = body.rsplit("BELIEFS:", 1)
        body = parts[0].strip()
        belief_ids = [b.strip() for b in parts[1].split(",") if b.strip()]
    return {"title": title, "body": body, "belief_ids": belief_ids}


def gen_insight(sample, domain, model, invoke):
    beliefs = "\n".join(f"[{n['id']}] {n['text']}" for n in sample)
    prompt = (
        f'You are a research analyst examining the "{domain}" knowledge domain. '
        "Given these beliefs, identify one non-obvious insight.\n\n"
        "Write 2-3 concise paragraphs. Refer to beliefs by their IDs.\n\n"
        f"Available beliefs:\n{beliefs}\n\n"
        "Start with TITLE: then the analysis.\n"
        "End with BELIEFS: comma-separated IDs."
    )
    return parse_response(invoke(prompt, model))


def gen_gated(gated, domain, model, invoke):
    blockers = "\n".join(f"  - [{b}] {t}" for b, t in gated["blockers"])
    antes = (
        "\n".join(f"  - [{a}] {t}" for a, t in gated["antecedents"]) or "  (premise)"
    )
    prompt = (
        f'Analyzing "{domain}" for logical tensions.\n\n'
        f"**Gated (OUT):** [{gated['node_id']}] {gated['node_text']}\n"
        f"**Depends on:**\n{antes}\n**Blocked by:**\n{blockers}\n\n"
        "Write 1-2 paragraphs explaining the tension.\n"
        "Start with TITLE:. End with BELIEFS: IDs."
    )
    return parse_response(invoke(prompt, model))


def gen_recent(sample, domain, model, invoke):
    beliefs = "\n".join(
        f"[{n['id']}] {n['text']} (updated: {n.get('updated_at', '')})" for n in sample
    )
    prompt = (
        f'Analyzing recent changes in "{domain}". '
        "Identify emerging patterns or shifts.\n\n"
        "Write 2-3 concise paragraphs.\n\n"
        f"Recently changed:\n{beliefs}\n\n"
        "Start with TITLE:. End with BELIEFS: IDs."
    )
    return parse_response(invoke(prompt, model))


def gen_lesson(sample, topic, domain, model, invoke):
    beliefs = "\n".join(f"[{n['id']}] {n['text']}" for n in sample)
    prompt = (
        f'Create a lesson about "{topic}" from "{domain}".\n\n'
        "Write 3-5 clear paragraphs. Refer to beliefs by ID.\n\n"
        f"Beliefs:\n{beliefs}\n\n"
        "Start with TITLE:. End with BELIEFS: IDs."
    )
    parsed = parse_response(invoke(prompt, model))
    parsed["topic"] = topic
    return parsed


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("--model", default="openai:gpt-5.6-luna")
    p.add_argument("--domain", default="")
    p.add_argument("--domain-id", required=True)
    p.add_argument("--tenant-id", required=True)
    p.add_argument("--max-stories", type=int, default=8)
    p.add_argument("--algorithms", default="insight,gated,recent,lesson")
    p.add_argument("--edge-url", default="")
    p.add_argument("--edge-token", default="")
    p.add_argument("--task-id", default="")
    args = p.parse_args()

    from reasonsforge.forge.llm import invoke_sync

    nodes, justs = load_beliefs(args.db)
    in_nodes = [n for n in nodes if n["truth_value"] == "IN"]
    if not in_nodes:
        print("No IN beliefs", file=sys.stderr)
        return

    node_map = {n["id"]: n for n in nodes}
    gated = find_gated(justs, node_map)
    recent = sorted(
        in_nodes,
        key=lambda n: max(n.get("updated_at", ""), n.get("created_at", "")),
        reverse=True,
    )[:40]
    topics = extract_topics(in_nodes)
    algos = [a for a in args.algorithms.split(",") if a]

    active = []
    if "insight" in algos:
        active.append("insight")
    if "gated" in algos and gated:
        active.append("gated")
    if "recent" in algos:
        active.append("recent")
    if "lesson" in algos and topics:
        active.append("lesson")
    if not active:
        active = ["insight"]

    print(f"[stories] {len(in_nodes)} IN beliefs, algos={active}", file=sys.stderr)

    created = 0
    gated_idx = recent_idx = lesson_idx = 0

    for si in range(args.max_stories):
        algo = active[si % len(active)]
        pct = int((si / args.max_stories) * 85) + 10
        progress(
            args.edge_url,
            args.edge_token,
            args.task_id,
            args.tenant_id,
            f"generating ({algo})",
            pct,
        )

        try:
            if algo == "gated" and gated_idx < len(gated):
                story = gen_gated(
                    gated[gated_idx], args.domain, args.model, invoke_sync
                )
                gated_idx += 1
            elif algo == "recent":
                sz = min(20, len(recent))
                start = min(recent_idx, max(0, len(recent) - sz))
                sample = recent[start : start + sz]
                recent_idx = start + sz
                story = gen_recent(sample, args.domain, args.model, invoke_sync)
            elif algo == "lesson" and topics:
                name, indices = topics[lesson_idx % len(topics)]
                lesson_idx += 1
                sample = [in_nodes[i] for i in indices[:30]]
                story = gen_lesson(sample, name, args.domain, args.model, invoke_sync)
            else:
                sample = random.sample(in_nodes, min(20, len(in_nodes)))
                story = gen_insight(sample, args.domain, args.model, invoke_sync)

            if story:
                story["domain_id"] = args.domain_id
                story["tenant_id"] = args.tenant_id
                story["model"] = args.model
                story["algorithm"] = algo
                result = request_api(
                    f"{args.edge_url}/stories", args.edge_token, story, "POST"
                )
                if result:
                    created += 1
                    print(
                        f"[stories] created {algo}: {story['title'][:60]}",
                        file=sys.stderr,
                    )
                else:
                    print(f"[stories] failed to upload {algo} story", file=sys.stderr)
        except Exception as e:
            print(f"[stories] {algo} failed: {e}", file=sys.stderr)

    # Report completion
    if args.edge_url and args.edge_token and args.task_id:
        request_api(
            f"{args.edge_url}/tenants/{args.tenant_id}/tasks/{args.task_id}/result",
            args.edge_token,
            {"stories_created": created},
            "POST",
        )

    print(f"[stories] done: {created} stories created", file=sys.stderr)


if __name__ == "__main__":
    main()
