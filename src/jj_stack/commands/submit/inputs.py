"""Load local submit state and run preflight checks before any GitHub mutation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import jj_stack.ui as ui
from jj_stack.bootstrap import CommandContext
from jj_stack.errors import CliError, ConflictedStackError, UsageError
from jj_stack.formatting import format_pr_label
from jj_stack.identifiers import ChangeId, is_full_change_id, short_change_id
from jj_stack.jj.client import JjClient, change_ids_revset
from jj_stack.models.github import GithubPR, GithubStackPR
from jj_stack.models.stack import LocalCommit, LocalStack
from jj_stack.models.tracking import TrackingState
from jj_stack.stack.observation import observe_change_copies
from jj_stack.stack.selected import (
    require_linear_changes,
    require_submittable_changes,
    select_stack_path,
)

from .descriptions import preserve_external_pr_text, resolve_generated_descriptions
from .github_stack import GithubStackPRSnapshot, github_stack_pr_snapshot
from .models import (
    ExplicitBase,
    GeneratedDescription,
    PreparedSubmitChange,
    SubmitOptions,
    SubmitSelection,
)


def select_submit_inputs(
    *,
    context: CommandContext,
    options: SubmitOptions,
    state: TrackingState,
    base_pr: GithubPR | None = None,
) -> SubmitSelection:
    """Load local submit state before any GitHub mutation begins."""

    client = context.jj_client
    path = select_stack_path(
        jj_client=client,
        revset=options.revset,
        state=state,
        inspection_mode=options.base_revset is not None,
    )
    stack = _select_submit_stack(
        base_revset=options.base_revset,
        jj_client=client,
        stack=path.stack,
        state=state,
        base_pr=base_pr,
    )
    explicit_base: ExplicitBase | GithubPR | None = base_pr
    if options.base_revset is not None and base_pr is None:
        base = stack.base_parent
        short_base = short_change_id(base.change_id)
        short_head = short_change_id(stack.head.change_id)
        if base.commit_id == stack.trunk.commit_id:
            raise CliError(
                t"Base {ui.revset(options.base_revset)} is the trunk commit, which submit "
                t"already uses as the base of the whole stack.",
                hint=t"Run {ui.cmd(f'jj-stack submit {short_head}')} without {ui.cmd('--base')}.",
            )
        retry = ui.cmd(f"jj-stack submit --base {short_base} {short_head}")
        tracked_base = state.prs.get(base.change_id)
        if tracked_base is None:
            with_pr = ui.cmd(f"jj-stack submit --base {short_base} --base-pr <pr> {short_head}")
            raise CliError(
                t"Base {ui.change_id(base.change_id)} has no submitted PR.",
                hint=t"If the parent already has a PR, run {with_pr} with its PR number. "
                t"Otherwise inspect it with {ui.cmd(f'jj-stack view {short_base}')}, submit "
                t"the stack that contains it, then run {retry}.",
            )
        if tracked_base.submitted_baseline.commit_id != base.commit_id:
            raise CliError(
                t"Base {ui.change_id(base.change_id)} has changed since its last submit.",
                hint=t"Inspect the parent with {ui.cmd(f'jj-stack view {short_base}')}, "
                t"submit the stack that contains it again, then run {retry}.",
            )
        explicit_base = ExplicitBase(change=base, tracked=tracked_base)
    if options.edit and options.describe_with is not None:
        raise UsageError(
            t"{ui.cmd('--describe-with')} cannot be combined with {ui.cmd('--edit')} or "
            t"{ui.cmd('--resume-edit')}."
        )
    preflight_publication_stack(client, stack)
    return SubmitSelection(
        stack=stack,
        is_maximal_path=path.is_maximal,
        explicit_base=explicit_base,
    )


@dataclass(frozen=True, slots=True)
class DescriptionSources:
    """Text and local history used to distinguish GitHub edits from generated PR text."""

    template: str
    generated: dict[ChangeId, GeneratedDescription]
    stack_description: GeneratedDescription | None
    recorded: dict[ChangeId, frozenset[str]]

    def for_changes(
        self, changes: tuple[PreparedSubmitChange, ...]
    ) -> dict[ChangeId, GeneratedDescription]:
        return preserve_external_pr_text(
            descriptions=self.generated,
            prs={item.change.change_id: item.pr for item in changes},
            submitted_descriptions=self.recorded,
            template=self.template,
        )


def prepare_descriptions(
    *,
    client: JjClient,
    template: str,
    stack: LocalStack,
    state: TrackingState,
    descriptions: Sequence[str] = (),
    describe_with: str | None = None,
) -> DescriptionSources:
    generated, overview = resolve_generated_descriptions(
        descriptions=descriptions,
        describe_with=describe_with,
        jj_client=client,
        selected_revset=stack.selected_revset,
        changes=stack.changes,
        template=template,
    )
    submitted = {
        change.change_id: state.prs[change.change_id].submitted_baseline.commit_id
        for change in stack.changes
        if change.change_id in state.prs
    }
    if not submitted:
        return DescriptionSources(template, generated, overview, {})

    versions = client.change_versions(
        (*submitted.values(), *(change.commit_id for change in stack.changes))
    )
    held = {version.commit_id for version in versions}
    # A baseline absent from the local repo gives us no evidence of external edits.
    recorded: dict[ChangeId, set[str]] = {
        change_id: set() for change_id, commit_id in submitted.items() if commit_id in held
    }
    for version in versions:
        if version.change_id in recorded:
            recorded[version.change_id].add(version.description)
    return DescriptionSources(
        template, generated, overview, {key: frozenset(texts) for key, texts in recorded.items()}
    )


def preflight_publication_stack(client: JjClient, stack: LocalStack) -> None:
    require_linear_changes(stack.changes)
    require_submittable_changes(stack.changes)
    preflight_conflicted_changes(stack.changes)
    preflight_private_commits(client, stack.changes)


def sign_unsubmitted_commits(client: JjClient, *, revset: str, state: TrackingState) -> None:
    """Apply `revsets.git-sign-on-push` to commits in `revset` that are not already submitted."""

    client.sign_before_push(
        revset,
        pushed=tuple(tracked.submitted_baseline.commit_id for tracked in state.prs.values()),
    )


def sign_selected_stack(
    client: JjClient, *, revset: str | None, base_revset: str | None, state: TrackingState
) -> None:
    """Apply `revsets.git-sign-on-push` to the stack below a submit selection.

    Call this before reading the stack, so that the stack you read has the signed commits.
    """

    if revset is None:
        head = "@"
    elif is_full_change_id(revset):
        head = change_ids_revset((ChangeId(revset),))
    else:
        head = revset
    selected = f"::({head}) ~ ::trunk() ~ empty()"
    if base_revset is not None:
        selected += f" ~ ::({base_revset})"
    sign_unsubmitted_commits(client, revset=selected, state=state)


def confirm_orphaned_pr_snapshots(
    *,
    candidates: tuple[GithubStackPR, ...],
    jj_client: JjClient,
    state: TrackingState,
) -> frozenset[GithubStackPRSnapshot]:
    """Check saved PRs whose local changes have no visible copy outside trunk."""

    candidate_snapshots = {github_stack_pr_snapshot(candidate) for candidate in candidates}
    change_ids_by_snapshot: dict[GithubStackPRSnapshot, list[ChangeId]] = {}
    for change_id, tracked in sorted(state.prs.items()):
        # Do not add repository identity to this match. jj-stack operates on one configured
        # repository, and these candidates were observed through its GitHub client. PR number,
        # branch, and submitted commit are the values this check must compare.
        snapshot = (
            tracked.pr_identity.pr_number,
            tracked.pr_identity.head_ref,
            tracked.submitted_baseline.commit_id,
        )
        if snapshot in candidate_snapshots:
            change_ids_by_snapshot.setdefault(snapshot, []).append(change_id)
    if not change_ids_by_snapshot:
        return frozenset()

    change_ids = tuple(
        change_id
        for matching_change_ids in change_ids_by_snapshot.values()
        for change_id in matching_change_ids
    )
    off_trunk_copies = observe_change_copies(
        jj_client=jj_client, state=state, change_ids=change_ids
    ).copies(change_ids, off_trunk=True)
    return frozenset(
        snapshot
        for snapshot, matching_change_ids in change_ids_by_snapshot.items()
        if all(not off_trunk_copies[change_id] for change_id in matching_change_ids)
    )


def _select_submit_stack(
    *,
    base_revset: str | None,
    jj_client: JjClient,
    stack: LocalStack,
    state: TrackingState,
    base_pr: GithubPR | None,
) -> LocalStack:
    """Select the ordinary path, optionally excluding one explicit submitted ancestor."""

    if base_revset is None:
        return stack
    base_label = ui.revset(base_revset)
    base = select_stack_path(
        jj_client=jj_client,
        revset=base_revset,
        state=state,
        inspection_mode=True,
    ).stack.head
    if base_pr is not None and base.commit_id != base_pr.head.sha:
        raise CliError(
            t"Parent {format_pr_label(base_pr.number, url=base_pr.html_url)} no longer "
            t"matches local base {ui.change_id(base.change_id)}. jj-stack left it untouched.",
            hint=t"Fetch the parent branch with {ui.cmd('jj git fetch')}, rebase only your "
            t"child changes onto its current head, then retry with {ui.cmd('--base')} naming "
            t"that new local parent.",
        )
    if base.commit_id == stack.base_parent.commit_id:
        base_index = -1
    else:
        base_index = next(
            (
                index
                for index, change in enumerate(stack.changes)
                if change.commit_id == base.commit_id
            ),
            None,
        )
    if base_index is None:
        raise CliError(
            t"Base {base_label} is not an ancestor of the selected head within its stack.",
            hint=t"Choose the submitted parent immediately below the changes to submit.",
        )
    changes = stack.changes[base_index + 1 :]
    if not changes:
        raise CliError(
            t"Base {base_label} is the selected head, so there are no child changes to submit."
        )
    return stack.model_copy(
        update={
            "base_parent": base,
            "changes": changes,
            "selected_revset": f"{base.commit_id}..{stack.head.commit_id}",
        }
    )


def preflight_private_commits(
    client: JjClient,
    changes: tuple[LocalCommit, ...],
) -> None:
    private = client.find_private_commits(changes)
    if not private:
        return
    subjects = ui.join(
        lambda change: t"{ui.change_id(change.change_id)} ({change.subject})",
        private,
    )
    raise CliError(
        t"Stack contains changes blocked by {ui.code('git.private-commits')}: {subjects}.",
        hint="Remove these changes from the stack before submitting.",
    )


def preflight_conflicted_changes(changes: tuple[LocalCommit, ...]) -> None:
    conflicted = tuple(change for change in changes if change.conflict)
    if not conflicted:
        return
    subjects = ui.join(
        lambda change: t"{ui.change_id(change.change_id)} ({change.subject})",
        conflicted,
    )
    raise ConflictedStackError(
        t"Stack contains changes with unresolved conflicts: {subjects}. "
        t"Resolve these changes before submitting."
    )
