"""Update a local stack after GitHub merges or rebases its pull requests.

`jj-stack sync` fetches trunk, removes obsolete local copies of merged changes, rebases the
remaining changes, updates their existing pull requests, and cleans up unused PR branches,
stack overview comments, and saved links. It never creates pull requests.

Run it after GitHub's Rebase stack action, or after a merge that `jj-stack merge` did not wait
for finishes on GitHub; when `merge` waits, it performs this update itself. While a selected PR
is still queued, sync leaves the stack unchanged.

After a Rebase stack action, sync checks that each PR branch holds only what you submitted,
rebases your changes onto the same base, and pushes them to the PR branches.

Sync stops if it would discard local edits, if a PR branch holds work you did not submit, or if
it cannot determine which local changes and PRs to update. The error explains what needs
attention. If a rebase produces conflicts, the local rebase stays in place but the affected PRs
are not updated. Resolve the conflicts with `jj`, then run `jj-stack submit <head-change-id>`.

`jj-stack sync --all` updates every local stack affected by a completed merge and cleans up merged
PRs whose local changes are gone. A blocked stack does not prevent it from syncing independent
stacks. It does not handle Rebase stack actions; use `jj-stack sync <head-change-id>` for those.

Use plain `jj rebase` when trunk merely advanced and GitHub did not rewrite the commits.
"""

from __future__ import annotations

import asyncio
import shlex
import sys
from dataclasses import replace

import jj_stack.console as console
import jj_stack.ui as ui
from jj_stack.bootstrap import CommandContext, GlobalOptions, bootstrap_context
from jj_stack.commands.cleanup.command import (
    cleanup_stack_without_local_copies,
    cleanup_tracked_prs,
)
from jj_stack.commands.github_run import GithubRun, ObservedTrunk
from jj_stack.commands.submit.render import print_selected_line
from jj_stack.commands.sync_apply import apply_pr_finishes, apply_selected_convergence
from jj_stack.concurrency import wait_for_read_tasks
from jj_stack.errors import (
    CliError,
    UsageError,
    error_hint,
    error_message,
    resolve_exit_code,
)
from jj_stack.formatting import format_pr_label
from jj_stack.github.client import GithubClientError
from jj_stack.github.error_messages import require_github_target
from jj_stack.github.resolution import resolve_github_target
from jj_stack.identifiers import ChangeId, CommitId, is_change_id_prefix, short_change_id
from jj_stack.jj.client import quote_revset_symbol
from jj_stack.stack.change_state import UNOBSERVED
from jj_stack.stack.convergence import (
    CheckedOutMergedChangeError,
    build_selected_convergence_plan,
)
from jj_stack.stack.convergence_models import SelectedConvergencePlan
from jj_stack.stack.convergence_observation import (
    complete_sync_observation,
    queued_pr_numbers,
)
from jj_stack.stack.global_convergence import (
    build_global_convergence_plan,
    observe_global_sync,
)
from jj_stack.stack.pr_facts import (
    classify_observed_commit_ancestries,
    observe_github_stacks,
    observe_prs,
)
from jj_stack.stack.pr_rewrites import find_head_rewrites
from jj_stack.stack.preparation import (
    PreparedLocalStack,
    prepare_local_stack,
)
from jj_stack.stack.selection import SelectionInputs, resolve_linked_change_for_pr
from jj_stack.stack.trunk import observe_trunk_branch
from jj_stack.state.operation_lock import operation_lock
from jj_stack.ui import Message

HELP = "Update a local stack after GitHub merges or rebases it"


def sync(
    *,
    global_options: GlobalOptions,
    all_: bool,
    dry_run: bool,
    pr: str | None,
    revset: str | None,
) -> int:
    if sum((all_, pr is not None, revset is not None)) > 1:
        raise UsageError("Use only one of sync --all, --pull-request, or a revset.")
    context = bootstrap_context(global_options)
    with operation_lock(
        context.state_store,
        command="sync --all" if all_ else "sync",
        mutating=not dry_run,
    ):
        if not dry_run:
            context.jj_client.clear_pr_branch_temp_artifacts()
        return asyncio.run(
            _sync_async(context=context, all_=all_, dry_run=dry_run, pr=pr, revset=revset)
        )


async def _sync_async(
    *,
    context: CommandContext,
    all_: bool,
    dry_run: bool,
    pr: str | None,
    revset: str | None,
) -> int:
    target = require_github_target(resolve_github_target(context.jj_client.list_git_remotes()))
    async with context.open_github_client(repo=target.repo) as github:
        run = GithubRun(context=context, dry_run=dry_run, github=github, target=target)
        if all_:
            return await _run_all_convergence(run)
        inputs = SelectionInputs(context)
        containing_change_id = None
        if pr is not None:
            containing_change_id, note = resolve_linked_change_for_pr(
                inputs=inputs, pr_reference=pr, revset=None
            )
            console.note(note)
        try:
            prepared = _prepare_selected_stack(
                inputs=inputs,
                containing_change_id=containing_change_id,
                fetch_remote_state=True,
                revset=revset,
            )
        except CliError:
            gone = _tracked_change_without_local_copy(inputs, containing_change_id or revset)
            if gone is None:
                raise
        else:
            return await converge_prepared_stack(
                run, prepared=prepared, print_selected=revset is None
            )
        return await cleanup_stack_without_local_copies(run, change_id=gone)


def _tracked_change_without_local_copy(
    inputs: SelectionInputs, selector: str | None
) -> ChangeId | None:
    """The one tracked change a change-ID selector names, when jj shows no commit for it."""

    if selector is None or not is_change_id_prefix(selector):
        return None
    matches = [change_id for change_id in inputs.state.prs if change_id.startswith(selector)]
    if len(matches) != 1:
        return None
    copies = inputs.jj_client.query_commits_by_change_ids(matches)[matches[0]]
    return None if copies else matches[0]


async def _run_all_convergence(run: GithubRun) -> int:
    jj_client = run.context.jj_client
    with console.spinner(description="Fetching trunk") as progress:
        jj_client.fetch_remote(remote=run.target.remote.name)
        progress.update("Comparing pull requests with trunk")
        trunk = jj_client.resolve_commit("trunk()")
    exit_code, observed_trunk, change_ids = await _run_global_plan(run, trunk.commit_id)
    run = replace(run, trunk=observed_trunk)
    for change_id in change_ids:
        console.output(t"Syncing local stack {ui.change_id(change_id)}:")
        try:
            stack_exit_code = await converge_selected_stack(run, revset=change_id)
        except CliError as error:
            console.error(
                t"Could not sync local stack {ui.change_id(change_id)}: {error_message(error)}"
            )
            if hint := error_hint(error):
                console.stderr_output(
                    (ui.semantic_text("Hint: ", "hint", "heading"), hint),
                    soft_wrap=True,
                )
            if exit_code == 0:
                exit_code = resolve_exit_code(error)
        else:
            if exit_code == 0:
                exit_code = stack_exit_code
    return exit_code


async def _run_global_plan(
    run: GithubRun, trunk_commit_id: CommitId
) -> tuple[int, ObservedTrunk | None, tuple[ChangeId, ...]]:
    with console.spinner(description="Inspecting tracked pull requests"):
        try:
            facts = await observe_global_sync(
                context=run.context,
                github=run.github,
                remote=run.target.remote,
                trunk_commit_id=trunk_commit_id,
            )
        except GithubClientError as error:
            raise CliError("Could not inspect pull requests") from error
        plan = build_global_convergence_plan(facts=facts)
    for change_id, candidate, reason in plan.blocked:
        pr_label = format_pr_label(candidate.pr_identity.pr_number, repo=facts.pr_facts.repo)
        console.warning(
            t"Did not sync or clean up {pr_label} for {ui.change_id(change_id)}: {reason}."
        )
    observed_trunk = None
    if plan.finishes or plan.sync_change_ids:
        github_repo = facts.pr_facts.github_repo
        branch, _targets = observe_trunk_branch(
            jj_client=run.context.jj_client,
            github_repo_state=github_repo,
            remote=run.target.remote,
            trunk_commit_id=trunk_commit_id,
        )
        observed_trunk = ObservedTrunk(github_repo=github_repo, branch=branch)
        run = replace(run, trunk=observed_trunk)
    results = await apply_pr_finishes(run, plan.finishes)
    cleanup_blocked = await cleanup_tracked_prs(
        run,
        change_ids=tuple(result.change_id for result in results if result.outcome != "skipped"),
        planned_detached_dependents=frozenset(
            result.candidate.pr_identity.pr_number for result in results
        ),
    )
    blocked = (
        bool(plan.blocked)
        or any(result.outcome == "skipped" for result in results)
        or cleanup_blocked
    )
    return 1 if blocked else 0, observed_trunk, plan.sync_change_ids


async def converge_selected_stack(run: GithubRun, *, revset: str) -> int:
    prepared = _prepare_selected_stack(
        inputs=SelectionInputs(run.context),
        containing_change_id=None,
        fetch_remote_state=False,
        revset=revset,
    )
    return await converge_prepared_stack(run, prepared=prepared)


def _prepare_selected_stack(
    *,
    inputs: SelectionInputs,
    containing_change_id: str | None,
    fetch_remote_state: bool,
    revset: str | None,
) -> PreparedLocalStack:
    with console.spinner(description="Inspecting local stack"):
        return prepare_local_stack(
            containing_change_id=containing_change_id,
            inputs=inputs,
            fetch_remote_state=fetch_remote_state,
            revset=revset,
        )


async def converge_prepared_stack(
    run: GithubRun,
    *,
    prepared: PreparedLocalStack,
    print_selected: bool = False,
) -> int:
    if print_selected and prepared.stack.changes:
        head = prepared.stack.head
        print_selected_line(head.change_id, head.subject)
    try:
        return await _run_selected_convergence(run, prepared=prepared)
    except CheckedOutMergedChangeError as error:
        raise CliError(
            error.message,
            hint=_checked_out_workspace_hint(
                workspaces=error.workspaces,
                context=run.context,
                head_change_id=prepared.stack.head.change_id,
            ),
        ) from error


async def _run_selected_convergence(run: GithubRun, *, prepared: PreparedLocalStack) -> int:
    context = run.context
    github = run.github
    remote = run.target.remote
    selected = prepared.stack.changes
    if not selected:
        console.output("Nothing to sync: the selected change is already on trunk.")
        return 0
    complete = False
    with console.spinner(description="Inspecting pull requests") as progress:
        prs_task = asyncio.create_task(
            observe_prs(
                branch_reads="none",
                change_ids=tuple(change.change_id for change in selected),
                context=context,
                github_client=github,
                github_repo_snapshot=None if run.trunk is None else run.trunk.github_repo,
                remote_name=remote.name,
                state=prepared.state,
            )
        )
        stacks_task = asyncio.create_task(observe_github_stacks(github=github))
        await wait_for_read_tasks(prs_task, stacks_task)
        observation = prs_task.result()
        observed_stacks = stacks_task.result()
        queued = queued_pr_numbers(observation, selected)
        if not queued:
            progress.update("Checking PR branches")
            observation, complete = await complete_sync_observation(
                context=context,
                github=github,
                initial=observation,
                remote_name=remote.name,
                selected=selected,
                stacks=observed_stacks,
                state=prepared.state,
            )
    if queued:
        labels = ui.join(
            lambda number: format_pr_label(number, repo=observation.repo),
            queued,
        )
        console.output(
            t"Stack unchanged because the merge queue still contains {labels}. Run "
            t"{ui.cmd('jj-stack sync')} again after GitHub finishes."
        )
        return 0
    if not complete:
        console.output("No completed merges or GitHub stack rebases to sync.")
        return 0
    with console.spinner(description="Planning local sync"):
        trunk = run.trunk
        if trunk is None:
            branch, _trunk_targets = observe_trunk_branch(
                jj_client=context.jj_client,
                github_repo_state=observation.github_repo,
                remote=remote,
                trunk_commit_id=prepared.stack.trunk.commit_id,
            )
            trunk = ObservedTrunk(github_repo=observation.github_repo, branch=branch)
        ancestries = classify_observed_commit_ancestries(
            context=context,
            observation=observation,
            trunk_commit_id=prepared.stack.trunk.commit_id,
        )
        selected_by_id = {change.change_id: change for change in selected}
        rewrite_parents = await find_head_rewrites(
            context.jj_client,
            github,
            remote=remote.name,
            trunk_branch=trunk.branch,
            # Merged members of the GitHub stack count too, whether or not a local copy remains.
            changes=tuple(
                replace(item, selected=selected_by_id.get(change_id))
                for change_id, item in observation.prs.items()
            ),
        )
        observation = replace(
            observation,
            prs={
                change_id: replace(
                    item, rewrite_parent=rewrite_parents.get(change_id, UNOBSERVED)
                )
                for change_id, item in observation.prs.items()
            },
        )
        plan = build_selected_convergence_plan(
            ancestries=ancestries,
            github_stacks=observed_stacks,
            # Moving a child with `jj rebase -r` would leave its own children behind.
            head_children=context.jj_client.query_commits(
                f"children({quote_revset_symbol(selected[-1].commit_id)}) & visible_heads()"
            ),
            observation=observation,
            prepared=prepared,
        )
    _render_selected_plan(dry_run=run.dry_run, plan=plan)
    return await apply_selected_convergence(
        run,
        plan=plan,
        github_stacks=observed_stacks,
        trunk=trunk,
        trunk_commit_id=prepared.stack.trunk.commit_id,
    )


def _render_selected_plan(*, dry_run: bool, plan: SelectedConvergencePlan) -> None:
    if not plan.on_trunk:
        if plan.publish:
            action = "Would replace" if dry_run else "Replacing"
            console.output(
                f"{action} pull request heads that have the same contents as your submitted "
                "changes."
            )
        else:
            console.output("No completed merges to apply to this stack.")
        return
    status = "Would remove" if dry_run else "Removing"
    console.output(
        t"{status} merged changes from the bottom of the stack: "
        t"{ui.join(lambda item: ui.change_id(item.change_id), plan.on_trunk)}"
    )


def _checked_out_workspace_hint(
    *, workspaces: tuple[str, ...], context: CommandContext, head_change_id: ChangeId
) -> Message:
    known = {workspace.name: workspace for workspace in context.jj_client.list_workspaces()}
    hint: list[Message] = ["Move each workspace off the merged change:\n"]
    disposable: list[tuple[str, str]] = []
    shell = " (PowerShell)" if sys.platform == "win32" else ""
    for name in workspaces:
        workspace = known.get(name)
        # jj keeps reporting a recorded root after its directory is deleted.
        if workspace is None or workspace.root is None or not workspace.root.is_dir():
            forget_command = _workspace_forget_command(name=name, platform=sys.platform)
            hint.append(
                t"jj-stack cannot find a directory for {ui.code(name)}. If the workspace was "
                t"deleted, forget it:\n  {ui.cmd(forget_command)}\n"
                t"If it still exists elsewhere, run {ui.cmd("jj new 'trunk()'")} from its "
                t"directory.\n"
            )
            continue
        root = str(workspace.root)
        hint.append(
            t"For {ui.code(name)} at {ui.code(root)}{shell}:\n  "
            t"{ui.cmd(_workspace_move_command(root=root, platform=sys.platform))}\n"
        )
        # The workspace that holds the repo store cannot be trashed without losing every
        # workspace's history.
        if not (workspace.root / ".jj" / "repo").is_dir():
            disposable.append((name, root))
    if disposable:
        hint.append(
            "Alternatively, forget and move to the trash any workspace that is no longer "
            "needed:\n"
        )
        for name, root in disposable:
            command = _workspace_disposal_command(name=name, root=root, platform=sys.platform)
            hint.append(t"For {ui.code(name)}{shell}:\n  {ui.cmd(command)}\n")
    hint.append(t"Then run {ui.cmd(f'jj-stack sync {short_change_id(head_change_id)}')}.")
    return tuple(hint)


def _workspace_move_command(*, root: str, platform: str) -> str:
    if platform == "win32":
        return (
            f"Push-Location -LiteralPath {_powershell_quote(root)}; try {{ "
            "jj new 'trunk()' } finally { Pop-Location }"
        )
    return f"(cd {shlex.quote(root)} && jj new {shlex.quote('trunk()')})"


def _workspace_disposal_command(*, name: str, root: str, platform: str) -> str:
    forget_command = _workspace_forget_command(name=name, platform=platform)
    if platform == "win32":
        quoted = _powershell_quote(root)
        return (
            f"{forget_command}; if ($LASTEXITCODE -eq 0) {{ "
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory("
            f"{quoted}, [Microsoft.VisualBasic.FileIO.UIOption]::OnlyErrorDialogs, "
            "[Microsoft.VisualBasic.FileIO.RecycleOption]::SendToRecycleBin) }"
        )
    trash_command = "trash" if platform == "darwin" else "gio trash"
    return f"({forget_command} && {trash_command} {shlex.quote(root)})"


def _workspace_forget_command(*, name: str, platform: str) -> str:
    quoted_name = _powershell_quote(name) if platform == "win32" else shlex.quote(name)
    return f"jj workspace forget -- {quoted_name}"


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
