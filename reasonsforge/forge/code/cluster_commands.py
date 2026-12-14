"""Cluster discovery and extraction commands."""

import json
import os
import random
import sys
import tempfile
import time
from argparse import Namespace
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path


def cmd_cluster(args):
    """Dispatch cluster subcommands."""
    action = getattr(args, "cluster_command", None)
    if action == "discover":
        cmd_cluster_discover(args)
    elif action == "list":
        cmd_cluster_list(args)
    elif action == "extract":
        cmd_cluster_extract(args)
    elif action == "derive":
        cmd_cluster_derive(args)
    elif action == "batch-derive":
        cmd_cluster_batch_derive(args)
    elif action == "merge":
        cmd_cluster_merge(args)
    else:
        print(
            "Usage: reasonsforge cluster {discover,list,extract,derive,batch-derive,merge}",
            file=sys.stderr,
        )
        sys.exit(1)


def _get_clusters_path(args):
    """Get the path to the saved clusters JSON file."""
    explicit = getattr(args, "clusters_file", None)
    if explicit:
        return explicit
    db_path = getattr(args, "db", "reasons.db")
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "clusters.json")


def _get_db_path(args):
    """Get the database path from args."""
    return getattr(args, "db", "reasons.db")


def cmd_cluster_discover(args):
    """Discover natural topic clusters using HDBSCAN."""
    from ...cluster import discover_clusters

    db_path = _get_db_path(args)
    if not Path(db_path).exists():
        print(f"Error: {db_path} not found", file=sys.stderr)
        sys.exit(1)

    min_cluster_size = getattr(args, "min_cluster_size", 15)
    min_samples = getattr(args, "min_samples", 5)
    fmt = getattr(args, "format", "text")
    save = getattr(args, "save", False)

    print(f"Discovering clusters in {db_path}...", file=sys.stderr)
    result = discover_clusters(
        db_path,
        min_cluster_size=min_cluster_size,
        min_samples=min_samples,
    )

    if fmt == "json":
        out = {
            "n_beliefs": result["n_beliefs"],
            "n_clusters": result["n_clusters"],
            "n_noise": result["n_noise"],
            "clusters": [
                {
                    "id": c["id"],
                    "size": c["size"],
                    "in_count": c["in_count"],
                    "out_count": c["out_count"],
                    "retraction_rate": round(c["retraction_rate"], 4),
                    "top_terms": c["top_terms"],
                }
                for c in result["clusters"]
            ],
        }
        print(json.dumps(out, indent=2))
    else:
        n = result["n_beliefs"]
        nc = result["n_clusters"]
        nn = result["n_noise"]
        pct = f"{nn * 100 / n:.1f}%" if n > 0 else "0.0%"
        print(f"\n{n} beliefs → {nc} clusters, {nn} noise ({pct})\n")
        print(
            f"{'Cluster':>8s}  {'Size':>5s}  {'IN':>4s}  {'OUT':>4s}  "
            f"{'Retract%':>8s}  Top Terms"
        )
        print("-" * 80)
        for c in result["clusters"]:
            tag = f"C{c['id']}"
            terms = ", ".join(c["top_terms"])
            print(
                f"{tag:>8s}  {c['size']:>5d}  {c['in_count']:>4d}  "
                f"{c['out_count']:>4d}  {c['retraction_rate']:>7.1%}  {terms}"
            )

    if save:
        output_path = getattr(args, "output", None)
        clusters_path = output_path or _get_clusters_path(args)
        parent = os.path.dirname(os.path.abspath(clusters_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        save_data = {
            "n_beliefs": result["n_beliefs"],
            "n_clusters": result["n_clusters"],
            "n_noise": result["n_noise"],
            "embedding_model": result["embedding_model"],
            "clusters": [
                {
                    "id": c["id"],
                    "size": c["size"],
                    "in_count": c["in_count"],
                    "out_count": c["out_count"],
                    "retraction_rate": round(c["retraction_rate"], 4),
                    "top_terms": c["top_terms"],
                    "belief_ids": c["belief_ids"],
                }
                for c in result["clusters"]
            ],
            "noise_ids": result["noise_ids"],
        }
        with open(clusters_path, "w") as f:
            json.dump(save_data, f, indent=2)
        print(f"\nSaved to {clusters_path}", file=sys.stderr)


def cmd_cluster_list(args):
    """List discovered clusters from saved file."""
    clusters_path = _get_clusters_path(args)
    if not os.path.exists(clusters_path):
        print(
            "No clusters found. Run 'reasonsforge cluster discover --save' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(clusters_path) as f:
        data = json.load(f)

    min_size = getattr(args, "min_size", 0)
    search = getattr(args, "search", None)

    clusters = data["clusters"]
    if min_size > 0:
        clusters = [c for c in clusters if c["size"] >= min_size]
    if search:
        query = search.lower()
        clusters = [
            c
            for c in clusters
            if any(query in t.lower() for t in c.get("top_terms", []))
        ]

    if not clusters:
        print("No matching clusters.", file=sys.stderr)
        return

    print(
        f"{'Cluster':>8s}  {'Size':>5s}  {'IN':>4s}  {'OUT':>4s}  "
        f"{'Retract%':>8s}  Top Terms"
    )
    print("-" * 80)
    for c in clusters:
        tag = f"C{c['id']}"
        terms = ", ".join(c.get("top_terms", []))
        print(
            f"{tag:>8s}  {c['size']:>5d}  {c['in_count']:>4d}  "
            f"{c['out_count']:>4d}  {c['retraction_rate']:>7.1%}  {terms}"
        )

    print(
        f"\n{data['n_clusters']} clusters, {data['n_noise']} noise, "
        f"{data['n_beliefs']} total",
        file=sys.stderr,
    )


def cmd_cluster_extract(args):
    """Extract a cluster's beliefs into a new reasons.db."""
    clusters_path = _get_clusters_path(args)
    if not os.path.exists(clusters_path):
        print(
            "No clusters found. Run 'reasonsforge cluster discover --save' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(clusters_path) as f:
        data = json.load(f)

    cluster_id = args.cluster_id
    target_path = args.target
    source_db = _get_db_path(args)

    cluster = None
    for c in data["clusters"]:
        if c["id"] == cluster_id:
            cluster = c
            break

    if cluster is None:
        print(f"Error: Cluster {cluster_id} not found", file=sys.stderr)
        sys.exit(1)

    terms = ", ".join(cluster.get("top_terms", []))
    print(
        f"Extracting cluster C{cluster_id} ({cluster['size']} beliefs): {terms}",
        file=sys.stderr,
    )

    if Path(target_path).exists():
        print(f"Error: {target_path} already exists", file=sys.stderr)
        sys.exit(1)

    _extract_cluster(source_db, cluster, target_path)
    print(f"  → {target_path}", file=sys.stderr)


def cmd_cluster_derive(args):
    """Extract a cluster, run derive-review-repair, and merge results back."""
    from reasonsforge import api
    from reasonsforge.forge.llm import check_model_available
    from reasonsforge.forge.pipeline import _run_convergence_loop

    clusters_path = _get_clusters_path(args)
    if not os.path.exists(clusters_path):
        print(
            "No clusters found. Run 'reasonsforge cluster discover --save' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(clusters_path) as f:
        data = json.load(f)

    cluster_id = args.cluster_id
    source_db = os.path.abspath(_get_db_path(args))
    model = getattr(args, "model", "claude")
    rounds = getattr(args, "rounds", 3)
    max_derive_rounds = getattr(args, "max_derive_rounds", 10)

    cluster = None
    for c in data["clusters"]:
        if c["id"] == cluster_id:
            cluster = c
            break

    if cluster is None:
        print(f"Error: Cluster {cluster_id} not found", file=sys.stderr)
        sys.exit(1)

    if not check_model_available(model):
        print(f"Error: Model '{model}' not available", file=sys.stderr)
        sys.exit(1)

    terms = ", ".join(cluster.get("top_terms", []))
    print(
        f"=== Cluster Derive: C{cluster_id} ===",
        file=sys.stderr,
    )
    print(
        f"Cluster: {cluster['size']} beliefs ({terms})",
        file=sys.stderr,
    )
    print(f"Model: {model}", file=sys.stderr)
    print(f"Rounds: {rounds}", file=sys.stderr)
    print(file=sys.stderr)

    work_dir = getattr(args, "work_dir", None)
    no_merge = getattr(args, "no_merge", False)

    if no_merge and not work_dir:
        print(
            "Error: --no-merge requires --work-dir (temp dir would be deleted)",
            file=sys.stderr,
        )
        sys.exit(1)

    original_dir = os.getcwd()

    def _run_derive(work):
        work_db = os.path.join(work, "reasons.db")
        step_total = "2" if no_merge else "3"

        # Step 1: Extract (skip if work dir already has a reasons.db)
        if Path(work_db).exists():
            print(
                f"Step 1/{step_total}: Using existing reasons.db in work dir",
                file=sys.stderr,
            )
        else:
            print(f"Step 1/{step_total}: Extracting cluster...", file=sys.stderr)
            _extract_cluster(source_db, cluster, work_db)
            _write_cluster_meta(
                work,
                cluster_id,
                source_db,
                clusters_path,
                cluster["belief_ids"],
                cluster.get("top_terms", []),
            )

        # Step 2: Derive-review-repair
        print(f"Step 2/{step_total}: Running derive-review-repair...", file=sys.stderr)
        os.chdir(work)
        try:
            drr_args = Namespace(
                model=model,
                max_derive_rounds=max_derive_rounds,
                timeout=600,
                domain=f"Cluster C{cluster_id}: {terms}",
                namespace=None,
                search_rounds=0,
                verify_dedup=True,
                min_depth=None,
            )
            t0 = time.monotonic()
            summary = _run_convergence_loop(drr_args, rounds)
            elapsed = time.monotonic() - t0
        finally:
            os.chdir(original_dir)

        print(file=sys.stderr)
        print(f"  Cycles: {summary['cycles']}", file=sys.stderr)
        print(f"  Derived: {summary['total_derived']}", file=sys.stderr)
        print(f"  Reviewed: {summary['total_reviewed']}", file=sys.stderr)
        print(f"  Invalid: {summary['total_invalid']}", file=sys.stderr)
        converged = "yes" if summary["converged"] else "no"
        print(f"  Converged: {converged}", file=sys.stderr)
        print(f"  Duration: {_fmt_duration(elapsed)}", file=sys.stderr)
        print(file=sys.stderr)

        if summary["total_derived"] == 0:
            print("No derivations found. Nothing to merge.", file=sys.stderr)
            return

        if no_merge:
            # Export for later merge but don't import into source
            export_path = os.path.join(work, "network.json")
            export_data = api.export_network(db_path=work_db)
            Path(export_path).write_text(json.dumps(export_data, indent=2))
            print(f"Exported to {export_path} (merge deferred)", file=sys.stderr)
            return

        # Step 3: Export and merge back
        print("Step 3/3: Merging results back...", file=sys.stderr)
        export_path = os.path.join(work, "network.json")
        export_data = api.export_network(db_path=work_db)
        Path(export_path).write_text(json.dumps(export_data, indent=2))

        result = api.import_json(export_path, db_path=source_db, only_new=True)
        imported = result.get("nodes_imported", 0)
        skipped = result.get("nodes_skipped", 0)
        nogoods = result.get("nogoods_imported", 0)

        new_in_cluster = _update_clusters_json(work, export_path)

        print(file=sys.stderr)
        print(f"=== Cluster Derive Complete: C{cluster_id} ===", file=sys.stderr)
        print(f"Imported: {imported} new beliefs", file=sys.stderr)
        print(f"Skipped: {skipped} existing beliefs", file=sys.stderr)
        if nogoods:
            print(f"Nogoods: {nogoods}", file=sys.stderr)
        if new_in_cluster:
            print(
                f"Cluster updated: +{new_in_cluster} belief IDs in clusters.json",
                file=sys.stderr,
            )

    if work_dir:
        work = os.path.abspath(work_dir)
        os.makedirs(work, exist_ok=True)
        print(f"Work dir: {work}", file=sys.stderr)
        _run_derive(work)
    else:
        with tempfile.TemporaryDirectory(prefix=f"cluster-C{cluster_id}-") as tmp:
            _run_derive(tmp)


def _derive_cluster_worker(
    cluster_id,
    source_db,
    cluster_data,
    model,
    rounds,
    max_derive_rounds,
    work_dir,
    clusters_file=None,
):
    """Run extract-derive-export for one cluster. Runs in its own process."""
    from reasonsforge import api
    from reasonsforge.forge.pipeline import _run_convergence_loop

    os.makedirs(work_dir, exist_ok=True)
    work_db = os.path.join(work_dir, "reasons.db")
    terms = ", ".join(cluster_data.get("top_terms", []))

    t0 = time.monotonic()

    if not Path(work_db).exists():
        _extract_cluster(source_db, cluster_data, work_db)
        if clusters_file:
            _write_cluster_meta(
                work_dir,
                cluster_id,
                source_db,
                clusters_file,
                cluster_data["belief_ids"],
                cluster_data.get("top_terms", []),
            )

    os.chdir(work_dir)
    drr_args = Namespace(
        model=model,
        max_derive_rounds=max_derive_rounds,
        timeout=600,
        domain=f"Cluster C{cluster_id}: {terms}",
        namespace=None,
        search_rounds=0,
        verify_dedup=True,
        min_depth=None,
    )
    summary = _run_convergence_loop(drr_args, rounds)

    if summary["total_derived"] > 0:
        export_path = os.path.join(work_dir, "network.json")
        export_data = api.export_network(db_path=work_db)
        Path(export_path).write_text(json.dumps(export_data, indent=2))

    elapsed = time.monotonic() - t0
    return {
        "cluster_id": cluster_id,
        "elapsed": elapsed,
        "total_derived": summary["total_derived"],
        "converged": summary["converged"],
        "work_dir": work_dir,
    }


def cmd_cluster_batch_derive(args):
    """Run derive-review-repair on multiple clusters in parallel."""
    clusters_path = _get_clusters_path(args)
    if not os.path.exists(clusters_path):
        print(
            "No clusters found. Run 'reasonsforge cluster discover --save' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    with open(clusters_path) as f:
        data = json.load(f)

    source_db = os.path.abspath(_get_db_path(args))
    model = getattr(args, "model", "claude")
    rounds = getattr(args, "rounds", 3)
    max_derive_rounds = getattr(args, "max_derive_rounds", 10)
    workers_arg = getattr(args, "workers", 4)
    min_size = getattr(args, "min_size", 15)
    max_size = getattr(args, "max_size", None)
    work_dir = os.path.abspath(getattr(args, "work_dir", None) or "cluster-work")
    dry_run = getattr(args, "dry_run", False)

    clusters = [c for c in data["clusters"] if c["size"] >= min_size]
    if max_size:
        clusters = [c for c in clusters if c["size"] <= max_size]

    random.shuffle(clusters)

    limit = getattr(args, "limit", None)
    matched = len(clusters)
    if limit and limit < len(clusters):
        clusters = clusters[:limit]

    if not clusters:
        print("No clusters match the size criteria.", file=sys.stderr)
        return

    workers = len(clusters) if workers_arg == 0 else workers_arg

    limit_note = f", limited to {limit}" if limit and limit < matched else ""
    print("=== Cluster Batch Derive ===", file=sys.stderr)
    print(
        f"Clusters: {len(clusters)} of {matched} matched"
        f" (size {min_size}-{max_size or 'unlimited'}{limit_note})",
        file=sys.stderr,
    )
    print(f"Workers: {workers}", file=sys.stderr)
    print(f"Model: {model}", file=sys.stderr)
    print(f"Rounds: {rounds}", file=sys.stderr)
    print(f"Work dir: {work_dir}", file=sys.stderr)
    total_beliefs = sum(c["size"] for c in clusters)
    print(f"Total beliefs: {total_beliefs}", file=sys.stderr)
    print(file=sys.stderr)

    if dry_run:
        print(
            f"{'Cluster':>8s}  {'Size':>5s}  {'Retract%':>8s}  Top Terms",
            file=sys.stderr,
        )
        print("-" * 70, file=sys.stderr)
        for c in clusters:
            tag = f"C{c['id']}"
            terms = ", ".join(c.get("top_terms", []))
            print(
                f"{tag:>8s}  {c['size']:>5d}  {c.get('retraction_rate', 0):>7.1%}  {terms}",
                file=sys.stderr,
            )
        print(
            f"\nDry run — {len(clusters)} clusters would be processed.", file=sys.stderr
        )
        return

    os.makedirs(work_dir, exist_ok=True)

    t0 = time.monotonic()
    succeeded = 0
    failed = 0
    completed_work_dirs = []

    # Phase 1: Parallel derive (each process gets its own cwd and db)
    print("Phase 1: Parallel derive-review-repair...", file=sys.stderr)
    print(file=sys.stderr)

    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {}
        for c in clusters:
            cid = c["id"]
            cluster_work = os.path.join(work_dir, f"C{cid}")
            future = pool.submit(
                _derive_cluster_worker,
                cid,
                source_db,
                c,
                model,
                rounds,
                max_derive_rounds,
                cluster_work,
                clusters_file=clusters_path,
            )
            futures[future] = c

        for future in as_completed(futures):
            c = futures[future]
            cid = c["id"]
            terms = ", ".join(c.get("top_terms", []))
            try:
                result = future.result()
                elapsed_str = _fmt_duration(result["elapsed"])
                succeeded += 1
                completed_work_dirs.append(result["work_dir"])
                derived = result["total_derived"]
                print(
                    f"  C{cid} OK ({c['size']} beliefs, "
                    f"{derived} derived, {elapsed_str}): {terms}",
                    file=sys.stderr,
                )
            except Exception as e:
                failed += 1
                print(f"  C{cid} FAILED: {e}", file=sys.stderr)

    # Phase 2: Sequential merge (single writer — no SQLite contention)
    from reasonsforge import api

    print(file=sys.stderr)
    print("Phase 2: Sequential merge...", file=sys.stderr)
    total_imported = 0
    total_cluster_updated = 0
    for wd in completed_work_dirs:
        network_path = os.path.join(wd, "network.json")
        if not os.path.exists(network_path):
            continue
        result = api.import_json(network_path, db_path=source_db, only_new=True)
        imported = result.get("nodes_imported", 0)
        total_imported += imported
        new_in_cluster = _update_clusters_json(wd, network_path)
        total_cluster_updated += new_in_cluster
        cluster_name = os.path.basename(wd)
        extra = f", +{new_in_cluster} in cluster" if new_in_cluster else ""
        print(f"  {cluster_name}: {imported} new beliefs{extra}", file=sys.stderr)

    total_elapsed = time.monotonic() - t0
    print(file=sys.stderr)
    print("=== Batch Derive Complete ===", file=sys.stderr)
    print(f"Succeeded: {succeeded}/{len(clusters)}", file=sys.stderr)
    if failed:
        print(f"Failed: {failed}", file=sys.stderr)
    print(f"Total imported: {total_imported} new beliefs", file=sys.stderr)
    if total_cluster_updated:
        print(
            f"Clusters updated: +{total_cluster_updated} belief IDs in clusters.json",
            file=sys.stderr,
        )
    print(f"Duration: {_fmt_duration(total_elapsed)}", file=sys.stderr)


def cmd_cluster_merge(args):
    """Merge a cluster workspace back to the parent network.

    Reads cluster-meta.json from the workspace to find the source DB
    and clusters.json. Exports, imports new beliefs, and updates cluster
    membership.
    """
    from reasonsforge import api

    work_dir = os.path.abspath(args.work_dir)
    if not os.path.isdir(work_dir):
        print(f"Error: {work_dir} is not a directory", file=sys.stderr)
        sys.exit(1)

    meta = _read_cluster_meta(work_dir)
    if not meta:
        print(
            f"Error: No cluster-meta.json in {work_dir}. "
            "Was this created with 'cluster derive --work-dir'?",
            file=sys.stderr,
        )
        sys.exit(1)

    cluster_id = meta["cluster_id"]
    source_db = meta["source_db"]
    terms = ", ".join(meta.get("top_terms", []))

    if not os.path.exists(source_db):
        print(f"Error: Source database not found: {source_db}", file=sys.stderr)
        sys.exit(1)

    work_db = os.path.join(work_dir, "reasons.db")
    if not os.path.exists(work_db):
        print(f"Error: No reasons.db in {work_dir}", file=sys.stderr)
        sys.exit(1)

    print(f"=== Cluster Merge: C{cluster_id} ===", file=sys.stderr)
    print(f"Cluster: {terms}", file=sys.stderr)
    print(f"Source: {source_db}", file=sys.stderr)
    print(f"Workspace: {work_dir}", file=sys.stderr)
    print(file=sys.stderr)

    export_path = os.path.join(work_dir, "network.json")
    export_data = api.export_network(db_path=work_db)
    Path(export_path).write_text(json.dumps(export_data, indent=2))

    result = api.import_json(export_path, db_path=source_db, only_new=True)
    imported = result.get("nodes_imported", 0)
    skipped = result.get("nodes_skipped", 0)
    nogoods = result.get("nogoods_imported", 0)

    new_in_cluster = _update_clusters_json(work_dir, export_path)

    print(f"Imported: {imported} new beliefs", file=sys.stderr)
    print(f"Skipped: {skipped} existing beliefs", file=sys.stderr)
    if nogoods:
        print(f"Nogoods: {nogoods}", file=sys.stderr)
    if new_in_cluster:
        print(
            f"Cluster updated: +{new_in_cluster} belief IDs in clusters.json",
            file=sys.stderr,
        )


def _write_cluster_meta(
    work_dir, cluster_id, source_db, clusters_file, belief_ids, top_terms
):
    """Write cluster-meta.json to make the workspace self-describing."""
    from datetime import datetime, timezone

    meta = {
        "cluster_id": cluster_id,
        "source_db": os.path.abspath(source_db),
        "clusters_file": os.path.abspath(clusters_file),
        "original_belief_ids": sorted(belief_ids),
        "top_terms": top_terms,
        "extracted_at": datetime.now(timezone.utc).isoformat(),
    }
    meta_path = os.path.join(work_dir, "cluster-meta.json")
    Path(meta_path).write_text(json.dumps(meta, indent=2))
    return meta_path


def _read_cluster_meta(work_dir):
    """Read cluster-meta.json from a workspace. Returns dict or None."""
    meta_path = os.path.join(work_dir, "cluster-meta.json")
    if not os.path.exists(meta_path):
        return None
    with open(meta_path) as f:
        return json.load(f)


def _update_clusters_json(work_dir, network_json_path):
    """Add newly derived belief IDs to the cluster's entry in clusters.json.

    Reads cluster-meta.json from the workspace to find which clusters.json
    and cluster_id to update. Returns the number of new IDs added.
    """
    meta = _read_cluster_meta(work_dir)
    if not meta:
        return 0

    clusters_file = meta["clusters_file"]
    cluster_id = meta["cluster_id"]
    original_ids = set(meta["original_belief_ids"])

    if not os.path.exists(clusters_file) or not os.path.exists(network_json_path):
        return 0

    with open(network_json_path) as f:
        network = json.load(f)
    all_ids = set(network.get("nodes", {}).keys())
    new_ids = sorted(all_ids - original_ids)

    if not new_ids:
        return 0

    with open(clusters_file) as f:
        data = json.load(f)

    for c in data["clusters"]:
        if c["id"] == cluster_id:
            existing = set(c["belief_ids"])
            to_add = [nid for nid in new_ids if nid not in existing]
            if to_add:
                c["belief_ids"].extend(to_add)
                c["size"] = len(c["belief_ids"])
                with open(clusters_file, "w") as f:
                    json.dump(data, f, indent=2)
            return len(to_add)

    return 0


def _extract_cluster(source_db, cluster, target_path):
    """Extract a cluster's beliefs into a new reasons.db (internal helper)."""
    import sqlite3

    from reasonsforge.api import init_db

    target_dir = os.path.dirname(os.path.abspath(target_path))
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    init_db(db_path=target_path)

    source = sqlite3.connect(source_db)
    target = sqlite3.connect(target_path)

    belief_ids = set(cluster["belief_ids"])

    added = 0
    for row in source.execute("SELECT id, text, truth_value, metadata_json FROM nodes"):
        if row[0] in belief_ids:
            target.execute(
                "INSERT OR IGNORE INTO nodes (id, text, truth_value, metadata_json) "
                "VALUES (?, ?, ?, ?)",
                row,
            )
            added += 1

    copied_justs = 0
    for row in source.execute(
        "SELECT node_id, antecedents_json, outlist_json, label FROM justifications"
    ):
        node_id, ant_json, out_json, label = row
        if node_id not in belief_ids:
            continue
        antecedents = json.loads(ant_json)
        outlist = json.loads(out_json) if out_json else []
        if all(a in belief_ids for a in antecedents) and all(
            o in belief_ids for o in outlist
        ):
            target.execute(
                "INSERT OR IGNORE INTO justifications "
                "(node_id, antecedents_json, outlist_json, label) VALUES (?, ?, ?, ?)",
                row,
            )
            copied_justs += 1

    target.commit()
    source.close()
    target.close()

    print(
        f"  Extracted {added} beliefs, {copied_justs} justifications",
        file=sys.stderr,
    )


def _fmt_duration(seconds):
    """Format seconds into human-readable duration."""
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"
