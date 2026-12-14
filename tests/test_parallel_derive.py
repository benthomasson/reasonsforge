"""Tests for parallel derive in _stage_derive."""

from argparse import Namespace
from unittest.mock import patch

import pytest

from reasonsforge.derive import build_prompt


class TestParallelPromptSampling:
    """Verify that different seeds produce different belief samples."""

    @pytest.fixture
    def nodes(self):
        return {
            f"belief-{i:03d}": {
                "text": f"Belief number {i}",
                "truth_value": "IN",
                "justifications": [],
            }
            for i in range(100)
        }

    def test_different_seeds_produce_different_prompts(self, nodes):
        p1, _ = build_prompt(nodes, sample=True, seed=1, budget=20)
        p2, _ = build_prompt(nodes, sample=True, seed=2, budget=20)
        assert p1 != p2

    def test_same_seed_produces_same_prompt(self, nodes):
        p1, _ = build_prompt(nodes, sample=True, seed=42, budget=20)
        p2, _ = build_prompt(nodes, sample=True, seed=42, budget=20)
        assert p1 == p2

    def test_parallel_seeds_all_different(self, nodes):
        base_seed = 1000
        prompts = []
        for i in range(4):
            p, _ = build_prompt(nodes, sample=True, seed=base_seed + i, budget=20)
            prompts.append(p)
        # All 4 prompts should be distinct
        assert len(set(prompts)) == 4


class TestProposalDedup:
    """Test the deduplication logic used in parallel derive."""

    def _dedup(self, proposals):
        """Reproduce the dedup logic from _stage_derive."""
        seen = set()
        unique = []
        for p in proposals:
            pid = p.get("id", "")
            if pid and pid not in seen:
                seen.add(pid)
                unique.append(p)
        return unique

    def test_removes_duplicates(self):
        proposals = [
            {"id": "a", "text": "first"},
            {"id": "b", "text": "second"},
            {"id": "a", "text": "duplicate"},
        ]
        result = self._dedup(proposals)
        assert len(result) == 2
        assert result[0]["text"] == "first"
        assert result[1]["text"] == "second"

    def test_first_occurrence_wins(self):
        proposals = [
            {"id": "x", "text": "worker-1-version"},
            {"id": "x", "text": "worker-2-version"},
        ]
        result = self._dedup(proposals)
        assert len(result) == 1
        assert result[0]["text"] == "worker-1-version"

    def test_empty_id_dropped(self):
        proposals = [
            {"id": "", "text": "no id"},
            {"id": "a", "text": "has id"},
        ]
        result = self._dedup(proposals)
        assert len(result) == 1
        assert result[0]["id"] == "a"

    def test_missing_id_dropped(self):
        proposals = [
            {"text": "no id key"},
            {"id": "a", "text": "has id"},
        ]
        result = self._dedup(proposals)
        assert len(result) == 1

    def test_all_unique(self):
        proposals = [{"id": f"p{i}", "text": f"t{i}"} for i in range(5)]
        result = self._dedup(proposals)
        assert len(result) == 5

    def test_empty_list(self):
        assert self._dedup([]) == []


class TestParallelDeriveIntegration:
    """Integration test for _stage_derive with parallel > 1."""

    @pytest.fixture
    def db_path(self, tmp_path):
        from reasonsforge.api import init_db, add_node

        db = str(tmp_path / "reasons.db")
        init_db(db_path=db)
        # Need more beliefs than default budget (300) so sampling produces different prompts
        for i in range(500):
            add_node(
                node_id=f"premise-{i:04d}",
                text=f"Test premise number {i} about topic {i % 50}",
                db_path=db,
            )
        return db

    def test_parallel_derive_builds_different_prompts(self, db_path):
        """Verify parallel=2 builds two prompts with different belief samples."""
        from reasonsforge.forge.pipeline import _stage_derive

        args = Namespace(
            model="claude",
            max_derive_rounds=1,
            timeout=60,
            domain="test",
            namespace=None,
            search_rounds=0,
            parallel=2,
            min_depth=None,
            adversarial_target=None,
        )

        captured_prompts = []

        def mock_concurrent(prompts, **kwargs):
            captured_prompts.extend(prompts)
            return ["No new beliefs." for _ in prompts]

        with patch("reasonsforge.forge.pipeline.REASONS_DB", db_path):
            with patch(
                "reasonsforge.forge.llm.invoke_concurrent_sync",
                side_effect=mock_concurrent,
            ):
                _stage_derive(args)

        assert len(captured_prompts) == 2
        assert captured_prompts[0] != captured_prompts[1]

    def test_parallel_derive_merges_proposals(self, db_path):
        """Verify proposals from multiple workers are merged and deduped."""
        from reasonsforge.forge.pipeline import _stage_derive

        args = Namespace(
            model="claude",
            max_derive_rounds=1,
            timeout=60,
            domain="test",
            namespace=None,
            search_rounds=0,
            parallel=2,
            min_depth=None,
            adversarial_target=None,
        )

        mock_responses = [
            "### DERIVE derived-a\nDerived belief A\n- Antecedents: premise-0001, premise-0002\n- Label: test grouping\n",
            "### DERIVE derived-b\nDerived belief B\n- Antecedents: premise-0003, premise-0004\n- Label: test grouping\n",
        ]

        with patch("reasonsforge.forge.pipeline.REASONS_DB", db_path):
            with patch(
                "reasonsforge.forge.llm.invoke_concurrent_sync",
                return_value=mock_responses,
            ):
                result = _stage_derive(args)

        assert result[0] == 2  # total_added
        assert "derived-a" in result[1]
        assert "derived-b" in result[1]

    def test_parallel_1_uses_single_invoke(self, db_path):
        """Verify parallel=1 (default) uses invoke_sync, not invoke_concurrent_sync."""
        from reasonsforge.forge.pipeline import _stage_derive

        args = Namespace(
            model="claude",
            max_derive_rounds=1,
            timeout=60,
            domain="test",
            namespace=None,
            search_rounds=0,
            parallel=1,
            min_depth=None,
            adversarial_target=None,
        )

        with patch("reasonsforge.forge.pipeline.REASONS_DB", db_path):
            with patch(
                "reasonsforge.forge.pipeline.invoke_sync",
                return_value="No new beliefs to derive.",
            ) as mock_single:
                _stage_derive(args)

        assert mock_single.call_count == 1
