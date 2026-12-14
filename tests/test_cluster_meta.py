"""Tests for cluster workspace metadata and clusters.json updates."""

import json
import os

import pytest


@pytest.fixture
def work_dir(tmp_path):
    """Create a temporary workspace directory."""
    wd = tmp_path / "C36"
    wd.mkdir()
    return str(wd)


@pytest.fixture
def clusters_file(tmp_path):
    """Create a clusters.json with two clusters."""
    path = tmp_path / "clusters.json"
    data = {
        "n_beliefs": 500,
        "n_clusters": 2,
        "n_noise": 50,
        "embedding_model": "all-MiniLM-L6-v2",
        "clusters": [
            {
                "id": 36,
                "size": 3,
                "in_count": 2,
                "out_count": 1,
                "retraction_rate": 0.1,
                "top_terms": ["mcp", "server", "provider"],
                "belief_ids": ["b1", "b2", "b3"],
            },
            {
                "id": 42,
                "size": 2,
                "in_count": 1,
                "out_count": 0,
                "retraction_rate": 0.0,
                "top_terms": ["auth", "token"],
                "belief_ids": ["b10", "b11"],
            },
        ],
        "noise_ids": ["n1", "n2"],
    }
    path.write_text(json.dumps(data, indent=2))
    return str(path)


class TestWriteClusterMeta:
    def test_creates_meta_file(self, work_dir, clusters_file):
        from reasonsforge.forge.code.cluster_commands import _write_cluster_meta

        _write_cluster_meta(
            work_dir,
            36,
            "/tmp/source.db",
            clusters_file,
            ["b1", "b2", "b3"],
            ["mcp", "server"],
        )

        meta_path = os.path.join(work_dir, "cluster-meta.json")
        assert os.path.exists(meta_path)
        with open(meta_path) as f:
            meta = json.load(f)
        assert meta["cluster_id"] == 36
        assert meta["source_db"] == "/tmp/source.db"
        assert meta["clusters_file"] == os.path.abspath(clusters_file)
        assert meta["original_belief_ids"] == ["b1", "b2", "b3"]
        assert meta["top_terms"] == ["mcp", "server"]
        assert "extracted_at" in meta

    def test_sorts_belief_ids(self, work_dir, clusters_file):
        from reasonsforge.forge.code.cluster_commands import _write_cluster_meta

        _write_cluster_meta(
            work_dir,
            36,
            "/tmp/source.db",
            clusters_file,
            ["b3", "b1", "b2"],
            ["mcp"],
        )

        with open(os.path.join(work_dir, "cluster-meta.json")) as f:
            meta = json.load(f)
        assert meta["original_belief_ids"] == ["b1", "b2", "b3"]


class TestReadClusterMeta:
    def test_reads_existing_meta(self, work_dir):
        from reasonsforge.forge.code.cluster_commands import _read_cluster_meta

        meta = {"cluster_id": 36, "source_db": "/tmp/x.db"}
        with open(os.path.join(work_dir, "cluster-meta.json"), "w") as f:
            json.dump(meta, f)

        result = _read_cluster_meta(work_dir)
        assert result["cluster_id"] == 36

    def test_returns_none_when_missing(self, work_dir):
        from reasonsforge.forge.code.cluster_commands import _read_cluster_meta

        assert _read_cluster_meta(work_dir) is None


class TestUpdateClustersJson:
    def test_adds_new_ids(self, work_dir, clusters_file):
        from reasonsforge.forge.code.cluster_commands import (
            _update_clusters_json,
            _write_cluster_meta,
        )

        _write_cluster_meta(
            work_dir,
            36,
            "/tmp/source.db",
            clusters_file,
            ["b1", "b2", "b3"],
            ["mcp"],
        )

        network_path = os.path.join(work_dir, "network.json")
        with open(network_path, "w") as f:
            json.dump({"nodes": {"b1": {}, "b2": {}, "b3": {}, "b4": {}, "b5": {}}}, f)

        added = _update_clusters_json(work_dir, network_path)
        assert added == 2

        with open(clusters_file) as f:
            data = json.load(f)
        c36 = next(c for c in data["clusters"] if c["id"] == 36)
        assert "b4" in c36["belief_ids"]
        assert "b5" in c36["belief_ids"]
        assert c36["size"] == 5

    def test_no_new_ids_no_write(self, work_dir, clusters_file):
        from reasonsforge.forge.code.cluster_commands import (
            _update_clusters_json,
            _write_cluster_meta,
        )

        _write_cluster_meta(
            work_dir,
            36,
            "/tmp/source.db",
            clusters_file,
            ["b1", "b2", "b3"],
            ["mcp"],
        )

        network_path = os.path.join(work_dir, "network.json")
        with open(network_path, "w") as f:
            json.dump({"nodes": {"b1": {}, "b2": {}, "b3": {}}}, f)

        mtime_before = os.path.getmtime(clusters_file)
        added = _update_clusters_json(work_dir, network_path)
        assert added == 0
        assert os.path.getmtime(clusters_file) == mtime_before

    def test_skips_already_present_ids(self, work_dir, clusters_file):
        from reasonsforge.forge.code.cluster_commands import (
            _update_clusters_json,
            _write_cluster_meta,
        )

        # original_belief_ids is a subset of what's in clusters.json
        _write_cluster_meta(
            work_dir,
            36,
            "/tmp/source.db",
            clusters_file,
            ["b1", "b2"],
            ["mcp"],
        )

        # network has b3 which is "new" vs original but already in clusters.json
        network_path = os.path.join(work_dir, "network.json")
        with open(network_path, "w") as f:
            json.dump({"nodes": {"b1": {}, "b2": {}, "b3": {}}}, f)

        added = _update_clusters_json(work_dir, network_path)
        assert added == 0

    def test_no_meta_returns_zero(self, work_dir):
        from reasonsforge.forge.code.cluster_commands import _update_clusters_json

        network_path = os.path.join(work_dir, "network.json")
        with open(network_path, "w") as f:
            json.dump({"nodes": {}}, f)

        assert _update_clusters_json(work_dir, network_path) == 0

    def test_missing_clusters_file_returns_zero(self, work_dir):
        from reasonsforge.forge.code.cluster_commands import (
            _update_clusters_json,
            _write_cluster_meta,
        )

        _write_cluster_meta(
            work_dir,
            36,
            "/tmp/source.db",
            "/nonexistent/clusters.json",
            ["b1"],
            ["mcp"],
        )

        network_path = os.path.join(work_dir, "network.json")
        with open(network_path, "w") as f:
            json.dump({"nodes": {"b1": {}, "b2": {}}}, f)

        assert _update_clusters_json(work_dir, network_path) == 0

    def test_cluster_not_found_returns_zero(self, work_dir, clusters_file):
        from reasonsforge.forge.code.cluster_commands import (
            _update_clusters_json,
            _write_cluster_meta,
        )

        _write_cluster_meta(
            work_dir,
            999,
            "/tmp/source.db",
            clusters_file,
            ["b1"],
            ["mcp"],
        )

        network_path = os.path.join(work_dir, "network.json")
        with open(network_path, "w") as f:
            json.dump({"nodes": {"b1": {}, "b2": {}}}, f)

        assert _update_clusters_json(work_dir, network_path) == 0

    def test_does_not_modify_other_clusters(self, work_dir, clusters_file):
        from reasonsforge.forge.code.cluster_commands import (
            _update_clusters_json,
            _write_cluster_meta,
        )

        _write_cluster_meta(
            work_dir,
            36,
            "/tmp/source.db",
            clusters_file,
            ["b1", "b2", "b3"],
            ["mcp"],
        )

        network_path = os.path.join(work_dir, "network.json")
        with open(network_path, "w") as f:
            json.dump({"nodes": {"b1": {}, "b2": {}, "b3": {}, "b4": {}}}, f)

        _update_clusters_json(work_dir, network_path)

        with open(clusters_file) as f:
            data = json.load(f)
        c42 = next(c for c in data["clusters"] if c["id"] == 42)
        assert c42["belief_ids"] == ["b10", "b11"]
        assert c42["size"] == 2
