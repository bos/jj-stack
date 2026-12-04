from __future__ import annotations

from pathlib import Path

import pytest

from jj_stack.errors import EXIT_GITHUB
from jj_stack.state.store import TrackingStore

from ..support.integration_helpers import (
    commit_file,
    init_fake_github_repo,
    init_fake_github_repo_with_manual_pr,
    init_fake_github_repo_with_submitted_feature,
    run_command,
    selected_stack,
    update_remote_ref,
)
from .submit_command_helpers import (
    configure_submit_environment,
    read_remote_ref,
    run_main,
)


def test_adopt_preserves_pr_and_branch_through_rewrite_and_submit(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    branch = "legacy/feature"
    update_remote_ref(fake_repo, branch=branch, target="main")
    head = fake_repo.advance_branch(
        branch, path="feature-1.txt", contents="Original edit\n", message="Feature"
    )
    pr = fake_repo.create_pr(
        base_ref="main", body="Existing body", head_ref=branch, title="Feature"
    )
    pr_number = str(pr.number)
    run_command(["jj", "git", "fetch"], repo)
    run_command(["jj", "bookmark", "track", f"{branch}@origin"], repo)
    change = selected_stack(repo, head).head

    assert run_main(repo, config_path, "relink", pr_number, change.change_id) == 1
    assert "not a jj-stack PR branch" in " ".join(capsys.readouterr().err.split())
    run_command(["jj", "describe", "-r", change.change_id, "-m", "Local edit"], repo)
    assert run_main(repo, config_path, "relink", "--adopt", pr_number, change.change_id) == 1
    assert "exact local commit" in " ".join(capsys.readouterr().err.split())
    assert not TrackingStore.for_repo(repo).load().prs

    run_command(["jj", "undo"], repo)
    run_command(["jj", "bookmark", "forget", "--include-remotes", branch], repo)
    run_command(["jj", "git", "fetch"], repo)
    assert run_main(repo, config_path, "relink", "--adopt", pr_number, change.change_id) == 0
    assert read_remote_ref(fake_repo.git_dir, branch) == change.commit_id
    assert run_main(repo, config_path, "checkout", "--pull-request", pr_number) == 0

    run_command(["jj", "bookmark", "track", f"{branch}@origin"], repo)
    run_command(["jj", "describe", "-r", change.change_id, "-m", "Rewritten feature"], repo)
    run_command(["jj", "bookmark", "forget", "--include-remotes", branch], repo)
    run_command(["jj", "git", "fetch"], repo)
    assert run_main(repo, config_path, "submit", change.change_id) == 0
    rewritten = selected_stack(repo, change.change_id).head
    assert rewritten.commit_id != change.commit_id
    assert set(fake_repo.prs) == {pr.number}
    assert fake_repo.prs[pr.number].head_ref == branch
    assert pr.body == "Existing body"
    assert read_remote_ref(fake_repo.git_dir, branch) == rewritten.commit_id

    external_commit = fake_repo.advance_branch(
        branch, path="feature-1.txt", contents="Another edit\n", message="External edit"
    )
    assert run_main(repo, config_path, "submit", change.change_id) == 1
    assert read_remote_ref(fake_repo.git_dir, branch) == external_commit
    assert (
        run_main(repo, config_path, "relink", "--replace-remote", pr_number, change.change_id)
        == 0
    )
    link = TrackingStore.for_repo(repo).load().prs[change.change_id]
    assert link.submitted_baseline.commit_id == external_commit
    assert read_remote_ref(fake_repo.git_dir, branch) == external_commit


def test_checkout_keeps_the_link_at_the_tip_of_a_multi_commit_pr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    branch = "feature"
    update_remote_ref(fake_repo, branch=branch, target="main")
    fake_repo.advance_branch(branch, path="base", contents="base", message="Foundation")
    head = fake_repo.advance_branch(branch, path="tip", contents="tip", message="Feature")
    pr = fake_repo.create_pr(base_ref="main", body="Details", head_ref=branch, title="Feature")
    run_command(["jj", "git", "fetch"], repo)
    change = selected_stack(repo, head).head

    assert run_main(repo, config_path, "relink", "--adopt", str(pr.number), head) == 0
    assert run_main(repo, config_path, "checkout", "--pull-request", str(pr.number)) == 0
    assert "jj squash" not in capsys.readouterr().err
    assert set(TrackingStore.for_repo(repo).load().prs) == {change.change_id}
    assert run_main(repo, config_path, "submit", change.change_id) == 0
    assert len(fake_repo.prs) == 2
    assert pr.base_ref == fake_repo.prs[2].head_ref
    assert pr.head_ref == branch


@pytest.mark.parametrize("problem", ["default", "shared", "already-linked"])
def test_adopt_refuses_unsafe_links(tmp_path: Path, monkeypatch, capsys, problem: str) -> None:
    repo, fake_repo = init_fake_github_repo_with_manual_pr(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    change = selected_stack(repo).head
    branch = "feature"
    update_remote_ref(fake_repo, branch=branch, target=change.commit_id)
    pr = fake_repo.create_pr(base_ref="main", body="", head_ref=branch, title="Feature")
    if problem == "default":
        fake_repo.default_branch = branch
        reason = "default branch"
    elif problem == "shared":
        update_remote_ref(fake_repo, branch="release", target="main")
        fake_repo.create_pr(base_ref="release", body="", head_ref=branch, title="Other PR")
        reason = "only open PR"
    else:
        assert run_main(repo, config_path, "relink", "1", change.change_id) == 0
        reason = "already has a saved"
    store = TrackingStore.for_repo(repo)
    before = store.load()
    assert run_main(repo, config_path, "relink", "--adopt", str(pr.number), change.change_id) == 1
    assert reason in " ".join(capsys.readouterr().err.split())
    assert store.load() == before


def test_relink_attaches_pr_whose_branch_is_at_the_local_commit(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_manual_pr(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    change_id = selected_stack(repo).changes[-1].change_id
    manual_bookmark = fake_repo.prs[1].head_ref

    exit_code = run_main(
        repo,
        config_path,
        "relink",
        "https://github.com/octo-org/stacked-prs/pull/1",
        change_id,
    )
    captured = capsys.readouterr()
    relinked_state = TrackingStore.for_repo(repo).load()

    assert exit_code == 0
    assert "Relinked PR #1" in captured.out
    assert relinked_state.prs[change_id].pr_identity.head_ref == manual_bookmark
    assert relinked_state.prs[change_id].pr_identity.pr_number == 1

    run_command(
        ["jj", "describe", "--ignore-immutable", "-r", change_id, "-m", "feature 1 relinked"],
        repo,
    )
    exit_code = run_main(repo, config_path, "submit", change_id)
    captured = capsys.readouterr()
    rewritten_stack = selected_stack(repo, change_id)

    assert exit_code == 0
    assert set(fake_repo.prs) == {1}
    assert (
        read_remote_ref(fake_repo.git_dir, manual_bookmark)
        == rewritten_stack.changes[-1].commit_id
    )


def test_relink_refuses_unsubmitted_remote_work_unless_replaced(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_submitted_feature(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    change = selected_stack(repo).changes[-1]
    remote_head = fake_repo.advance_branch(
        fake_repo.prs[1].head_ref,
        path="feature-1.txt",
        contents="feature 1 with a suggestion\n",
        message="Apply suggestions from code review",
    )
    state_store = TrackingStore.for_repo(repo)

    exit_code = run_main(repo, config_path, "relink", "1", change.change_id)
    captured = capsys.readouterr()

    unwrapped = " ".join(captured.err.split())
    assert exit_code == 1
    assert "Apply suggestions from code review" in unwrapped
    assert "jj-stack checkout --pull-request 1" in unwrapped
    assert f"jj-stack relink --replace-remote 1 {change.change_id[:8]}" in unwrapped
    assert (
        state_store.load().prs[change.change_id].submitted_baseline.commit_id == change.commit_id
    )

    exit_code = run_main(repo, config_path, "relink", "--replace-remote", "1", change.change_id)
    capsys.readouterr()

    assert exit_code == 0
    assert state_store.load().prs[change.change_id].submitted_baseline.commit_id == remote_head

    exit_code = run_main(repo, config_path, "submit", change.change_id)
    capsys.readouterr()

    assert exit_code == 0
    assert read_remote_ref(fake_repo.git_dir, fake_repo.prs[1].head_ref) == change.commit_id


def test_relink_reports_missing_pr_without_traceback(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)
    commit_file(repo, "feature 1", "feature-1.txt")
    change_id = selected_stack(repo).changes[-1].change_id

    exit_code = run_main(repo, config_path, "relink", "999", change_id)
    captured = capsys.readouterr()

    assert exit_code == EXIT_GITHUB
    assert "Could not load pull request #999" in captured.err
    assert "Traceback" not in captured.err


def test_relink_explains_recovery_after_change_id_replacement(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_manual_pr(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    original_change_id = selected_stack(repo).changes[-1].change_id
    run_command(
        ["jj", "new", f"{original_change_id}-", "-m", "replacement feature 1"],
        repo,
    )
    run_command(["jj", "restore", "--from", original_change_id], repo)
    replacement_change_id = selected_stack(repo).changes[-1].change_id
    run_command(["jj", "abandon", original_change_id], repo)

    exit_code = run_main(repo, config_path, "relink", "1", replacement_change_id)
    captured = capsys.readouterr()

    assert exit_code == 1
    assert (
        f"belongs to change {original_change_id[:8]}, not selected change "
        f"{replacement_change_id[:8]}" in captured.err
    )
    assert "jj-stack checkout --pull-request 1" in captured.err
    assert replacement_change_id not in TrackingStore.for_repo(repo).load().prs


def test_relink_rejects_pr_with_missing_remote_head_branch(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    repo, fake_repo = init_fake_github_repo_with_manual_pr(tmp_path)
    config_path = configure_submit_environment(monkeypatch, tmp_path, fake_repo)

    change_id = selected_stack(repo).changes[-1].change_id
    manual_bookmark = fake_repo.prs[1].head_ref
    run_command(
        ["jj", "describe", "--ignore-immutable", "-r", change_id, "-m", "feature 1 relinked"],
        repo,
    )
    run_command(
        [
            "git",
            "--git-dir",
            str(fake_repo.git_dir),
            "update-ref",
            "-d",
            f"refs/heads/{manual_bookmark}",
        ],
        fake_repo.git_dir.parent,
    )

    exit_code = run_main(repo, config_path, "relink", "1", change_id)
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "no longer exists" in captured.err
