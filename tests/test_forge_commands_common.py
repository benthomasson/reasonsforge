"""Tests for the shared forge command helpers (reasonsforge.forge.commands_common).

The per-domain ``commands.py`` modules used to carry forked copies of these
helpers; they now bind the single shared implementations to their own
directory constant.  These tests pin that behavior.
"""

import inspect
import json
import os
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from reasonsforge.forge import commands_common as cc
from reasonsforge.forge.code import commands as code_commands
from reasonsforge.forge.code import topics as code_topics
from reasonsforge.forge.diary import commands as diary_commands
from reasonsforge.forge.meta import commands as meta_commands
from reasonsforge.forge.product import commands as product_commands
from reasonsforge.forge.project import commands as project_commands
from reasonsforge.forge.project.sources.models import Issue


DOMAIN_MODULES = {
    "code": (code_commands, ".forge/code"),
    "meta": (meta_commands, ".forge/meta"),
    "product": (product_commands, ".forge/product"),
    "project": (project_commands, ".forge/project"),
    "diary": (diary_commands, ".forge/diary"),
}

# Modules that expose each shared helper as a domain binding.
CONFIG_MODULES = ["code", "meta", "product", "project"]
DB_PATH_MODULES = ["code", "product", "project", "diary"]


def _args(**overrides):
    return SimpleNamespace(**overrides)


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("domain", CONFIG_MODULES)
def test_load_config_missing_returns_none(tmp_path, monkeypatch, domain):
    module, _ = DOMAIN_MODULES[domain]
    monkeypatch.chdir(tmp_path)
    assert module._load_config() is None


@pytest.mark.parametrize("domain", CONFIG_MODULES)
def test_save_and_load_config_roundtrip(tmp_path, monkeypatch, domain):
    module, dir_const = DOMAIN_MODULES[domain]
    monkeypatch.chdir(tmp_path)

    config = {"domain": domain, "created": "2026-01-01"}
    module._save_config(config)

    config_path = tmp_path / dir_const / "config.json"
    assert config_path.is_file()
    assert module._load_config() == config
    assert json.loads(config_path.read_text())["domain"] == domain


def test_load_config_direct(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".forge" / "custom").mkdir(parents=True)
    (tmp_path / ".forge" / "custom" / "config.json").write_text('{"a": 1}')
    assert cc.load_config(".forge/custom") == {"a": 1}
    assert cc.load_config(".forge/missing") is None


# ---------------------------------------------------------------------------
# DB path helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("domain", DB_PATH_MODULES)
def test_get_db_path_precedence(domain):
    module, _ = DOMAIN_MODULES[domain]

    # --db wins over --output
    assert module._get_db_path(_args(db="custom.db", output="out.db")) == "custom.db"
    # --output wins over the default
    assert module._get_db_path(_args(output="out.db")) == "out.db"
    # default is reasons.db when neither attribute is present
    assert module._get_db_path(SimpleNamespace()) == cc.REASONS_DB == "reasons.db"


@pytest.mark.parametrize("domain", DB_PATH_MODULES)
def test_get_domain_dir_beside_db(tmp_path, monkeypatch, domain):
    module, dir_const = DOMAIN_MODULES[domain]
    monkeypatch.chdir(tmp_path)

    args = _args(output=str(tmp_path / "nested" / "reasons.db"))
    expected = os.path.join(str(tmp_path / "nested"), dir_const)
    if hasattr(module, "_get_project_dir"):
        assert module._get_project_dir(args) == expected
    if hasattr(module, "_get_product_dir"):
        assert module._get_product_dir(args) == expected

    # shared helper resolves the same way
    assert cc.get_domain_dir(args, dir_const) == expected


def test_get_meta_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert meta_commands._get_meta_dir() == str(tmp_path / ".forge" / "meta")


def test_get_domain_dir_cwd_fallback(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cc.get_domain_dir(None, ".forge/product") == str(
        tmp_path / ".forge" / "product"
    )
    # product/project bindings fall back to the cwd too
    assert product_commands._get_product_dir() == str(tmp_path / ".forge" / "product")
    assert project_commands._get_project_dir() == str(tmp_path / ".forge" / "project")


def test_get_db_dir_code_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    args = _args(output=str(tmp_path / "nested" / "reasons.db"))
    assert code_commands._get_db_dir(args) == str(tmp_path / "nested")


# ---------------------------------------------------------------------------
# Entry (summary) helpers
# ---------------------------------------------------------------------------


def _today_parts():
    today = date.today()
    return str(today.year), f"{today.month:02d}", f"{today.day:02d}"


def test_create_entry_timestamped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    year, month, day = _today_parts()

    path = cc.create_entry("topic", "Title", "Body", model="claude")

    assert path is not None
    # entries are written under a date-partitioned summaries/ directory
    assert path.parent == Path("summaries") / year / month / day
    assert (tmp_path / path).is_file()
    # timestamped entries carry a -HHMM suffix
    suffix = path.stem[len("topic-") :]
    assert len(suffix) == 4 and suffix.isdigit()
    text = path.read_text()
    assert 'model: "claude"' in text
    assert "# Title" in text
    assert "Body" in text


def test_create_entry_without_timestamp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    path = cc.create_entry("topic", "Title", "Body", timestamped=False)

    assert path is not None
    assert path.name == "topic.md"


def test_create_entry_collision_gets_suffix(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    first = cc.create_entry("topic", "T", "B", timestamped=False)
    second = cc.create_entry("topic", "T", "B", timestamped=False)

    assert first.name == "topic.md"
    assert second.name == "topic-2.md"


def test_code_create_entry_has_no_timestamp(tmp_path, monkeypatch):
    """The code forge historically wrote entries without a -HHMM suffix."""
    monkeypatch.chdir(tmp_path)

    path = code_commands._create_entry("scan-repo", "Scan: repo", "result")

    assert path.name == "scan-repo.md"


@pytest.mark.parametrize(
    "module_name", ["meta", "product", "project"]
)
def test_timestamped_domains_create_entries_with_suffix(tmp_path, monkeypatch, module_name):
    module, _ = DOMAIN_MODULES[module_name]
    monkeypatch.chdir(tmp_path)

    path = module._create_entry(f"scan-{module_name}", "Scan: x", "result")

    stem = path.stem
    assert stem.startswith(f"scan-{module_name}-"), path
    suffix = stem[len(f"scan-{module_name}-") :]
    assert len(suffix) == 4 and suffix.isdigit(), path


# ---------------------------------------------------------------------------
# Topic queue helpers
# ---------------------------------------------------------------------------


RESPONSE_WITH_TOPICS = """## Analysis

Some text.

## Topics to Explore

- [file] `src/foo.py` — Understand foo
- [general] `topic-x` — Explore X
"""

RESPONSE_WITH_BELIEFS = """## Beliefs

- `b-one` — First belief
- `b-two`: Second belief

## Other
"""


def test_enqueue_topics_queues_parsed_topics(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    domain_dir = str(tmp_path / ".forge" / "code")

    cc.enqueue_topics(RESPONSE_WITH_TOPICS, "scan:repo", domain_dir, code_topics)

    queue = code_topics.load_queue(domain_dir)
    assert len(queue) == 2
    assert queue[0].kind == "file"
    assert queue[0].target == "src/foo.py"
    assert queue[0].source == "scan:repo"
    assert queue[1].kind == "general"


def test_enqueue_topics_dedupes_by_target(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    domain_dir = str(tmp_path / ".forge" / "code")

    cc.enqueue_topics(RESPONSE_WITH_TOPICS, "scan:repo", domain_dir, code_topics)
    cc.enqueue_topics(RESPONSE_WITH_TOPICS, "scan:repo", domain_dir, code_topics)

    assert code_topics.pending_count(domain_dir) == 2


def test_enqueue_topics_response_without_section_is_noop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    domain_dir = str(tmp_path / ".forge" / "code")

    cc.enqueue_topics("no topics here", "scan:repo", domain_dir, code_topics)

    assert code_topics.pending_count(domain_dir) == 0


def test_enqueue_topics_without_topics_module_raises():
    with pytest.raises(ValueError):
        cc.enqueue_topics("response", "src", ".forge/code", None)


@pytest.mark.parametrize("domain", ["code", "product", "project"])
def test_domain_enqueue_topics_binding(tmp_path, monkeypatch, domain):
    monkeypatch.chdir(tmp_path)
    module, dir_const = DOMAIN_MODULES[domain]
    topics_module = module.topics_module
    domain_dir = str(tmp_path / dir_const)

    module._enqueue_topics(RESPONSE_WITH_TOPICS, "scan:repo", domain_dir)

    assert topics_module.pending_count(domain_dir) == 2


# ---------------------------------------------------------------------------
# Belief surfacing helpers
# ---------------------------------------------------------------------------


def test_parse_beliefs_from_response():
    beliefs = cc.parse_beliefs_from_response(RESPONSE_WITH_BELIEFS)
    assert [b["id"] for b in beliefs] == ["b-one", "b-two"]
    assert beliefs[0]["text"] == "First belief"
    assert beliefs[1]["text"] == "Second belief"


def test_parse_beliefs_from_response_without_section():
    assert cc.parse_beliefs_from_response("nothing") == []


@pytest.mark.parametrize("domain", ["code", "product", "project"])
def test_report_beliefs_binding(capsys, domain):
    module, _ = DOMAIN_MODULES[domain]
    module._report_beliefs(RESPONSE_WITH_BELIEFS)
    out = capsys.readouterr().err
    assert "Surfaced 2 belief(s):" in out
    assert "b-one" in out


# ---------------------------------------------------------------------------
# Issue-tracker helpers (product/project forges)
# ---------------------------------------------------------------------------


def _issue(issue_id="GH-1"):
    return Issue(
        id=issue_id,
        title="A title",
        url="http://example.com/1",
        platform="github",
        body="Body text",
        state="open",
        labels=["bug"],
        assignees=["alice"],
        milestone="v1",
        priority="high",
        issue_type="bug",
        parent="GH-0",
        children=["GH-2"],
        linked=["GH-3"],
        author="bob",
        created="2026-01-01",
        updated="2026-01-02",
        closed="",
        comment_count=1,
    )


def test_cache_and_load_issues_roundtrip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    domain_dir = str(tmp_path / ".forge" / "project")

    assert cc.load_cached_issues(domain_dir) == {}

    cc.cache_issues([_issue()], domain_dir)

    cached = cc.load_cached_issues(domain_dir)
    assert cached["GH-1"]["title"] == "A title"
    assert cached["GH-1"]["children"] == ["GH-2"]
    assert cached["GH-1"]["platform"] == "github"


@pytest.mark.parametrize("module", [product_commands, project_commands])
def test_domain_issue_cache_bindings(tmp_path, monkeypatch, module):
    monkeypatch.chdir(tmp_path)
    dir_name = "product" if module is product_commands else "project"
    domain_dir = str(tmp_path / ".forge" / dir_name)

    module._cache_issues([_issue("GH-9")], domain_dir)
    assert module._load_cached_issues(domain_dir)["GH-9"]["id"] == "GH-9"


def test_get_source_dispatch():
    from reasonsforge.forge.project.sources import GitHubSource, GitLabSource

    assert isinstance(
        cc.get_source({"platform": "github", "repo": "org/repo"}), GitHubSource
    )
    assert isinstance(
        cc.get_source({"platform": "gitlab", "repo": "org/repo"}), GitLabSource
    )
    with pytest.raises(ValueError):
        cc.get_source({"platform": "unknown"})


def test_get_source_jira_requires_requests():
    pytest.importorskip("requests")
    from reasonsforge.forge.project.sources import JiraSource

    assert isinstance(
        cc.get_source({"platform": "jira", "project": "PROJ"}), JiraSource
    )


@pytest.mark.parametrize("module", [product_commands, project_commands])
def test_domain_get_source_binding(module):
    from reasonsforge.forge.project.sources import GitHubSource

    assert isinstance(
        module._get_source({"platform": "github", "repo": "org/repo"}), GitHubSource
    )


# ---------------------------------------------------------------------------
# Deduplication regression guard
# ---------------------------------------------------------------------------

SHARED_FUNCTION_NAMES = {
    "load_config",
    "save_config",
    "get_db_path",
    "get_domain_dir",
    "create_entry",
    "enqueue_topics",
    "parse_beliefs_from_response",
    "report_beliefs",
    "get_source",
    "cache_issues",
    "load_cached_issues",
}

BINDING_NAMES = [
    "_load_config",
    "_save_config",
    "_get_db_path",
    "_get_project_dir",
    "_get_product_dir",
    "_create_entry",
    "_enqueue_topics",
    "_parse_beliefs_from_response",
    "_report_beliefs",
    "_get_source",
    "_cache_issues",
    "_load_cached_issues",
]


@pytest.mark.parametrize("domain", ["code", "meta", "product", "project", "diary"])
def test_commands_bindings_delegate_to_shared_helpers(domain):
    """The forked helper bodies must stay deduplicated.

    Each domain module may keep thin bindings, but the implementations must
    come from ``reasonsforge.forge.commands_common``.
    """
    module, _ = DOMAIN_MODULES[domain]
    for name in BINDING_NAMES:
        func = getattr(module, name, None)
        if func is None:
            continue
        referenced = set(func.__code__.co_names)
        assert referenced & SHARED_FUNCTION_NAMES, (
            f"{domain}.{name} does not delegate to commands_common "
            f"(references: {referenced})"
        )


@pytest.mark.parametrize("domain", ["code", "meta", "product", "project"])
def test_commands_do_not_redefine_shared_constants(domain):
    """No commands module may redefine REASONS_DB as its own literal."""
    module, _ = DOMAIN_MODULES[domain]
    source = inspect.getsource(module)
    assert not re.search(r"^REASONS_DB\s*=", source, re.MULTILINE), domain
    assert module.REASONS_DB == "reasons.db"
