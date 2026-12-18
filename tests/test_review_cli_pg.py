"""CLI-level checks that review maintenance accepts the PostgreSQL backend."""

import argparse
from unittest.mock import MagicMock, patch

from reasonsforge.cli import _backend_kwargs


class TestReviewCliBackendKwargs:
    def test_backend_kwargs_pg(self):
        args = argparse.Namespace(
            db="reasons.db", pg="postgresql://localhost/test", project_id="abc-123"
        )
        assert _backend_kwargs(args) == {
            "pg_conninfo": "postgresql://localhost/test",
            "project_id": "abc-123",
        }

    def test_backend_kwargs_sqlite(self):
        args = argparse.Namespace(db="reasons.db", pg=None, project_id=None)
        import os

        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("REASONSFORGE_PG_CONNINFO", "REASONSFORGE_PROJECT_ID")
        }
        with patch.dict("os.environ", env, clear=True):
            assert _backend_kwargs(args) == {"db_path": "reasons.db"}

    def test_review_beliefs_cli_passes_backend(self):
        """cmd_review_beliefs forwards backend kwargs to api.review_beliefs."""
        from unittest.mock import patch

        from reasonsforge import cli

        args = argparse.Namespace(
            db="reasons.db",
            pg="postgresql://localhost/test",
            project_id="abc-123",
            ids=[],
            model=None,
            timeout=600,
            min_depth=None,
            depends_on=None,
            namespace=None,
            sample=None,
            visible_to=None,
            dry_run=True,
            on_batch=None,
            include_out=False,
            auto_retract=False,
            auto_defeat=False,
            parallel=0,
            output=None,
            report_dir="reviews",
            no_report=True,
            no_costs=True,
        )

        sentinel = {"results": [], "reviewed": 0, "total_derived": 0}
        with (
            patch("reasonsforge.cli.api.review_beliefs", return_value=sentinel) as mock,
            patch("reasonsforge.llm.reset_cost_tracker"),
            patch("reasonsforge.llm.get_cost_summary", return_value={"calls": 0}),
        ):
            cli.cmd_review_beliefs(args)

        kwargs = mock.call_args.kwargs
        assert kwargs["pg_conninfo"] == "postgresql://localhost/test"
        assert kwargs["project_id"] == "abc-123"
        assert "db_path" not in kwargs
