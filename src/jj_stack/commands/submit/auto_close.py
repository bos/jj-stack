"""Prevent GitHub's reachability-based pull request auto-close."""

from __future__ import annotations

import jj_stack.ui as ui
from jj_stack.commands.github_run import GithubRun
from jj_stack.concurrency import run_bounded_tasks
from jj_stack.errors import CliError
from jj_stack.formatting import format_pr_label
from jj_stack.github.client import GithubClient, GithubClientError
from jj_stack.identifiers import CommitId
from jj_stack.models.github import GithubPR

from .models import PRSyncPlan


async def retarget_pr_bases_before_branch_push(
    *,
    github_client: GithubClient,
    prs: tuple[GithubPR, ...],
    trunk_branch: str,
) -> None:
    """Move PR bases that would auto-close after the push to trunk first."""

    await run_bounded_tasks(
        items=prs,
        run_item=lambda pr: _retarget_pr_base_before_branch_push(
            github_client=github_client,
            pr=pr,
            trunk_branch=trunk_branch,
        ),
    )


async def predict_prs_auto_closed_by_push(
    run: GithubRun,
    *,
    plans: tuple[PRSyncPlan, ...],
    known_targets: dict[str, CommitId],
) -> tuple[GithubPR, ...]:
    """Find open PRs whose current base will contain their head after the atomic push."""

    if not any(plan.prepared.remote_action == "pushed" for plan in plans):
        return ()

    # A reordered stack can move both ends of a PR. Planned targets take precedence
    # over observed tips, and only bases outside both sets need another GitHub read.
    targets = known_targets.copy()
    open_prs: list[tuple[CommitId, GithubPR]] = []
    for plan in plans:
        prepared = plan.prepared
        targets[prepared.branch] = prepared.change.commit_id
        if prepared.pr is not None and prepared.pr.state == "open":
            open_prs.append((prepared.change.commit_id, prepared.pr))
    missing = tuple(
        dict.fromkeys(pr.base.ref for _, pr in open_prs if pr.base.ref not in targets)
    )
    if missing:
        targets.update(await run.github.get_branch_targets(branches=missing))

    auto_close_heads = run.context.jj_client.query_paired_ancestor_membership(
        tuple((head, targets[pr.base.ref]) for head, pr in open_prs if pr.base.ref in targets)
    )
    return tuple(pr for head, pr in open_prs if head in auto_close_heads)


async def _retarget_pr_base_before_branch_push(
    *,
    github_client: GithubClient,
    pr: GithubPR,
    trunk_branch: str,
) -> None:
    try:
        await github_client.update_pr(
            pr_id=pr.node_id,
            base=trunk_branch,
        )
    except GithubClientError as error:
        pr_label = format_pr_label(pr.number, url=pr.html_url)
        raise CliError(
            t"Could not retarget {pr_label} to "
            t"{ui.bookmark(trunk_branch)} before pushing PR branches"
        ) from error
