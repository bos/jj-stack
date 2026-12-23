from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from jj_stack.errors import EXIT_AMBIGUOUS, EXIT_FAILURE, EXIT_INCOMPLETE, EXIT_NO_STACK
from jj_stack.github.client import GithubClient, GithubClientError
from jj_stack.identifiers import short_change_id
from jj_stack.jj.client import JjClient
from jj_stack.models.github_details import GithubCheck, GithubPRMergeDetails, GithubReviewThread
from jj_stack.state.store import TrackingStore, resolve_state_path

from ..support.fake_github import FakeMergeRequirements, create_app
from ..support.integration_helpers import (
    OfflineGithubClient,
    commit_file,
    expose_pr_branch_namespace,
    init_fake_github_repo,
    init_fake_github_repo_with_submitted_feature,
    init_fake_github_repo_with_submitted_stack,
    patch_github_client_builders,
    run_command,
    selected_stack,
    write_file,
)
from ..support.json_schema import assert_json_output_matches_schema
from ..support.output_assertions import assert_output_contains
from .submit_command_helpers import (
    configure_submit_environment,
    run_main,
)


def test_verbose_view_omits_details_on_lookup_failure_and_shows_evidence_on_retry(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    fake_repo.prs[1].merge_state_status = "BLOCKED"
    fake_repo.prs[1].checks["build"] = "PENDING"
    fake_repo.branch_protection["main"] = FakeMergeRequirements(reviews=1)
    fake_repo.create_pr_review(pr_number=1, reviewer_login="alice", state="APPROVED")
    thread_url = "https://github.test/octo-org/stacked-prs/pull/1#discussion_r4010947684"
    evidence = GithubPRMergeDetails(
        unresolved_threads=(
            GithubReviewThread.model_validate(
                {
                    "isResolved": False,
                    "isOutdated": True,
                    "path": "workflow.yml",
                    "line": 7,
                    "comments": {
                        "nodes": [{"bodyText": "Use Buildkite instead", "url": thread_url}]
                    },
                }
            ),
        ),
        checks=(
            GithubCheck(name="build", state="FAILURE", url="https://check.test/build"),
            GithubCheck(name="deploy", state="PENDING"),
        ),
    )
    details_unavailable = True

    async def get_details(self, *, prs):
        if details_unavailable:
            raise GithubClientError("GitHub request failed: 403", status_code=403)
        return {pr.number: evidence for pr in prs}

    monkeypatch.setattr(GithubClient, "get_pr_merge_details", get_details)

    # A failed follow-up only leaves out the explanation; the summary is still complete.
    assert run_main(repo, config_path, "view") == 0
    captured = capsys.readouterr()
    assert "approved, checks pending" in captured.out
    assert "merge details" not in captured.out + captured.err

    assert run_main(repo, config_path, "view", "--verbose", "--json") == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert_json_output_matches_schema(payload, "view")
    change = payload["stacks"][0]["changes"][0]
    assert change["status"] == "approved"
    assert "merge_details" not in change["pr"]
    assert "merge details" not in captured.err

    details_unavailable = False
    assert run_main(repo, config_path, "view", "--verbose") == 0
    captured = capsys.readouterr()
    assert_output_contains(
        captured.out,
        "workflow.yml:7 (outdated)",
        "Use Buildkite instead",
        thread_url,
        "build: failure",
        "https://check.test/build",
        "deploy: pending",
        "/pull/1/checks",
    )
    assert run_main(repo, config_path, "view", "--verbose", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert_json_output_matches_schema(payload, "view")
    pr = payload["stacks"][0]["changes"][0]["pr"]
    assert pr["merge_details"] == evidence.model_dump(mode="json")

    # Resolving threads and completing checks may leave an unrelated GitHub rule unmet.
    evidence = GithubPRMergeDetails(checks=(GithubCheck(name="build", state="SUCCESS"),))
    assert run_main(repo, config_path, "view", "--verbose") == 0
    assert "merge blocked" not in capsys.readouterr().out


def test_view_json_reports_public_stack_status(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    local_stack = selected_stack(repo)
    change_id = local_stack.head.change_id
    fake_repo.prs[1].checks["build"] = "SUCCESS"
    fake_repo.prs[1].state = "closed"
    fake_repo.prs[1].merged_at = "2026-03-16T12:00:00Z"

    assert run_main(repo, config_path, "view") == 0
    assert "PR #1 merged, sync needed" in capsys.readouterr().out

    exit_code = run_main(repo, config_path, "view", "--json")
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(captured.out)
    assert_json_output_matches_schema(payload, "view")
    stack = payload["stacks"][0]
    assert stack["head_change_id"] == change_id
    change = stack["changes"][0]
    assert change["change_id"] == change_id
    assert change["branch"].startswith("jj-stack/feature-1-")
    assert change["status"] == "merged"
    assert change["needs_sync"] is True
    assert change["needs_submit"] is False
    assert change["subject"] == "feature 1"
    assert change["pr"]["number"] == 1
    assert change["pr"]["checks"] == "passed"

    assert run_main(repo, config_path, "view", "trunk()", "--json") == 0
    empty = json.loads(capsys.readouterr().out)
    assert_json_output_matches_schema(empty, "view")
    assert empty["stacks"][0]["changes"] == []
    assert empty["stacks"][0]["head_change_id"] == local_stack.trunk.change_id


def test_view_and_list_show_queued_prs(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    fake_repo.enqueue((1,))

    assert run_main(repo, config_path, "view") == 0
    viewed = capsys.readouterr()
    assert "PR #1 queued" in viewed.out

    assert run_main(repo, config_path, "list") == 0
    listed = capsys.readouterr()
    assert "queued" in listed.out


def test_view_warns_and_reports_empty_working_copy_from_another_workspace(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    feature_change_id = selected_stack(repo).head.change_id
    other_workspace = tmp_path / "other-workspace"
    run_command(
        [
            "jj",
            "workspace",
            "add",
            "--name",
            "other",
            "--revision",
            feature_change_id,
            str(other_workspace),
        ],
        repo,
    )
    other_working_copy = JjClient(other_workspace).resolve_commit("@")

    exit_code = run_main(repo, config_path, "view", other_working_copy.change_id)
    captured = capsys.readouterr()

    assert exit_code == 0, captured.err
    assert other_working_copy.change_id[:8] in captured.out
    assert other_working_copy.change_id[:8] in captured.err
    assert "is empty" in captured.err


def test_view_warns_that_fetched_pr_branches_need_doctor_fix(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_stack(tmp_path, size=2)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    expose_pr_branch_namespace(repo)
    run_command(["jj", "git", "fetch", "--remote", "origin"], repo)
    capsys.readouterr()

    exit_code = run_main(repo, config_path, "view")
    captured = capsys.readouterr()

    assert exit_code == 0, captured.err
    unwrapped = " ".join(captured.err.split())
    assert "PR branches were fetched as untracked remote bookmarks" in unwrapped
    assert "jj-stack doctor --fix" in unwrapped


def test_view_warns_and_reports_merge_commit_first_parent_path(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    commit_file(repo, "feature left", "left.txt")
    left = selected_stack(repo).head
    run_command(["jj", "new", "main"], repo)
    commit_file(repo, "feature right", "right.txt")
    right = selected_stack(repo).head
    run_command(["jj", "new", "-m", "merge head", left.commit_id, right.commit_id], repo)
    merge = JjClient(repo).resolve_commit("@")

    exit_code = run_main(repo, config_path, "view", "@")
    captured = capsys.readouterr()

    assert exit_code == 0, captured.err
    assert "merge head" in captured.out
    assert "feature left" in captured.out
    assert merge.change_id[:8] in captured.err
    assert "first-parent" in captured.err


def test_view_warns_about_every_undescribed_change_in_the_stack(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    commit_file(repo, "feature 1", "feature-1.txt")
    write_file(repo / "undescribed.txt", "undescribed\n")
    run_command(["jj", "status"], repo)
    undescribed = JjClient(repo).resolve_commit("@")
    run_command(["jj", "new", "-m", "feature 2"], repo)
    write_file(repo / "feature-2.txt", "feature 2\n")
    run_command(["jj", "status"], repo)
    child = JjClient(repo).resolve_commit("@")

    exit_code = run_main(repo, config_path, "view", child.change_id)
    captured = capsys.readouterr()
    warning = " ".join(captured.err.split())

    assert exit_code == 0, captured.err
    assert "feature 2" in captured.out
    assert undescribed.change_id[:8] in captured.out
    assert undescribed.change_id[:8] in warning
    assert "no description" in warning
    assert f"jj describe {undescribed.change_id[:8]}" in warning


def test_view_warns_and_reports_conflicted_rebase(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    commit_file(repo, "feature conflict", "shared.txt")
    change_id = selected_stack(repo).head.change_id
    run_command(["jj", "new", "main"], repo)
    write_file(repo / "shared.txt", "trunk conflict\n")
    run_command(["jj", "commit", "-m", "trunk conflict"], repo)
    run_command(["jj", "bookmark", "move", "main", "--to", "@-"], repo)
    run_command(["jj", "rebase", "-s", change_id, "-d", "main"], repo)
    conflicted = JjClient(repo).resolve_commit(change_id)
    assert conflicted.conflict

    exit_code = run_main(repo, config_path, "view", change_id)
    captured = capsys.readouterr()

    assert exit_code == 0, captured.err
    assert "feature conflict" in captured.out
    assert conflicted.change_id[:8] in captured.err
    assert "conflict" in captured.err


def test_view_pr_selector_shows_the_complete_containing_stack(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_stack(tmp_path, size=2)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    stack = selected_stack(repo)
    first_change_id = stack.changes[0].change_id
    second_change_id = stack.changes[1].change_id
    state = TrackingStore.for_repo(repo).load()
    first_pr_number = state.prs[first_change_id].pr_identity.pr_number
    second_pr_number = state.prs[second_change_id].pr_identity.pr_number
    exit_code = run_main(
        repo,
        config_path,
        "view",
        "--pull-request",
        str(first_pr_number),
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert f"Using PR #{first_pr_number} for change {first_change_id[:8]}" in captured.out
    assert "feature 1" in captured.out
    assert "PR #1" in captured.out
    assert "feature 2" in captured.out
    assert f"PR #{second_pr_number}" in captured.out


def test_view_change_id_rejects_multiple_containing_paths(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    commit_file(repo, "feature A", "feature-a.txt")
    commit_file(repo, "feature B", "feature-b.txt")
    commit_file(repo, "feature C", "feature-c.txt")
    assert run_main(repo, config_path, "submit") == 0
    capsys.readouterr()

    stack = selected_stack(repo)
    change_a = stack.changes[0].change_id
    change_b = stack.changes[1].change_id
    change_c = stack.changes[2].change_id

    run_command(["jj", "rebase", "-s", change_c, "-d", change_a], repo)
    run_command(["jj", "edit", change_b], repo)

    exit_code = run_main(repo, config_path, "view", change_a[:8])
    captured = capsys.readouterr()

    assert exit_code == EXIT_AMBIGUOUS
    assert "resolved to more than one commit" in captured.err


def test_view_pr_selector_requires_a_linked_local_change(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    resolve_state_path(repo).unlink()

    exit_code = run_main(repo, config_path, "view", "--pull-request", "1")
    captured = capsys.readouterr()
    combined_output = " ".join((captured.out + " " + captured.err).split())

    # A single selector that yields no report fails with the error's category
    # code instead of claiming an incomplete report.
    assert exit_code == EXIT_FAILURE
    assert "PR #1 is not linked to any local change." in combined_output


def test_view_refuses_an_abandoned_change_by_either_selector_form(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    """Only visible changes are stack members, whichever selector form names them."""

    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    commit_file(repo, "feature 1", "feature-1.txt")
    change = selected_stack(repo).head
    run_command(["jj", "abandon", "-r", change.change_id], repo)

    exit_code = run_main(repo, config_path, "view", change.commit_id)
    captured = capsys.readouterr()

    # The same category, and so the same exit code, as the publish gate's refusal.
    assert exit_code == EXIT_NO_STACK
    assert "did not resolve to a visible commit" in captured.err
    assert f"jj new {change.commit_id}" in " ".join(captured.err.split())

    change_id_exit = run_main(repo, config_path, "view", change.change_id)
    change_id_captured = capsys.readouterr()

    # The change-ID form stops earlier, in selector resolution, but reports the same
    # category and the same sentence.
    assert change_id_exit == EXIT_NO_STACK
    rendered = " ".join(change_id_captured.err.split())
    assert f"Revset {short_change_id(change.change_id)} did not resolve" in rendered
    assert change.change_id not in rendered


def test_view_reports_unresolvable_trunk_in_empty_repo(
    tmp_path: Path,
    capsys,
) -> None:
    repo = tmp_path / "repo"
    run_command(["jj", "git", "init", str(repo)], tmp_path)
    run_command(["jj", "config", "set", "--repo", "user.name", "Test User"], repo)
    run_command(["jj", "config", "set", "--repo", "user.email", "test@example.com"], repo)
    config_path = tmp_path / "jj-stack-config.toml"
    config_path.write_text("[jj-stack]\n", encoding="utf-8")

    exit_code = run_main(repo, config_path, "view")
    captured = capsys.readouterr()
    combined = " ".join((captured.out + captured.err).split())

    assert exit_code == EXIT_NO_STACK
    assert "jj-stack doctor" in combined


def test_view_reports_missing_git_remote_for_local_only_repo(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path, with_remote=False)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    run_command(["jj", "config", "set", "--repo", 'revset-aliases."trunk()"', "main"], repo)
    commit_file(repo, "feature 1", "feature-1.txt")

    exit_code = run_main(repo, config_path, "view")
    captured = capsys.readouterr()
    combined_err = " ".join(captured.err.split())

    # A never-submitted change has nothing on GitHub to be unknown about, so the report is
    # complete and `list` agrees; the missing remote is still explained on stderr.
    assert exit_code == 0
    assert "no git remote" in combined_err.lower()
    assert "Unsubmitted stack:" in captured.out


def test_view_caps_long_sections_but_verbose_shows_every_change(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    for index in range(8):
        commit_file(repo, f"local {index}", f"local-{index}.txt")

    # Each rendered block costs a jj log subprocess, including the base commit.
    rendered = []
    render = JjClient.render_commit_log_lines

    def record_render(self, change, *, color_when):
        rendered.append(change.commit_id)
        return render(self, change, color_when=color_when)

    monkeypatch.setattr(JjClient, "render_commit_log_lines", record_render)

    assert run_main(repo, config_path, "view") == 0
    summary = capsys.readouterr().out
    assert len(rendered) == 8  # Six local changes, the submitted change and the base.
    assert "2 changes omitted" in summary
    assert "local 4" not in summary and "local 3" not in summary
    assert summary.index("local 5") < summary.index("local 2") < summary.index("feature 1")

    assert run_main(repo, config_path, "view", "--verbose") == 0
    verbose = capsys.readouterr().out
    assert all(f"local {index}" in verbose for index in range(8))


def test_view_renders_base_parent_for_stack_forked_from_trunk_ancestor(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    base_commit_id = JjClient(repo).resolve_commit("@-").commit_id

    commit_file(repo, "trunk 1", "trunk-1.txt")
    run_command(["jj", "bookmark", "move", "main", "--to", "@-"], repo)
    run_command(["jj", "git", "push", "--remote", "origin", "--bookmark", "main"], repo)

    run_command(["jj", "new", base_commit_id], repo)
    commit_file(repo, "feature 1", "feature-1.txt")
    stack = selected_stack(repo)

    exit_code = run_main(repo, config_path, "view")
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Unsubmitted stack:" in captured.out
    assert stack.changes[-1].subject in captured.out
    assert stack.base_parent.subject in captured.out
    assert captured.out.index(stack.changes[-1].subject) < captured.out.index(
        stack.base_parent.subject
    )
    assert stack.trunk.subject not in captured.out


def test_view_preserves_saved_identity_when_github_lookup_fails(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    app = create_app(fake_repo)

    class FailingPRLookupClient(GithubClient):
        async def get_open_prs_by_head_refs(self, *, head_refs):
            raise GithubClientError(
                "GitHub request failed: 403",
                body='{"message":"Forbidden"}',
                rate_limit="primary",
                rate_limit_reset_seconds=3600,
                status_code=403,
            )

    patch_github_client_builders(
        monkeypatch,
        app=app,
        fake_repo=fake_repo,
        client_type=FailingPRLookupClient,
    )

    exit_code = run_main(repo, config_path, "view")
    captured = capsys.readouterr()
    normalized_err = " ".join(captured.err.split())

    assert exit_code == EXIT_INCOMPLETE
    assert (
        "GitHub unavailable for octo-org/stacked-prs: GitHub primary rate limit reached, "
        "resets in about 60 min - rerun later" in normalized_err
    )
    assert "access was denied" not in normalized_err
    assert "saved PR #1" in captured.out

    exit_code = run_main(repo, config_path, "view", "--json")
    captured = capsys.readouterr()

    # `--json` keeps stdout parseable, so stderr is the only place the reason for the
    # incomplete exit code can go.
    assert exit_code == EXIT_INCOMPLETE
    assert_json_output_matches_schema(json.loads(captured.out), "view")
    assert "GitHub unavailable for octo-org/stacked-prs:" in " ".join(captured.err.split())


def test_view_stays_local_when_github_is_unavailable_and_no_cache_exists(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    commit_file(repo, "feature 1", "feature-1.txt")

    app = create_app(fake_repo)

    patch_github_client_builders(
        monkeypatch,
        app=app,
        fake_repo=fake_repo,
        client_type=OfflineGithubClient,
    )

    exit_code = run_main(repo, config_path, "view")
    captured = capsys.readouterr()
    normalized_err = " ".join(captured.err.split())

    assert exit_code == 0
    assert normalized_err == ""
    assert "Unsubmitted stack:" in captured.out
    assert "GitHub status unknown" not in captured.out


def test_view_exits_nonzero_when_github_reports_multiple_prs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    stack = selected_stack(repo)
    change_id = stack.changes[-1].change_id
    state_store = TrackingStore.for_repo(repo)
    state_before = state_store.load()
    bookmark = state_before.prs[change_id].pr_identity.head_ref
    fake_repo.create_pr(
        base_ref="main",
        body="duplicate",
        head_ref=bookmark,
        title="feature 1 duplicate",
    )

    exit_code = run_main(repo, config_path, "view", change_id)

    assert exit_code == EXIT_INCOMPLETE
    assert state_store.load() == state_before


def test_view_reports_unsubmitted_after_state_loss(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    stack = selected_stack(repo)
    change_id = stack.changes[-1].change_id
    resolve_state_path(repo).unlink()

    exit_code = run_main(repo, config_path, "view", change_id)
    captured = capsys.readouterr()
    refreshed_state = TrackingStore.for_repo(repo).load()

    assert exit_code == 0
    assert "Unsubmitted stack:" in captured.out
    assert "PR #1" not in captured.out
    assert refreshed_state.prs == {}

    exit_code = run_main(repo, config_path, "view", "--json", change_id)
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(captured.out)
    assert_json_output_matches_schema(payload, "view")
    change = payload["stacks"][0]["changes"][0]
    assert change["change_id"] == change_id
    assert change["status"] == "unsubmitted"
    assert "branch" not in change


def test_list_and_view_report_a_missing_pr_without_forgetting_its_link(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    stack = selected_stack(repo)
    change_id = stack.changes[-1].change_id
    state_store = TrackingStore.for_repo(repo)
    initial_state = state_store.load()
    assert initial_state.prs[change_id].pr_identity.pr_number == 1

    del fake_repo.prs[1]

    exit_code = run_main(repo, config_path, "view", change_id)
    captured = capsys.readouterr()
    refreshed_state = state_store.load()

    assert exit_code == EXIT_INCOMPLETE
    assert "missing PR" in captured.out
    assert "saved PR #1" in captured.out
    assert_output_contains(captured.out, "jj-stack relink")
    assert change_id[:8] in captured.out
    assert refreshed_state.prs[change_id].pr_identity.pr_number == 1

    assert run_main(repo, config_path, "list", "--json") == EXIT_INCOMPLETE
    payload = json.loads(capsys.readouterr().out)
    assert_json_output_matches_schema(payload, "list")
    change = payload["rows"][0]["changes"][0]
    assert change["status"] == "missing"
    assert "PR #1" in change["reason"]
    assert "jj-stack relink" in change["repair"]


def test_reads_that_ignore_the_working_copy_leave_jj_state_untouched(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    """A GUI that snapshots on its own can read a stale workspace with pending edits."""

    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    other = tmp_path / "other-workspace"
    run_command(["jj", "workspace", "add", "-r", "@-", str(other)], repo)
    write_file(repo / "moved.txt", "moved\n")
    run_command(["jj", "squash", "--into", "other-workspace@", "moved.txt"], repo)
    write_file(other / "pending.txt", "pending\n")

    def operation_heads() -> str:
        return run_command(
            ["jj", "--ignore-working-copy", "op", "log", "-n1", "--no-graph", "-T", "id"], repo
        ).stdout

    heads_before = operation_heads()
    files_before = sorted(path.name for path in other.iterdir())

    assert run_main(other, config_path, "view", "--ignore-working-copy") == 0
    assert run_main(other, config_path, "list", "--ignore-working-copy") == 0
    assert operation_heads() == heads_before
    assert sorted(path.name for path in other.iterdir()) == files_before

    capsys.readouterr()
    (change_id,) = TrackingStore.for_repo(repo).load().prs
    assert run_main(other, config_path, "view", change_id) == EXIT_FAILURE
    assert "jj workspace update-stale" in capsys.readouterr().err


def test_view_and_list_name_sync_for_a_moved_pr_head_without_fetching_it(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    """Inspection never fetches, so it cannot judge GitHub's rewrite and names sync, which can."""

    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    change_id = selected_stack(repo).head.change_id
    fake_repo.advance_branch("main", path="trunk.txt", contents="trunk\n")
    github_head = fake_repo.rewrite_pr_onto_base(fake_repo.prs[1], base_ref="main")
    git_dir = run_command(["jj", "git", "root"], repo).stdout.strip()

    def operation_head() -> str:
        return run_command(
            ["jj", "--ignore-working-copy", "op", "log", "-n1", "--no-graph", "-T", "id"], repo
        ).stdout

    operation_before = operation_head()
    run_main(repo, config_path, "view", change_id)
    view = " ".join(capsys.readouterr().out.split())
    run_main(repo, config_path, "list", "--json")
    (listed,) = json.loads(capsys.readouterr().out)["rows"][0]["changes"]

    assert "PR branch moved" in view
    assert f"jj-stack sync {change_id[:8]}" in view
    assert "jj-stack checkout" not in view
    assert "jj-stack relink" not in view
    assert f"jj-stack sync {change_id[:8]}" in listed["repair"]
    assert operation_head() == operation_before
    missing = subprocess.run(
        ["git", "--git-dir", git_dir, "cat-file", "-e", github_head], check=False
    )
    assert missing.returncode != 0


def test_view_and_list_report_readiness_approvals_and_lag_behind_trunk(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    """Each PR shows whether GitHub would merge it now; the stack shows how far trunk moved."""

    repo, fake_repo = init_fake_github_repo_with_submitted_stack(tmp_path, size=2)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    fake_repo.branch_rules["main"] = FakeMergeRequirements(resolve_threads=True)
    fake_repo.create_pr_review(pr_number=2, reviewer_login="alice", state="APPROVED")
    fake_repo.prs[1].review_threads.append(
        GithubReviewThread.model_validate(
            {"isResolved": False, "isOutdated": False, "path": "feature-1.txt", "line": 1}
        )
    )
    fake_repo.advance_branch("main", path="trunk.txt", contents="trunk\n")

    assert run_main(repo, config_path, "view") == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "✓ PR #2: 1 approval" in out
    assert "✗ PR #1: unresolved review threads" in out
    assert "The stack is 1 commit behind main." in out

    assert run_main(repo, config_path, "list", "--color=always") == 0
    out = capsys.readouterr().out
    plain = " ".join(re.sub(r"\x1b(\][^\x1b]*\x1b\\|\[[\d;]*m)", "", out).split())
    assert "1 ready, 1 behind main, unresolved review" in plain
    # The warning links to the lowest PR it applies to, not the stack's top PR.
    assert re.search(r"pull/1\x1b\\\x1b\[[\d;]*munresolved review", out)

    # Once the stack is rebased onto trunk locally, the count no longer describes it.
    run_command(["jj", "git", "fetch"], repo)
    run_command(
        ["jj", "rebase", "-s", selected_stack(repo).changes[0].change_id, "-o", "trunk()"], repo
    )
    assert run_main(repo, config_path, "view") == 0
    assert "behind" not in capsys.readouterr().out
    assert run_main(repo, config_path, "list") == 0
    assert "behind" not in capsys.readouterr().out
