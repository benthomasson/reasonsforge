"""Semantic clustering for belief selection and domain discovery.

KMeans-based clustering for cross-cluster sampling in derive.
HDBSCAN-based clustering for discovering natural topic domains.

Requires: pip install 'reasonsforge[cluster]'
"""

import random
from collections import Counter
from hashlib import sha256

try:
    from sentence_transformers import SentenceTransformer
    import numpy as np
    from sklearn.cluster import KMeans

    HAS_CLUSTER_DEPS = True
except ImportError:
    SentenceTransformer = None
    np = None
    KMeans = None
    HAS_CLUSTER_DEPS = False

try:
    import hdbscan as _hdbscan
    import umap as _umap

    HAS_HDBSCAN = True
except ImportError:
    _hdbscan = None
    _umap = None
    HAS_HDBSCAN = False

DEFAULT_MODEL = "all-MiniLM-L6-v2"


def _require_cluster_deps():
    if not HAS_CLUSTER_DEPS:
        raise ImportError(
            "sentence-transformers and scikit-learn are required for --cluster mode. "
            "Install them with: pip install 'reasonsforge[cluster]'"
        )


class ClusterCache:
    """Cache embeddings across derive rounds for --exhaust mode."""

    def __init__(self, model_name=DEFAULT_MODEL):
        _require_cluster_deps()
        self.model = SentenceTransformer(model_name)
        self.model_name = model_name
        self._cache = {}

    def embed(self, beliefs):
        """Embed belief texts, using cache for previously seen beliefs.

        Args:
            beliefs: {node_id: text} dict

        Returns:
            (ids_list, embeddings_array) — ordered consistently
        """
        ids = sorted(beliefs.keys())
        uncached_ids = []
        uncached_texts = []

        for nid in ids:
            text = beliefs[nid]
            key = (nid, sha256(text.encode()).hexdigest()[:16])
            if key not in self._cache:
                uncached_ids.append(nid)
                uncached_texts.append(text)

        if uncached_texts:
            new_embeddings = self.model.encode(uncached_texts, show_progress_bar=False)
            for i, nid in enumerate(uncached_ids):
                text = beliefs[nid]
                key = (nid, sha256(text.encode()).hexdigest()[:16])
                self._cache[key] = new_embeddings[i]

        embeddings = []
        for nid in ids:
            text = beliefs[nid]
            key = (nid, sha256(text.encode()).hexdigest()[:16])
            embeddings.append(self._cache[key])

        return ids, np.array(embeddings)


def _auto_k(n_beliefs, n_clusters=None, max_k=20):
    """Compute cluster count from belief count or explicit override."""
    if n_clusters is not None:
        k = max(n_clusters, 1)
    else:
        k = n_beliefs // 5
        k = min(k, max_k)
        k = max(k, 2)
    return min(k, n_beliefs)


def cluster_beliefs(
    beliefs, budget, seed=None, n_clusters=None, cache=None, model_name=DEFAULT_MODEL
):
    """Cluster beliefs and sample across cluster boundaries.

    Args:
        beliefs: {node_id: text} for IN non-derived beliefs
        budget: max beliefs to select
        seed: random seed for KMeans and sampling
        n_clusters: override automatic cluster count
        cache: optional ClusterCache for embedding reuse
        model_name: sentence-transformers model name

    Returns:
        (selected_ids, cluster_stats) where cluster_stats contains
        n_clusters, cluster_sizes, and embedding_model.
    """
    _require_cluster_deps()

    if len(beliefs) <= budget:
        return list(beliefs.keys()), {
            "n_clusters": 1,
            "cluster_sizes": [len(beliefs)],
            "embedding_model": model_name,
        }

    if cache is None:
        cache = ClusterCache(model_name)

    ids, embeddings = cache.embed(beliefs)

    k = _auto_k(len(beliefs), n_clusters, max_k=min(budget // 3, 20))

    km = KMeans(n_clusters=k, random_state=seed, n_init=10)
    labels = km.fit_predict(embeddings)

    clusters = {}
    for i, nid in enumerate(ids):
        clusters.setdefault(labels[i], []).append(nid)

    cluster_sizes = [len(clusters[c]) for c in sorted(clusters)]

    rng = random.Random(seed)
    base_per = budget // k
    remainder = budget % k

    selected = []
    sorted_labels = sorted(clusters, key=lambda c: -len(clusters[c]))
    for i, label in enumerate(sorted_labels):
        members = clusters[label]
        alloc = base_per + (1 if i < remainder else 0)
        alloc = min(alloc, len(members))
        selected.extend(rng.sample(members, alloc))

    return selected, {
        "n_clusters": k,
        "cluster_sizes": cluster_sizes,
        "embedding_model": cache.model_name,
    }


def cluster_beliefs_intra(
    beliefs,
    budget,
    round_num=0,
    seed=None,
    n_clusters=None,
    cache=None,
    model_name=DEFAULT_MODEL,
):
    """Cluster beliefs and focus budget on one cluster per round.

    Rotates through clusters via round_num % k, giving the LLM
    topically adjacent beliefs that are more likely to combine.

    Returns:
        (selected_ids, cluster_stats) with focus_cluster index.
    """
    _require_cluster_deps()

    if len(beliefs) <= budget:
        return list(beliefs.keys()), {
            "n_clusters": 1,
            "cluster_sizes": [len(beliefs)],
            "embedding_model": model_name,
            "focus_cluster": 0,
        }

    if cache is None:
        cache = ClusterCache(model_name)

    ids, embeddings = cache.embed(beliefs)

    k = _auto_k(len(beliefs), n_clusters, max_k=min(budget // 3, 20))

    km = KMeans(n_clusters=k, random_state=seed, n_init=10)
    labels = km.fit_predict(embeddings)

    clusters = {}
    for i, nid in enumerate(ids):
        clusters.setdefault(labels[i], []).append(nid)

    cluster_sizes = [len(clusters[c]) for c in sorted(clusters)]

    sorted_labels = sorted(clusters, key=lambda c: -len(clusters[c]))
    focus_idx = round_num % k
    focus_label = sorted_labels[focus_idx]
    members = clusters[focus_label]

    rng = random.Random(seed)
    alloc = min(budget, len(members))
    selected = rng.sample(members, alloc)

    return selected, {
        "n_clusters": k,
        "cluster_sizes": cluster_sizes,
        "embedding_model": cache.model_name,
        "focus_cluster": focus_idx,
    }


def list_clusters(
    beliefs, n_clusters=None, seed=None, cache=None, model_name=DEFAULT_MODEL
):
    """Cluster beliefs and return full cluster assignments.

    Args:
        beliefs: {node_id: text} dict
        n_clusters: override automatic cluster count
        seed: random seed for KMeans
        cache: optional ClusterCache for embedding reuse
        model_name: sentence-transformers model name

    Returns:
        {"clusters": [{"id": int, "beliefs": [{"id": str, "text": str}]}],
         "n_clusters": int, "embedding_model": str}
    """
    _require_cluster_deps()

    if len(beliefs) <= 3:
        return {
            "clusters": [
                {
                    "id": 0,
                    "beliefs": [
                        {"id": nid, "text": text}
                        for nid, text in sorted(beliefs.items())
                    ],
                }
            ],
            "n_clusters": 1,
            "embedding_model": model_name,
        }

    if cache is None:
        cache = ClusterCache(model_name)

    ids, embeddings = cache.embed(beliefs)

    k = _auto_k(len(beliefs), n_clusters)

    km = KMeans(n_clusters=k, random_state=seed, n_init=10)
    labels = km.fit_predict(embeddings)

    groups = {}
    for i, nid in enumerate(ids):
        groups.setdefault(int(labels[i]), []).append({"id": nid, "text": beliefs[nid]})

    clusters = [
        {"id": label, "beliefs": members}
        for label, members in sorted(groups.items(), key=lambda x: -len(x[1]))
    ]

    return {
        "clusters": clusters,
        "n_clusters": k,
        "embedding_model": cache.model_name,
    }


# ---------------------------------------------------------------------------
# HDBSCAN-based domain discovery
# ---------------------------------------------------------------------------

STOP_WORDS = {
    "the",
    "is",
    "a",
    "an",
    "of",
    "in",
    "to",
    "and",
    "for",
    "on",
    "with",
    "by",
    "at",
    "from",
    "not",
    "are",
    "that",
    "this",
    "be",
    "as",
    "or",
    "but",
    "it",
    "its",
    "has",
    "have",
    "was",
    "were",
    "can",
    "do",
    "does",
    "than",
    "no",
    "all",
    "each",
    "per",
    "vs",
    "when",
    "if",
    "more",
    "most",
    "may",
    "should",
    "must",
    "will",
    "between",
    "across",
    "through",
    "over",
    "under",
    "about",
    "into",
    "only",
    "both",
    "same",
    "other",
    "new",
    "one",
    "two",
    "three",
}


def _require_hdbscan():
    if not HAS_CLUSTER_DEPS:
        raise ImportError(
            "sentence-transformers and scikit-learn are required. "
            "Install with: pip install 'reasonsforge[cluster]'"
        )
    if not HAS_HDBSCAN:
        raise ImportError(
            "hdbscan and umap-learn are required for cluster discovery. "
            "Install with: pip install 'reasonsforge[cluster]'"
        )


def extract_top_terms(node_ids, n=5):
    """Extract most common meaningful terms from dashed node IDs."""
    words = []
    for nid in node_ids:
        words.extend(
            w for w in nid.split("-") if w and w not in STOP_WORDS and len(w) > 2
        )
    return [t[0] for t in Counter(words).most_common(n)]


def discover_clusters(
    db_path,
    min_cluster_size=15,
    min_samples=5,
    umap_neighbors=15,
    umap_min_dist=0.1,
    model_name=DEFAULT_MODEL,
):
    """Discover natural topic clusters using HDBSCAN on belief name embeddings.

    Returns:
        {
            "n_beliefs": int,
            "n_clusters": int,
            "n_noise": int,
            "clusters": [
                {
                    "id": int,
                    "size": int,
                    "in_count": int,
                    "out_count": int,
                    "retraction_rate": float,
                    "top_terms": [str],
                    "belief_ids": [str],
                }
            ],
        }
    """
    import sqlite3

    _require_hdbscan()

    model = SentenceTransformer(model_name)

    db = sqlite3.connect(db_path)
    rows = db.execute("SELECT id, truth_value FROM nodes").fetchall()
    db.close()

    node_ids = [r[0] for r in rows]
    statuses = [r[1] for r in rows]
    n = len(node_ids)

    if n == 0:
        return {
            "n_beliefs": 0,
            "n_clusters": 0,
            "n_noise": 0,
            "clusters": [],
            "noise_ids": [],
            "embedding_model": model_name,
        }

    name_texts = [nid.replace("-", " ") for nid in node_ids]
    name_vecs = model.encode(name_texts, show_progress_bar=True)

    reducer = _umap.UMAP(
        n_neighbors=umap_neighbors,
        min_dist=umap_min_dist,
        metric="cosine",
        random_state=42,
        compatibility_layout=True,
    )
    coords = reducer.fit_transform(name_vecs)

    clusterer = _hdbscan.HDBSCAN(
        min_cluster_size=min_cluster_size,
        min_samples=min_samples,
        metric="euclidean",
    )
    labels = clusterer.fit_predict(coords)

    n_clusters = len(set(labels)) - (1 if -1 in labels else 0)
    n_noise = int((labels == -1).sum())

    clusters = []
    for cid in sorted(set(labels)):
        if cid == -1:
            continue
        mask = labels == cid
        c_ids = [node_ids[i] for i in range(n) if mask[i]]
        c_statuses = [statuses[i] for i in range(n) if mask[i]]
        in_count = c_statuses.count("IN")
        out_count = c_statuses.count("OUT")
        clusters.append(
            {
                "id": int(cid),
                "size": len(c_ids),
                "in_count": in_count,
                "out_count": out_count,
                "retraction_rate": out_count / len(c_ids) if c_ids else 0,
                "top_terms": extract_top_terms(c_ids),
                "belief_ids": c_ids,
            }
        )

    clusters.sort(key=lambda c: c["size"], reverse=True)

    return {
        "n_beliefs": n,
        "n_clusters": n_clusters,
        "n_noise": n_noise,
        "noise_ids": [node_ids[i] for i in range(n) if labels[i] == -1],
        "clusters": clusters,
        "embedding_model": model_name,
    }
