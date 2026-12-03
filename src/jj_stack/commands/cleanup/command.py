"""Clean up closed or merged pull requests.

This removes unused PR branches, stack overview comments, and saved pull request links. It keeps
your local changes and other comments on GitHub. For merged PRs, run `jj-stack sync` first to
update the local stack.

With no selector, it checks the whole repo. A revset limits cleanup to one local stack;
`--pull-request` selects one tracked pull request, and `--pull-request orphans` selects every
tracked pull request whose local change is gone. Add `--close` to a `--pull-request` selection
to retarget those open pull requests to trunk and close them before cleanup. To close a whole
stack, first run `jj-stack unstack`, then close each PR from the top of the stack downward.

Without `--close`, open pull requests are left alone.

Cleanup keeps a branch while another PR still uses it as its base (an open PR, or a closed PR
that GitHub could still reopen), or while its GitHub stack also holds an unmerged PR that cleanup
leaves in place. The message names the PR or stack to update before retrying cleanup. When cleanup
removes every unmerged PR in a GitHub stack, it removes that stack first.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, replace

import jj_stack.console as console
import jj_stack.ui as ui
from jj_stack.bootstrap import CommandContext, GlobalOptions, bootstrap_context
from jj_stack.commands.cleanup.actions import (
    UNTRUSTED_PR_STATES,
    CleanupAction,
    apply_github_stack_removal,
    apply_overview_comment_cleanup,
    apply_remote_branch_cleanup,
    blocked_pr_action,
    close_pr_on_trunk,
    plan_github_stack_cleanup,
    plan_pr_cleanup,
)
from jj_stack.commands.github_run import GithubRun
from jj_stack.errors import (
    AmbiguousSelectionError,
    CliError,
    UsageError,
    error_hint,
    error_message,
)
from jj_stack.formatting import format_pr_label
from jj_stack.github.client import GithubClient, GithubClientError
from jj_stack.github.error_messages import remote_and_github_unavailable_messages
from jj_stack.github.overview_comments import STACK_OVERVIEW_COMMENT_MARKER
from jj_stack.github.resolution import GithubTarget, UnresolvedGithubTarget, resolve_github_target
from jj_stack.identifiers import ChangeId, short_change_id
from jj_stack.jj.client import PRRefUpdate
from jj_stack.models.git import GitRemote
from jj_stack.models.github import GithubIssueComment, GithubPR, GithubRepo, GithubStack
from jj_stack.models.tracking import TrackedPR, TrackingState
from jj_stack.stack.change_state import classify, enumerate_orphaned_records
from jj_stack.stack.pr_facts import (
    RepoFacts,
    observe_github_stacks,
    observe_prs,
)
from jj_stack.stack.repo import observe_repo_paths
from jj_stack.stack.selected import select_stack_path
from jj_stack.stack.selection import resolve_pr_reference
from jj_stack.stack.trunk import observe_trunk_branch
from jj_stack.state.operation_lock import operation_lock
from jj_stack.ui import plain_text

HELP = "Remove unused PR branches, stack overview comments, and saved links"


@dataclass(frozen=True, slots=True)
class PreparedCleanup:
    """Locally prepared cleanup inputs before any GitHub inspection."""

    candidates: dict[ChangeId, TrackedPR]
    close_open_prs: bool
    context: CommandContext
    dry_run: bool
    github_target: GithubTarget | UnresolvedGithubTarget
    state: TrackingState
    # Dry-run previews assume these PRs lose their dependents and these changes leave history.
    preview_detached_dependents: frozenset[int] = frozenset()
    preview_local_removals: frozenset[ChangeId] = frozenset()


@dataclass(frozen=True, slots=True)
class _CleanupPass:
    """Inputs shared by every PR in one cleanup pass against GitHub."""

    github_client: GithubClient
    github_repo: GithubRepo | None
    prepared: PreparedCleanup
    record_action: Callable[[CleanupAction], None]
    remote: GitRemote


@dataclass(frozen=True, slots=True)
class PRCleanup:
    """One eligible PR, its branch deletion, and an optional close after retargeting."""

    pr: GithubPR
    update: PRRefUpdate | None
    close_to: str | None = None


type CleanupPreflight = PRCleanup | CleanupAction | None


def cleanup(
    *,
    global_options: GlobalOptions,
    close: bool,
    dry_run: bool,
    pr: str | None,
    revset: str | None,
) -> int:
    """CLI entrypoint for `cleanup`."""

    if pr is not None and revset is not None:
        raise UsageError("jj-stack cleanup --pull-request cannot be combined with a revset.")
    if close and pr is None:
        raise UsageError("jj-stack cleanup --close requires --pull-request.")

    context = bootstrap_context(global_options)
    with operation_lock(
        context.state_store,
        command="cleanup",
        mutating=not dry_run,
    ):
        with console.spinner(description="Loading PR state"):
            prepared_cleanup = _prepare_cleanup(
                close=close,
                context=context,
                dry_run=dry_run,
                pr=pr,
                revset=revset,
            )
        return _run_cleanup_command(prepared_cleanup)


def _run_cleanup_command(prepared_cleanup: PreparedCleanup) -> int:
    """Render and run cleanup for the selected pull requests."""

    github_target = prepared_cleanup.github_target
    if prepared_cleanup.candidates and isinstance(github_target, UnresolvedGithubTarget):
        for message in remote_and_github_unavailable_messages(
            github_error=github_target.github_repo_error,
            github_repo=None,
            remote=github_target.remote,
            remote_error=github_target.remote_error,
        ):
            console.warning(plain_text(message))

    actions = asyncio.run(_run_cleanup_async(prepared_cleanup=prepared_cleanup))
    if not actions:
        console.output("No cleanup actions needed.")
    return 1 if any(action.status == "blocked" for action in actions) else 0


async def cleanup_tracked_prs(
    run: GithubRun,
    *,
    change_ids: tuple[ChangeId, ...],
    planned_detached_dependents: frozenset[int] = frozenset(),
    planned_local_removals: frozenset[ChangeId] = frozenset(),
) -> bool:
    """Run cleanup for PRs reconciled by another command, returning whether any was blocked."""

    context = run.context
    dry_run = run.dry_run
    state = context.state_store.load()
    prepared_cleanup = PreparedCleanup(
        candidates=_cleanup_candidates(state, change_ids),
        close_open_prs=False,
        context=context,
        dry_run=dry_run,
        github_target=run.target,
        state=state,
        preview_detached_dependents=planned_detached_dependents if dry_run else frozenset(),
        preview_local_removals=planned_local_removals if dry_run else frozenset(),
    )

    def retry_hint() -> ui.Message:
        remaining = context.state_store.load().prs
        commands = tuple(
            f"jj-stack cleanup --pull-request {tracked.pr_identity.pr_number}"
            for change_id in change_ids
            if (tracked := remaining.get(change_id)) is not None
        )
        if not commands:
            return t"Inspect remaining work with {ui.cmd('jj-stack list')}."
        return t"Finish cleanup with {ui.join(ui.cmd, commands)}."

    try:
        actions = await _run_cleanup_async(
            github_client=run.github,
            github_repo=None if run.trunk is None else run.trunk.github_repo,
            prepared_cleanup=prepared_cleanup,
        )
    except (CliError, GithubClientError) as error:
        if error_hint(error) is not None:
            raise
        raise CliError(error_message(error), hint=retry_hint()) from error
    blocked = any(action.status == "blocked" for action in actions)
    if blocked:
        console.note(retry_hint())
    return blocked


async def cleanup_stack_without_local_copies(run: GithubRun, *, change_id: ChangeId) -> int:
    """Clean up the merged PRs of a tracked change's GitHub stack once its local copies are gone.

    jj abandons the old targets of remote refs that a fetch deletes or moves. When GitHub deleted
    the merged PR branches and they were visible as bookmarks, the fetch removed the local copies
    itself, leaving only the saved links to reconcile.
    """

    state = run.context.state_store.load()
    tracked = state.prs.get(change_id)
    if tracked is None:
        # Another command, such as a sync run while merge waited, already finished the cleanup.
        console.output(
            t"Nothing left to clean up: {ui.change_id(change_id)} no longer has a saved link."
        )
        return 0
    pr_number = tracked.pr_identity.pr_number
    console.output(
        t"Change {ui.change_id(change_id)} has no visible commit, so there is no local stack to "
        t"update; cleaning up its merged pull requests."
    )
    with console.spinner(description="Inspecting GitHub stacks"):
        stacks = await observe_github_stacks(github=run.github)
    stack = next((item for item in stacks if pr_number in item.pr_numbers), None)
    selected = {pr_number}
    if stack is not None:
        selected.update(pr.number for pr in stack.historical_prs)
    blocked = await cleanup_tracked_prs(
        run,
        change_ids=tuple(
            linked_change_id
            for linked_change_id, tracked in state.prs.items()
            if tracked.pr_identity.pr_number in selected
        ),
    )
    return 1 if blocked else 0


def _prepare_cleanup(
    *,
    close: bool,
    context: CommandContext,
    dry_run: bool,
    pr: str | None,
    revset: str | None,
) -> PreparedCleanup:
    """Resolve local cleanup inputs before any GitHub network inspection."""

    state_store = context.state_store
    state = state_store.load()
    selected_change_ids = _resolve_cleanup_change_ids(
        context=context,
        pr=pr,
        revset=revset,
        state=state,
    )

    return PreparedCleanup(
        candidates=_cleanup_candidates(
            state, state.prs if selected_change_ids is None else selected_change_ids
        ),
        close_open_prs=close,
        context=context,
        dry_run=dry_run,
        github_target=resolve_github_target(context.jj_client.list_git_remotes()),
        state=state,
    )


def _cleanup_candidates(
    state: TrackingState, change_ids: Iterable[ChangeId]
) -> dict[ChangeId, TrackedPR]:
    return {
        change_id: tracked
        for change_id in change_ids
        if (tracked := state.prs.get(change_id)) is not None
    }


def _resolve_cleanup_change_ids(
    *,
    context: CommandContext,
    pr: str | None,
    revset: str | None,
    state: TrackingState,
) -> tuple[ChangeId, ...] | None:
    """Resolve an optional cleanup selector to saved change IDs."""

    if pr == "orphans":
        repo_paths = observe_repo_paths(
            jj_client=context.jj_client,
            state=state,
        )
        tracked_stacks = tuple(path.stack for path in repo_paths.paths if path.tracked_change_ids)
        return tuple(
            orphan.change_id for orphan in enumerate_orphaned_records(state, tracked_stacks)
        )
    if pr is not None:
        pr_number, repo = resolve_pr_reference(
            jj_client=context.jj_client,
            pr_reference=pr,
        )
        matches = tuple(
            change_id
            for change_id, tracked in state.prs.items()
            if tracked.pr_identity.pr_number == pr_number
        )
        if len(matches) > 1:
            pr_label = format_pr_label(pr_number, repo=repo)
            raise AmbiguousSelectionError(
                t"Multiple saved links claim {pr_label}.",
                hint=t"Run {ui.cmd('jj-stack list')} to inspect them and repair the incorrect "
                t"link.",
            )
        if not matches:
            pr_label = format_pr_label(pr_number, repo=repo)
            raise CliError(
                t"{pr_label} is not linked to any local change.",
                hint=t"For an open PR, save its link with "
                t"{ui.cmd(f'jj-stack checkout --pull-request {pr_number}')}. "
                t"To close it without jj-stack, run {ui.cmd(f'gh pr close {pr_number}')}.",
            )
        return matches
    if revset is None:
        return None
    stack = select_stack_path(
        jj_client=context.jj_client,
        revset=revset,
        state=state,
    ).stack
    return tuple(change.change_id for change in stack.changes if change.change_id in state.prs)


async def _run_cleanup_async(
    *,
    github_client: GithubClient | None = None,
    github_repo: GithubRepo | None = None,
    prepared_cleanup: PreparedCleanup,
) -> tuple[CleanupAction, ...]:
    actions: list[CleanupAction] = []

    def record_action(action: CleanupAction) -> None:
        if not actions:
            console.output("Cleanup preview:" if prepared_cleanup.dry_run else "Cleanup:")
        actions.append(action)
        console.action_row(
            kind=None if action.kind == "tracking" else action.kind,
            status=action.status,
            body=action.body,
        )

    candidates = prepared_cleanup.candidates
    github_target = prepared_cleanup.github_target
    if isinstance(github_target, GithubTarget) and candidates:
        client_context = (
            nullcontext(github_client)
            if github_client is not None
            else prepared_cleanup.context.open_github_client(repo=github_target.repo)
        )
        async with client_context as client:
            await _run_tracked_pr_cleanup_pass(
                _CleanupPass(
                    client, github_repo, prepared_cleanup, record_action, github_target.remote
                )
            )
    elif candidates:
        for change_id, candidate in candidates.items():
            record_action(
                CleanupAction(
                    kind="tracking",
                    status="blocked",
                    body=t"cannot inspect PR #{candidate.pr_identity.pr_number} for "
                    t"{ui.change_id(change_id)} because the GitHub repo "
                    t"cannot be resolved",
                )
            )
    return tuple(actions)


async def _run_tracked_pr_cleanup_pass(cleanup_pass: _CleanupPass) -> None:
    """Clean up closed PRs, skipping open PRs and ambiguous links."""

    prepared_cleanup = cleanup_pass.prepared
    candidates = prepared_cleanup.candidates
    github_client = cleanup_pass.github_client
    observation = await observe_prs(
        branch_reads="targets_and_prs",
        change_ids=tuple(candidates),
        context=prepared_cleanup.context,
        github_client=github_client,
        github_repo_snapshot=cleanup_pass.github_repo,
        remote_name=cleanup_pass.remote.name,
        state=prepared_cleanup.state,
    )
    stack_blockers: dict[int, CleanupAction] = {}
    preflights = _plan_cleanup(prepared_cleanup, observation, stack_blockers)
    stacks, overview_comments = await _observe_cleanup_secondary_facts(
        github_client=github_client,
        pr_numbers=[
            plan.pr.number for plan in preflights.values() if isinstance(plan, PRCleanup)
        ],
    )
    while True:
        blockers, removable_stacks = plan_github_stack_cleanup(
            pr_numbers=tuple(
                plan.pr.number for plan in preflights.values() if isinstance(plan, PRCleanup)
            ),
            stacks=stacks,
        )
        if not blockers:
            break
        # A skipped deletion cannot free its base. Replan before mutating any stack or branch.
        stack_blockers.update(blockers)
        preflights = _plan_cleanup(prepared_cleanup, observation, stack_blockers)
    open_plans = {
        change_id: preflight
        for change_id, preflight in preflights.items()
        if isinstance(preflight, PRCleanup) and preflight.pr.state == "open"
    }
    if open_plans:
        jj_client = prepared_cleanup.context.jj_client
        trunk_commit_id = jj_client.resolve_commit("trunk()").commit_id
        trunk_branch, _targets = observe_trunk_branch(
            jj_client=jj_client,
            github_repo_state=observation.github_repo,
            remote=cleanup_pass.remote,
            trunk_commit_id=trunk_commit_id,
        )
        preflights.update(
            (change_id, replace(plan, close_to=trunk_branch))
            for change_id, plan in open_plans.items()
        )
    for stack in removable_stacks:
        cleanup_pass.record_action(
            await apply_github_stack_removal(
                dry_run=prepared_cleanup.dry_run,
                github_client=github_client,
                stack=stack,
            )
        )
    for change_id, preflight in preflights.items():
        stop_after_failure = await _cleanup_tracked_pr(
            cleanup_pass,
            preflight=preflight,
            candidate=candidates[change_id],
            change_id=change_id,
            overview_comments=overview_comments,
        )
        if stop_after_failure:
            break


def _plan_cleanup(
    prepared: PreparedCleanup,
    observation: RepoFacts,
    stack_blockers: dict[int, CleanupAction],
) -> dict[ChangeId, CleanupPreflight]:
    """Plan cleanup in rounds so branches are removed before the bases they free."""

    ordered: dict[ChangeId, CleanupPreflight] = {}
    detached = set(prepared.preview_detached_dependents)
    deleted_head_ids: set[str] = set()
    pending = tuple(prepared.candidates)
    while pending:
        blocked: dict[ChangeId, CleanupPreflight] = {}
        for change_id in pending:
            number = prepared.candidates[change_id].pr_identity.pr_number
            plan = stack_blockers.get(number) or _preflight_tracked_pr_cleanup(
                deleted_head_ids=deleted_head_ids,
                detached_dependents=detached,
                initial_observation=observation,
                change_id=change_id,
                prepared_cleanup=prepared,
            )
            if not isinstance(plan, PRCleanup):
                blocked[change_id] = plan
                continue
            ordered[change_id] = plan
            if plan.update is not None or plan.pr.state == "open":
                detached.add(plan.pr.number)
            if plan.update is not None and plan.pr.head_branch_id is not None:
                deleted_head_ids.add(plan.pr.head_branch_id)
        if len(blocked) == len(pending):
            ordered.update(blocked)
            break
        pending = tuple(blocked)
    return ordered


async def _observe_cleanup_secondary_facts(
    *,
    github_client: GithubClient,
    pr_numbers: list[int],
) -> tuple[tuple[GithubStack, ...] | CliError, dict[int, GithubIssueComment | None]]:
    """Join the two shared secondary observations with stack errors taking precedence."""

    if not pr_numbers:
        return (), {}
    stacks_task = asyncio.create_task(observe_github_stacks(github=github_client))
    comments_task = asyncio.create_task(
        github_client.find_issue_comments_by_body_marker(
            body_marker=STACK_OVERVIEW_COMMENT_MARKER,
            pr_numbers=pr_numbers,
        )
    )
    await asyncio.gather(stacks_task, comments_task, return_exceptions=True)
    try:
        stacks = await stacks_task
    except CliError as error:
        return error, {}
    return stacks, await comments_task


async def _cleanup_tracked_pr(
    cleanup_pass: _CleanupPass,
    *,
    preflight: CleanupPreflight,
    candidate: TrackedPR,
    change_id: ChangeId,
    overview_comments: dict[int, GithubIssueComment | None],
) -> bool:
    """Apply one planned cleanup, returning whether a partial failure must stop the pass."""

    dry_run = cleanup_pass.prepared.dry_run
    record_action = cleanup_pass.record_action
    identity = candidate.pr_identity
    if not isinstance(preflight, PRCleanup):
        if preflight is not None:
            record_action(preflight)
        return False
    pr = preflight.pr
    pr_label = format_pr_label(pr.number, url=pr.html_url)
    overview_comment = overview_comments[identity.pr_number]
    if preflight.close_to is not None:
        trunk_branch = preflight.close_to
        body = t"close {pr_label}"
        if pr.base.ref != trunk_branch:
            body = t"retarget {pr_label} to {ui.bookmark(trunk_branch)}, then close it"
        if not dry_run:
            reason = await close_pr_on_trunk(
                github_client=cleanup_pass.github_client,
                pr=pr,
                trunk_branch=trunk_branch,
            )
            if reason is not None:
                record_action(CleanupAction(kind="pull request", status="blocked", body=reason))
                return True
        record_action(
            CleanupAction(
                kind="pull request",
                status="planned" if dry_run else "applied",
                body=body,
            )
        )
    return await _apply_tracked_pr_cleanup(
        cleanup_pass,
        branch_update=preflight.update,
        overview_comment=overview_comment,
        pr=pr,
        candidate=candidate,
        change_id=change_id,
    )


def _preflight_tracked_pr_cleanup(
    *,
    deleted_head_ids: set[str],
    detached_dependents: set[int],
    initial_observation: RepoFacts,
    change_id: ChangeId,
    prepared_cleanup: PreparedCleanup,
) -> CleanupPreflight:
    state = classify(initial_observation.prs[change_id])
    if isinstance(state, UNTRUSTED_PR_STATES):
        return blocked_pr_action(state)
    local_commits = state.local
    pr = state.pr
    if pr.state == "open" and not prepared_cleanup.close_open_prs:
        if local_commits:
            return None
        pr_label = format_pr_label(pr.number, url=pr.html_url)
        return CleanupAction(
            kind="tracking",
            status="skipped",
            body=t"keep open orphan {pr_label}; to close it, run "
            t"{ui.cmd(f'jj-stack cleanup --pull-request {pr.number} --close')}",
        )
    update, blocker = plan_pr_cleanup(
        deleted_head_ids=deleted_head_ids,
        detached_dependents=detached_dependents,
        observation=initial_observation,
        state=state,
    )
    if blocker is not None:
        return blocker
    if (
        pr.state == "merged"
        and change_id not in prepared_cleanup.preview_local_removals
        and any(not commit.immutable for commit in local_commits)
    ):
        pr_label = format_pr_label(pr.number, url=pr.html_url)
        return CleanupAction(
            kind="tracking",
            status="skipped",
            body=t"keep the saved link for merged {pr_label}: "
            t"{ui.change_id(change_id)} is still in local history; run "
            t"{ui.cmd(f'jj-stack sync {short_change_id(change_id)}')} before cleanup",
        )
    return PRCleanup(pr=pr, update=update)


async def _apply_tracked_pr_cleanup(
    cleanup_pass: _CleanupPass,
    *,
    branch_update: PRRefUpdate | None,
    overview_comment: GithubIssueComment | None,
    pr: GithubPR,
    candidate: TrackedPR,
    change_id: ChangeId,
) -> bool:
    """Apply checked cleanup, returning whether a partial failure must stop the pass."""

    prepared_cleanup = cleanup_pass.prepared
    record_action = cleanup_pass.record_action
    mutation_started = not prepared_cleanup.dry_run and (
        branch_update is not None or overview_comment is not None
    )
    apply_remote_branch_cleanup(
        dry_run=prepared_cleanup.dry_run,
        jj_client=prepared_cleanup.context.jj_client,
        record_action=record_action,
        remote_name=cleanup_pass.remote.name,
        update=branch_update,
    )
    comment_actions, comments_current = await apply_overview_comment_cleanup(
        comment=overview_comment,
        dry_run=prepared_cleanup.dry_run,
        github_client=cleanup_pass.github_client,
        pr_number=candidate.pr_identity.pr_number,
    )
    for action in comment_actions:
        record_action(action)
    if not comments_current:
        return mutation_started
    action = CleanupAction(
        kind="tracking",
        status="planned" if prepared_cleanup.dry_run else "applied",
        body=t"forget the saved link between {format_pr_label(pr.number, url=pr.html_url)} and "
        t"{ui.change_id(change_id)}",
    )
    if not prepared_cleanup.dry_run:
        prepared_cleanup.context.state_store.remove_pr(change_id)
    record_action(action)
    return False
