"""Link a change to an existing pull request.

Use `jj-stack relink` in these situations:

- To keep an open PR created outside jj-stack, run `jj-stack relink --adopt <pr> <change-id>`
  before editing the change. The local commit must match the PR head exactly. The branch must
  belong to this repo, differ from its default branch, and have only one open PR. Later submits
  update that branch, and cleanup can delete it.

- You ran `jj-stack unstack --local` and now want to use those PRs again. That command removes
  the local links between changes and PRs, but leaves the PRs open on GitHub. Run
  `jj-stack relink <pr> <change-id>` for each PR to restore its link. The same repair applies
  if you deleted jj-stack's local tracking file. Use `--adopt` again for a PR branch you linked
  from outside jj-stack.

- Someone pushed another version to your PR branch, and you want to replace it with your
  local version. `jj-stack submit` stops to avoid overwriting their work. After checking the
  changes on GitHub, run `jj-stack relink --replace-remote <pr> <change-id>` so the next
  `jj-stack submit` can overwrite that version. To keep their work instead, bring it into your
  repo with `jj-stack checkout --pull-request <pr>`.

After relinking, run `jj-stack submit <head-change-id>` to update the stack's PRs. Use the
change ID for each PR when relinking, and the top change's ID when submitting the stack.
The existing PRs keep their numbers and discussions.

`jj-stack relink` itself only updates local tracking. `jj-stack submit` changes GitHub.
A PR already linked to a change cannot be transferred to another change ID.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal

import jj_stack.console as console
import jj_stack.ui as ui
from jj_stack.bootstrap import CommandContext, GlobalOptions, bootstrap_context
from jj_stack.concurrency import wait_for_read_tasks
from jj_stack.errors import CliError
from jj_stack.formatting import format_pr_label, format_pr_number
from jj_stack.github.client import GithubClient
from jj_stack.github.error_messages import observe_github_repo
from jj_stack.github.pr_refs import (
    load_pr,
    parse_repo_pr_reference,
    pr_head_repo_problem,
    require_managed_pr_head,
)
from jj_stack.github.resolution import (
    GithubRepoAddress,
    require_github_repo,
    select_submit_remote,
)
from jj_stack.identifiers import ChangeId, CommitId, short_change_id
from jj_stack.models.github import GithubPR
from jj_stack.models.stack import LocalCommit
from jj_stack.models.tracking import PRIdentity, SubmittedBaseline, TrackedPR, TrackingState
from jj_stack.pr_branch_namespace import current_pr_branch_namespace, pr_branch_matches_change
from jj_stack.stack.change_state import (
    BranchDisagrees,
    BranchMissing,
    ChangeObservation,
    PRHeadMoved,
    classify,
    stop_error,
)
from jj_stack.stack.pr_branches import require_unique_pr_claims
from jj_stack.stack.selected import require_submittable_changes, select_stack_path
from jj_stack.state.operation_lock import operation_lock

HELP = "Link a change to an existing pull request"

type RelinkMode = Literal["adopt", "replace-remote"] | None


@dataclass(frozen=True, slots=True)
class RelinkResult:
    """Explicit PR relink result for one local change."""

    branch: str
    change_id: ChangeId
    pr_number: int
    pr_url: str
    subject: str


def relink(
    *,
    global_options: GlobalOptions,
    pr: str,
    mode: RelinkMode,
    revset: str,
) -> int:
    """CLI entrypoint for `relink`."""

    context = bootstrap_context(global_options)
    with operation_lock(context.state_store, command="relink"):
        result = asyncio.run(
            _run_relink_async(
                context=context,
                pr_reference=pr,
                mode=mode,
                revset=revset,
            )
        )
    pr_label = format_pr_label(result.pr_number, url=result.pr_url)
    console.output(
        t"Relinked {pr_label} for {result.subject} "
        t"({ui.change_id(result.change_id)}) -> {ui.bookmark(result.branch)}"
    )
    return 0


async def _run_relink_async(
    *,
    context: CommandContext,
    pr_reference: str,
    mode: RelinkMode,
    revset: str,
) -> RelinkResult:
    client = context.jj_client
    state = context.state_store.load()
    stack = select_stack_path(
        jj_client=client,
        revset=revset,
        state=state,
    ).stack
    # An untracked bookmark for the PR itself may be the only reason the path is immutable.
    recheck_immutable = mode == "adopt" and any(item.immutable for item in stack.changes)
    if not recheck_immutable:
        require_submittable_changes(stack.changes)
    if not stack.changes:
        raise CliError("The selected stack has no changes to link to a pull request.")
    change = stack.head
    tracked_pr = state.prs.get(change.change_id)
    remote = select_submit_remote(client.list_git_remotes())
    repo = require_github_repo(remote)
    pr_number = parse_repo_pr_reference(reference=pr_reference, github_repo=repo)
    async with context.open_github_client(repo=repo) as github_client:
        pr = await _load_exact_relink_pr(
            github_client=github_client,
            pr_number=pr_number,
            repo=repo,
        )
        branch = pr.head.ref
        identity = PRIdentity(pr_number=pr.number, head_ref=branch)
        saved = tracked_pr is not None and tracked_pr.pr_identity == identity
        require_unique_pr_claims(
            saved={key: tracked.pr_identity for key, tracked in state.prs.items()},
            replacements={change.change_id: identity},
        )
        if mode == "adopt":
            if tracked_pr is not None and not saved:
                raise CliError(
                    t"Change {ui.change_id(change.change_id)} already has a saved link to "
                    t"{format_pr_label(tracked_pr.pr_identity.pr_number, repo=repo)}."
                )
            remote_target = await _observe_adoptable_branch(github_client, pr, change)
        else:
            if not saved:
                require_managed_pr_head(pr=pr, repo=repo)
            targets = await github_client.get_branch_targets(branches=(branch,))
            remote_target = targets.get(branch)
    option = f" --{mode}" if mode else ""
    retry = f"jj-stack relink{option} {pr_number} {short_change_id(change.change_id)}"
    # Classify the link as if it were already saved: the pull request must still agree with
    # its branch, and its head must be this change's commit or the commit last submitted.
    link_state = classify(
        ChangeObservation(
            change_id=change.change_id,
            tracked=TrackedPR(
                pr_identity=identity,
                submitted_baseline=tracked_pr.submitted_baseline
                if tracked_pr is not None
                else SubmittedBaseline(commit_id=change.commit_id),
            ),
            branch=branch,
            remote_name=remote.name,
            local=(change,),
            selected=change,
            pr=pr,
            remote_target=remote_target,
        )
    )
    if isinstance(link_state, (BranchMissing, BranchDisagrees)):
        raise stop_error(link_state, rerun=retry)
    # A saved identity suffices for an ordinary branch. Names that identify a change
    # still have to agree with the change ID in the remote commit, even for replacement.
    check_name = not saved or pr_branch_matches_change(branch, change.change_id)
    moved = (
        stop_error(link_state, rerun=retry)
        if isinstance(link_state, PRHeadMoved) and mode != "replace-remote"
        else None
    )
    if moved is not None or (check_name and pr.head.sha != change.commit_id):
        remote_head = client.read_remote_git_commit(remote=remote.name, commit_id=pr.head.sha)
        if check_name:
            _require_original_change(pr, change.change_id, remote_head.change_id)
        if moved is not None:
            raise CliError(
                (
                    moved.message,
                    t" Its head commit is by {remote_head.author}: {remote_head.subject}.",
                ),
                hint=moved.hint,
            )
    elif mode != "adopt" and check_name:
        _require_original_change(pr, change.change_id)
    link = TrackedPR(
        pr_identity=identity, submitted_baseline=SubmittedBaseline(commit_id=pr.head.sha)
    )
    if recheck_immutable:
        # Apply the usual bookmark exception to the verified link before persisting it.
        pending = TrackingState(prs={**state.prs, change.change_id: link})
        stack = select_stack_path(jj_client=client, revset=change.commit_id, state=pending).stack
        require_submittable_changes(stack.changes)
    context.state_store.relink_prs(replacements={change.change_id: link})
    return RelinkResult(
        branch=branch,
        change_id=change.change_id,
        pr_number=pr_number,
        pr_url=pr.html_url,
        subject=change.subject,
    )


def _require_original_change(
    pr: GithubPR, change_id: ChangeId, remote_change_id: ChangeId | None = None
) -> None:
    branch = pr.head.ref
    pr_number = pr.number
    pr_number_label = format_pr_number(pr_number, url=pr.html_url)
    if (
        remote_change_id is not None
        and remote_change_id != change_id
        and pr_branch_matches_change(branch, remote_change_id)
    ):
        raise CliError(
            t"Pull request {pr_number_label} belongs to change "
            t"{ui.change_id(remote_change_id)}, not selected change "
            t"{ui.change_id(change_id)}.",
            hint=t"If {ui.change_id(remote_change_id)} still exists locally, run "
            t"{ui.cmd(f'jj-stack relink {pr_number} {short_change_id(remote_change_id)}')} "
            t"instead. If you rewrote history and {ui.change_id(change_id)} replaced "
            t"it, recover the original change with "
            t"{ui.cmd(f'jj-stack checkout --pull-request {pr_number}')}, then move the "
            t"edits you want to keep onto it. {ui.cmd('jj-stack relink')} cannot assign a PR to "
            t"a replacement change ID.",
        )
    if not pr_branch_matches_change(branch, change_id):
        raise CliError(
            t"PR branch {ui.bookmark(branch)} for pull request {pr_number_label} was not "
            t"created for change {ui.change_id(change_id)}; its name must end with "
            t"that change's short ID."
        )


async def _observe_adoptable_branch(
    github_client: GithubClient, pr: GithubPR, change: LocalCommit
) -> CommitId | None:
    branch = pr.head.ref
    label = format_pr_label(pr.number, url=pr.html_url)
    if pr.head.sha != change.commit_id:
        raise CliError(
            t"{label} must point to the exact local commit for {ui.change_id(change.change_id)}.",
            hint=t"Fetch {ui.bookmark(branch)} with {ui.cmd('jj git fetch')} and select "
            t"the PR head before editing it.",
        )
    if current_pr_branch_namespace().contains(branch):
        _require_original_change(pr, change.change_id)
    repo_task = asyncio.create_task(observe_github_repo(github_client))
    prs_task = asyncio.create_task(github_client.get_open_prs_by_head_refs(head_refs=(branch,)))
    targets_task = asyncio.create_task(github_client.get_branch_targets(branches=(branch,)))
    await wait_for_read_tasks(repo_task, prs_task, targets_task)
    default = repo_task.result().default_branch
    if not default:
        raise CliError("GitHub did not identify the default branch, so the PR cannot be linked.")
    if branch == default:
        raise CliError(t"Cannot link the repository's default branch {ui.bookmark(branch)}.")
    matches = prs_task.result().get(branch, ())
    if len(matches) != 1 or matches[0].number != pr.number:
        raise CliError(
            t"{label} must be the only open PR with head branch {ui.bookmark(branch)}."
        )
    if matches[0].head.sha != pr.head.sha:
        raise CliError(t"{label} changed while checking its branch. Fetch and retry.")
    return targets_task.result().get(branch)


async def _load_exact_relink_pr(
    *,
    github_client: GithubClient,
    pr_number: int,
    repo: GithubRepoAddress,
) -> GithubPR:
    pr = await load_pr(github_client=github_client, pr_number=pr_number)
    pr_number_label = format_pr_number(pr.number, url=pr.html_url)
    if pr.state != "open":
        raise CliError(
            t"Pull request {pr_number_label} is {pr.state}, so it cannot be relinked.",
            hint=t"Only open pull requests can be relinked. If this PR was closed without "
            t"merging, reopen it on GitHub first. For a merged PR, run {ui.cmd('jj-stack sync')} "
            t"for its local stack.",
        )
    if (problem := pr_head_repo_problem(pr, repo)) is not None:
        raise CliError(problem)
    return pr
