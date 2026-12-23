"""Shared data structures for the submit command."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple

from jj_stack.commands.github_run import ObservedTrunk
from jj_stack.identifiers import ChangeId, CommitId
from jj_stack.models.github import GithubPR, GithubStack
from jj_stack.models.stack import LocalCommit, LocalStack
from jj_stack.models.tracking import TrackedPR, TrackingState

PRAction = Literal["created", "unchanged", "updated"]
PRDraftAction = Literal["draft", "ready"]
SubmitDraftMode = Literal["default", "draft", "draft_all", "open"]
RemoteBranchAction = Literal["pushed", "up to date"]


@dataclass(frozen=True, slots=True)
class SubmitOptions:
    """Parsed submit options after CLI normalization."""

    base_revset: str | None
    base_pull_request: str | None
    descriptions: Sequence[str]
    describe_with: str | None
    draft_mode: SubmitDraftMode
    dry_run: bool
    edit: bool | Path
    labels: list[str] | None
    re_request: bool
    reviewers: list[str] | None
    revset: str | None
    team_reviewers: list[str] | None


@dataclass(frozen=True, slots=True)
class PreparedSubmitChange:
    """PR branch state gathered before remote and GitHub mutation."""

    branch: str
    expected_remote_target: CommitId | None
    change: LocalCommit
    # The saved pull request GitHub reports, or None when submit creates one.
    pr: GithubPR | None

    @property
    def remote_action(self) -> RemoteBranchAction:
        return "up to date" if self.expected_remote_target == self.change.commit_id else "pushed"


@dataclass(frozen=True, slots=True)
class GeneratedDescription:
    """Resolved text and the fields explicitly supplied for this submit."""

    body: str
    title: str
    explicit_fields: frozenset[Literal["body", "title"]] = frozenset()


class PRContentUpdates(NamedTuple):
    """Planned base, body, and title for an existing pull request; None means unchanged."""

    base: str | None
    body: str | None
    title: str | None


class PRMetadataAction(NamedTuple):
    """One planned additive metadata write for a pull request."""

    labels: list[str]
    reviewers: list[str]
    team_reviewers: list[str]


@dataclass(frozen=True, slots=True)
class PRSyncPlan:
    """Complete desired state for one pull request."""

    base_branch: str
    draft: bool
    generated_description: GeneratedDescription
    metadata: PRMetadataAction | None
    prepared: PreparedSubmitChange

    @property
    def action(self) -> PRAction:
        if self.prepared.pr is None:
            return "created"
        if any(update is not None for update in self.content_updates) or self.draft_action:
            return "updated"
        return "unchanged"

    @property
    def content_updates(self) -> PRContentUpdates:
        pr = self.prepared.pr
        if pr is None:
            return PRContentUpdates(base=None, body=None, title=None)
        return PRContentUpdates(
            base=self.base_branch if pr.base.ref != self.base_branch else None,
            body=(
                self.generated_description.body
                if (pr.body or "") != self.generated_description.body
                else None
            ),
            title=(
                self.generated_description.title
                if pr.title != self.generated_description.title
                else None
            ),
        )

    @property
    def draft_action(self) -> PRDraftAction | None:
        pr = self.prepared.pr
        if pr is None or pr.state != "open":
            return None
        if pr.is_draft == self.draft:
            return None
        return "draft" if self.draft else "ready"


@dataclass(frozen=True, slots=True)
class ExplicitBase:
    """The submitted parent `--base` names."""

    change: LocalCommit
    tracked: TrackedPR

    @property
    def branch(self) -> str:
        return self.tracked.pr_identity.head_ref


@dataclass(frozen=True, slots=True)
class SubmitSelection:
    """The selected local stack and its optional parent PR."""

    explicit_base: ExplicitBase | GithubPR | None
    is_maximal_path: bool
    stack: LocalStack


@dataclass(frozen=True, slots=True)
class PublicationInputs:
    """Publication inputs prepared before GitHub mutations begin."""

    stack: LocalStack
    is_maximal_path: bool
    state: TrackingState
    trunk: ObservedTrunk
    observed_stacks: tuple[GithubStack, ...]
    known_targets: dict[str, CommitId]
    bottom_base_branch: str
    prepared_changes: tuple[PreparedSubmitChange, ...]
    drafts: dict[ChangeId, bool]
    descriptions: dict[ChangeId, GeneratedDescription]
    stack_description: GeneratedDescription | None
