"""Change and pull-request selection helpers for command modules."""

from __future__ import annotations

from functools import cached_property

import jj_stack.ui as ui
from jj_stack.bootstrap import CommandContext
from jj_stack.errors import AmbiguousSelectionError, CliError, UsageError
from jj_stack.formatting import format_pr_label
from jj_stack.github import resolution
from jj_stack.github.pr_refs import (
    parse_pr_number,
    parse_repo_pr_reference,
)
from jj_stack.github.resolution import GithubRepoAddress, select_submit_remote
from jj_stack.identifiers import ChangeId
from jj_stack.jj.client import JjClient
from jj_stack.models.tracking import TrackingState


class SelectionInputs:
    """Share one tracking snapshot across selectors within a single read or lock scope."""

    def __init__(self, context: CommandContext) -> None:
        self.jj_client = context.jj_client
        self._store = context.state_store

    @cached_property
    def state(self) -> TrackingState:
        # Let invalid selectors keep their own diagnostics before we need tracking.
        return self._store.load()


def resolve_linked_change_for_pr(
    *,
    inputs: SelectionInputs,
    pr_reference: str,
    revset: str | None,
) -> tuple[ChangeId, ui.Message]:
    """Resolve `--pull-request` to one linked local change ID, with the note that says so."""

    if revset is not None:
        raise UsageError(
            t"Use either {ui.cmd('<revset>')} or {ui.cmd('--pull-request')}, not both."
        )

    pr_number, repo = resolve_pr_reference(
        jj_client=inputs.jj_client,
        pr_reference=pr_reference,
    )
    pr_label = format_pr_label(pr_number, repo=repo)
    matching_change_ids = [
        change_id
        for change_id, tracked in inputs.state.prs.items()
        if tracked.pr_identity.pr_number == pr_number
    ]
    if not matching_change_ids:
        raise CliError(
            t"{pr_label} is not linked to any local change.",
            hint=(
                t"Fetch and link the PR stack with "
                t"{ui.cmd(f'jj-stack checkout --pull-request {pr_number}')}, or link an "
                t"existing local change with "
                t"{ui.cmd(f'jj-stack relink {pr_number} <change-id>')}."
            ),
        )
    if len(matching_change_ids) > 1:
        raise AmbiguousSelectionError(
            t"{pr_label} is linked to multiple local changes.",
            hint=t"Run {ui.cmd('jj-stack list')} to find the conflicting saved links. Forget "
            t"the incorrect stack's links with {ui.cmd('jj-stack unstack --local <change-id>')}, "
            t"then link the intended change with "
            t"{ui.cmd(f'jj-stack relink {pr_number} <change-id>')}.",
        )

    change_id = matching_change_ids[0]
    return change_id, t"Using {pr_label} for change {ui.change_id(change_id)}"


def resolve_pr_reference(
    *,
    jj_client: JjClient,
    pr_reference: str,
) -> tuple[int, GithubRepoAddress | None]:
    """Resolve a pull-request selector and its repo when one is available."""

    pr_number = parse_pr_number(pr_reference)
    remotes = jj_client.list_git_remotes()
    try:
        remote = select_submit_remote(remotes)
    except CliError as error:
        if pr_number is not None:
            return pr_number, None
        raise CliError(
            t"Could not determine the GitHub repo for {ui.cmd('--pull-request')}; "
            t"use a pull request number or fix the selected remote.",
            hint=error.hint,
        ) from error
    github_repo = resolution.parse_github_repo(remote)
    if github_repo is None:
        if pr_number is not None:
            return pr_number, None
        raise CliError(
            t"Could not determine the GitHub repo for {ui.cmd('--pull-request')}; "
            t"use a pull request number or fix the selected remote."
        )

    return parse_repo_pr_reference(reference=pr_reference, github_repo=github_repo), github_repo
