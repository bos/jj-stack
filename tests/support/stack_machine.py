"""Generated client commands and external GitHub events against real jj repositories."""

from __future__ import annotations

import functools
import io
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import asdict
from hashlib import sha1
from pathlib import Path
from tempfile import TemporaryDirectory
from types import FunctionType
from typing import Any, Literal, get_args

import pytest
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule as hypothesis_rule,
)

import jj_stack.cli as cli_module
import jj_stack.commands.merge.wait as wait_module
from jj_stack.commands.submit.default_pr_text import default_pr_body
from jj_stack.errors import CliError, DriftError, UnsupportedStackError
from jj_stack.identifiers import ChangeId
from jj_stack.jj.client import JjClient, change_ids_revset
from jj_stack.models.tracking import PRIdentity, SubmittedBaseline, TrackedPR
from jj_stack.state.store import TrackingStore
from tests.integration.submit_command_helpers import configure_submit_environment, run_main

from .fake_github import FakeGithubPR, FakeStackMergeOperation, _complete_stack_merge
from .integration_helpers import (
    commit_file,
    init_fake_github_repo,
    init_fake_github_repo_with_submitted_stack,
    remote_refs,
    run_command,
    selected_stack,
    update_remote_ref,
    write_file,
)
from .stack_edit_scenarios import (
    StackEditOperation,
    StackEditOperationKind,
    apply_stack_edit,
    move_after_candidates,
    move_before_candidates,
)
from .submit_faults import install_submit_fault

Drift = Literal[
    "closed_pr",
    "reopened_pr",
    "remote_branch_deleted",
    "foreign_branch_fetched",
    "pr_base_retargeted",
    "pr_draft_toggled",
    "trunk_advanced",
]
MergeMethod = Literal["squash", "rebase"]
# States the harness exists to reach; the reach report lists them with the rules.
STATES = ("state:merge_while_local_differs", "state:merge_from_github_rewrite")
RULE_NAMES: set[str] = set(STATES)


def rule(**strategies: Any) -> Callable[[FunctionType], Callable[..., Any]]:
    """Hypothesis's rule, also recording which rules an example fired."""

    def decorate(action: FunctionType) -> Callable[..., Any]:
        RULE_NAMES.add(action.__name__)

        @functools.wraps(action)
        def recorded(self: StackMachine, *args: object, **kwargs: object) -> None:
            self.fired.add(action.__name__)
            action(self, *args, **kwargs)

        return hypothesis_rule(**strategies)(recorded)

    return decorate


def subject(label: str) -> str:
    return f"feature {int(label[1:])}"


def filename(label: str) -> str:
    return f"feature-{int(label[1:])}.txt"


def pr_state(pr: FakeGithubPR) -> dict[str, object]:
    return {key: value for key, value in asdict(pr).items() if key != "head_sha"}


def blob(contents: str) -> str:
    data = contents.encode()
    return sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def tree_changes(diff: str) -> dict[str, tuple[str, str]]:
    """Map each file a `git diff-tree -r` listing changes to its status and new blob."""

    return {
        name: (entry.split()[4], entry.split()[3])
        for line in diff.splitlines()
        for entry, name in (line.split("\t"),)
    }


def tree_entries(output: str) -> dict[str, str]:
    return {
        name: entry.split()[2]
        for line in output.splitlines()
        for entry, name in (line.split("\t"),)
    }


class StackMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.resources = ExitStack()
        self.root = Path(self.resources.enter_context(TemporaryDirectory(prefix="jj-property-")))
        self.patch = self.resources.enter_context(pytest.MonkeyPatch.context())
        self.paths: list[tuple[str, ...]] = []
        self.ids: dict[str, ChangeId] = {}
        self.submitted: dict[str, TrackedPR] = {}
        self.dirty: set[str] = set()
        self.foreign: set[str] = set()
        self.conflicts: set[str] = set()
        self.contents: dict[str, dict[str, str]] = {}
        self.rebased: set[str] = set()
        self.verified: dict[str, object] = {}
        self.fired: set[str] = set()
        self.disturbances = 0
        self.pr_count = 0
        self.last_error: CliError | None = None
        config = self.root / "jj-config.toml"
        config.write_text('[revset-aliases]\n"trunk()" = "main"\n')
        self.patch.setenv("JJ_CONFIG", str(config))
        self.patch.setenv("JJ_USER", "Test User")
        self.patch.setenv("JJ_EMAIL", "test@example.com")

    @initialize(
        size=st.integers(1, 4),
        submitted=st.booleans(),
        queue=st.booleans(),
        merged=st.booleans(),
    )
    def start(
        self, size: int, submitted: bool, queue: bool = False, merged: bool = False
    ) -> None:
        if submitted:
            self.repo, self.fake = init_fake_github_repo_with_submitted_stack(
                self.root, size=size
            )
        else:
            self.repo, self.fake = init_fake_github_repo(self.root)
        self.config = configure_submit_environment(
            self.patch,
            self.root,
            self.fake,
            extra_config_lines=[
                'labels = ["needs-review"]',
                'reviewers = ["alice"]',
                'team_reviewers = ["platform"]',
            ],
        )
        self.fake.allow_rebase_merge = True
        self.fake.merge_queue_enabled = queue
        self.patch.setattr(wait_module, "_QUEUE_POLL_INTERVAL_SECONDS", 0)
        self.jj = JjClient(self.repo)
        self.jj.ensure_pr_branch_fetch_isolation(remote="origin")
        self.trunk = self.trunk_files()
        self.store = TrackingStore.for_repo(self.repo)
        self.patch.setattr(cli_module, "_print_cli_error", self.record_error)
        if submitted:
            changes = selected_stack(self.repo).changes
            path = tuple(f"c{index}" for index in range(1, size + 1))
            self.ids = dict(zip(path, (change.change_id for change in changes), strict=True))
            self.paths.append(path)
            self.contents = {label: {filename(label): subject(label) + "\n"} for label in path}
            state = self.store.load()
            self.submitted = {label: state.prs[cid] for label, cid in self.ids.items()}
            self.pr_count = size
            self.approve(path)
            # Every recovery rule needs a merged PR first; let some sequences begin there.
            if merged and not queue:
                self.merge_on_server(path[0], "squash")
        else:
            self.new_stack(size)

    def teardown(self) -> None:
        self.resources.close()

    def record_error(self, error: CliError) -> None:
        self.last_error = error

    def cli(self, *args: str) -> tuple[int, str]:
        self.last_error = None
        reviews = deepcopy(self.fake.pr_reviews)
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = run_main(self.repo, self.config, *args)
        assert self.fake.pr_reviews == reviews
        return code, output.getvalue()

    def ok(self, *args: str) -> str:
        code, output = self.cli(*args)
        assert code == 0, (args, code, self.last_error, output)
        return output

    def new_stack(self, size: int) -> None:
        run_command(["jj", "new", "main"], self.repo)
        labels = []
        for _ in range(size):
            label = f"c{len(self.ids) + 1}"
            commit_file(self.repo, subject(label), filename(label))
            self.ids[label] = selected_stack(self.repo).head.change_id
            self.contents[label] = {filename(label): subject(label) + "\n"}
            labels.append(label)
        self.paths.append(tuple(labels))
        self.dirty.update(labels)

    def approve(self, labels: tuple[str, ...]) -> None:
        for label in labels:
            self.fake.create_pr_review(
                pr_number=self.submitted[label].pr_identity.pr_number,
                reviewer_login=label,
                state="APPROVED",
            )

    def published(self, path: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(label for label in path if label in self.submitted)

    def merged(self, path: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(label for label in self.published(path) if self.pr(label).merged_at)

    def queued(self, path: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            label for label in self.published(path) if self.fake.is_queued(self.pr(label).number)
        )

    def dependents(self, label: str, excluding: tuple[str, ...] = ()) -> bool:
        excluded = {self.pr(item).number for item in self.published(excluding)}
        return any(
            pr.number not in excluded
            and pr.base_ref == self.pr(label).head_ref
            and pr.merged_at is None
            and self.fake.ref_target(pr.head_ref) is not None
            for pr in self.fake.prs.values()
        )

    def pr(self, label: str):
        return self.fake.prs[self.submitted[label].pr_identity.pr_number]

    def open_pr(self, label: str) -> FakeGithubPR | None:
        matches = [
            pr
            for pr in self.fake.prs.values()
            if pr.state == "open" and pr.head_ref.endswith(f"-{self.ids[label][:8]}")
        ]
        assert len(matches) <= 1, (label, matches)
        return next(iter(matches), None)

    def editable(self) -> list[int]:
        return [
            i
            for i, path in enumerate(self.paths)
            if not self.merged(path)
            and not self.foreign.intersection(path)
            and not self.conflicts.intersection(path)
            and not self.rebased.intersection(path)
        ]

    def edits(self) -> list[tuple[int, StackEditOperation]]:
        options = []
        for i, path in enumerate(self.paths):
            if (
                self.foreign.intersection(path)
                or self.conflicts.intersection(path)
                or self.rebased.intersection(path)
            ):
                continue
            merged = self.merged(path)
            for kind in get_args(StackEditOperationKind):
                if kind.startswith("insert") and len(path) >= 8:
                    continue
                if kind == "abandon" and len(path) == 1:
                    continue
                pairs = (
                    move_after_candidates(path)
                    if kind == "move_after"
                    else move_before_candidates(path)
                    if kind == "move_before"
                    else tuple(
                        (label, None)
                        for label in (
                            path[1:]
                            if kind == "squash_into_previous"
                            else path[:-1]
                            if kind == "move_to_top"
                            else path
                        )
                    )
                )
                for label, target in pairs:
                    if label in merged and not kind.startswith("insert"):
                        continue
                    if kind == "squash_into_previous" and path[path.index(label) - 1] in merged:
                        continue
                    new = f"c{len(self.ids) + 1}" if kind.startswith("insert") else None
                    operation = StackEditOperation(kind, label, new, target)
                    if kind.startswith("move"):
                        order = apply_stack_edit(path, operation).live_labels
                        if any(
                            self.contents[left].keys() & self.contents[right].keys()
                            and order.index(left) > order.index(right)
                            for position, left in enumerate(path)
                            for right in path[position + 1 :]
                        ):
                            continue
                    options.append((i, operation))
        return options

    def ready(self) -> list[int]:
        return [
            i
            for i in self.editable()
            if (published := self.published(self.paths[i]))
            and self.paths[i][: len(published)] == published
            and not self.dirty.intersection(published)
            and all(
                self.pr(label).state == "open"
                and not self.pr(label).is_draft
                and not self.fake.is_queued(self.pr(label).number)
                and self.pr(label).base_ref
                == ("main" if position == 0 else self.pr(published[position - 1]).head_ref)
                for position, label in enumerate(published)
            )
            and self.grouped(published)
            and not self.sync_conflicts(self.paths[i])
        ]

    def merge_candidates(self) -> list[tuple[int, int]]:
        """Paths and prefix sizes `jj-stack merge` takes; the changes above may differ freely.

        Merge needs only the merged changes to match their PRs exactly: the local commit and the
        PR head are the submitted commit, and the PRs are GitHub's stack prefix.
        """

        if self.fake.merge_queue_enabled:
            return [
                (i, count)
                for i in self.ready()
                for count in range(1, len(self.published(self.paths[i])) + 1)
            ]
        candidates: list[tuple[int, int]] = []
        for i, path in enumerate(self.paths):
            published = self.published(path)
            if (
                self.merged(path)
                or self.queued(path)
                or set(path) & (self.foreign | self.rebased)
                or self.github_stack_stops(path)
                # With multiple PRs, the bottom PR must start the GitHub stack. An ordinary
                # PR below a stack can merge through GitHub's UI, but not through jj-stack.
                or (
                    len(published) > 1
                    and self.fake.stack_number_for_pr(self.pr(published[0]).number) is None
                )
            ):
                continue
            for count, commit in enumerate(self.stack_commits(path), start=1):
                label = path[count - 1]
                if (
                    label not in self.submitted
                    or {commit, self.fake.ref_target(self.pr(label).head_ref)}
                    != {self.submitted[label].submitted_baseline.commit_id}
                    or self.server_merge_prefix(label) != path[:count]
                ):
                    break
                candidates.append((i, count))
        return candidates

    def github_stack_stops(self, path: tuple[str, ...]) -> bool:
        """Whether a command selecting this path stops on GitHub stack membership.

        The path may touch one GitHub stack that still has unmerged members and must include
        all of them; their local order does not matter.
        """

        selected = {self.pr(label).number for label in self.published(path)}
        overlapping = [
            members
            for members in self.fake.github_stacks.values()
            if selected.intersection(members)
        ]
        active = [
            {n for n in members if not self.fake.prs[n].merged_at} for members in overlapping
        ]
        dissolvable = [members for members in active if members & selected]
        if len(dissolvable) > 1 or (not dissolvable and len(overlapping) > 1):
            return True
        chosen = dissolvable[0] if dissolvable else active[0] if active else set()
        return bool(chosen - selected)

    def grouped(self, path: tuple[str, ...]) -> bool:
        numbers = tuple(self.pr(label).number for label in path)
        groups = [
            tuple(number for number in members if self.fake.prs[number].merged_at is None)
            for members in self.fake.github_stacks.values()
            if set(numbers).intersection(members)
        ]
        return groups == [numbers] if groups else len(numbers) < 2

    def outside(
        self, selected: tuple[str, ...], *, advancing: tuple[str, ...] = ()
    ) -> dict[str, object]:
        refs = remote_refs(self.fake.git_dir)
        state = self.store.load()
        return {
            label: (
                state.prs.get(self.ids[label]),
                None
                if label in advancing
                else (
                    refs.get(f"refs/heads/{record.pr_identity.head_ref}"),
                    pr_state(self.pr(label)),
                ),
            )
            for label, record in self.submitted.items()
            if label not in selected
        }

    def recovery_scope(self, path: tuple[str, ...]) -> tuple[str, ...]:
        selected = {self.pr(label).number for label in self.published(path)}
        members = {
            number
            for group in self.fake.github_stacks.values()
            if selected.intersection(group)
            for number in group
        }
        live = {label for path in self.paths for label in path}
        return (
            *path,
            *(
                label
                for label in self.merged(tuple(self.submitted))
                if label not in live and self.pr(label).number in members
            ),
        )

    def diagnosis(self) -> str | None:
        error: BaseException | None = self.last_error
        if isinstance(error, DriftError):
            return error.condition
        while error is not None:
            if isinstance(error, UnsupportedStackError):
                return f"unsupported_stack:{error.reason}"
            error = error.__cause__
        return None

    def submit_path(self, index: int, top: int | None = None) -> None:
        """Submit the path up to its change at `top`, by default the whole path."""

        maximal = top is None or top == len(self.paths[index]) - 1
        path = self.paths[index] if top is None else self.paths[index][: top + 1]
        head = self.ids[path[-1]]
        failures = self.submit_failures(path, maximal=maximal)
        if failures:
            before = self.snapshot()
            selected = {self.pr(label).number for label in self.published(path)}
            groups = {
                number: {
                    members,
                    tuple(
                        n for n in members if self.fake.is_queued(n) or self.fake.prs[n].merged_at
                    ),
                }
                if not self.queued(path)
                and selected.intersection(members)
                and any(self.fake.is_queued(n) for n in members)
                else {members}
                for number, members in self.fake.github_stacks.items()
            }
            code, output = self.cli("submit", head)
            assert (code, self.diagnosis()) in failures, (code, self.last_error, output)
            after = self.snapshot()
            assert after[:5] + after[6:] == before[:5] + before[6:]
            assert self.fake.github_stacks.keys() == groups.keys()
            assert all(self.fake.github_stacks[n] in members for n, members in groups.items())
            code, output = self.cli("view", head)
            assert code in {0, 2, 10}, (code, output)
            return
        outside = self.outside(path)
        fresh = set(path) - self.submitted.keys()
        numbers = set(self.fake.prs)
        self.fake.pr_events.clear()
        self.ok("submit", head)
        self.pr_count += len(fresh)
        self.accept_submit(path, prior_numbers=numbers)
        self.rebased.difference_update(path)
        assert self.outside(path) == outside
        assert all(event.kind != "state" for event in self.fake.pr_events)

    def same_patch_heads(self, path: tuple[str, ...]) -> set[str]:
        """Labels whose moved PR head makes the same change as the submitted commit.

        An interrupted submit can leave such heads with new messages. Submit replaces them when
        each is rooted on trunk or on another PR of the path, as it does GitHub's own rewrites,
        which follow GitHub's stack rather than the local order.
        """

        git = self.fake._run_backing_git

        def patch(commit: str) -> str:
            return git("patch-id", "--stable", stdin=git("diff-tree", "-p", "-U0", commit))[:40]

        trunk = self.fake.ref_target("main")
        assert trunk is not None
        heads = {
            label: (
                self.fake.ref_target(pr.head_ref),
                self.submitted[label].submitted_baseline.commit_id,
                self.jj.resolve_commit(self.ids[label]).commit_id,
            )
            for label in path
            if label in self.submitted and (pr := self.open_pr(label)) is not None
        }
        ours = {commit for commits in heads.values() for commit in commits}
        trunk_history = set(git("rev-list", "--first-parent", trunk).split())
        result: set[str] = set()
        for label, (head, submitted, local) in heads.items():
            if head is not None and head not in (submitted, local):
                parents = git("rev-list", "--parents", "-n", "1", head).split()[1:]
                rooted = parents[0] in ours or parents[0] in trunk_history
                if len(parents) == 1 and patch(head) == patch(submitted) and rooted:
                    result.add(label)
        return result

    def submit_failures(
        self, path: tuple[str, ...], *, maximal: bool = True
    ) -> set[tuple[int, str | None]]:
        if self.foreign.intersection(path):
            # A deleted branch or closed PR can stop the command before the fetched copy does.
            return {
                (2, "unsupported_stack:divergent_change"),
                (2, "unsupported_stack:immutable_commit"),
                *(
                    (1, "remote_branch_missing")
                    if self.fake.ref_target(self.pr(label).head_ref) is None
                    else (1, "pr_not_open")
                    for label in path
                    if label in self.submitted
                    and (
                        self.fake.ref_target(self.pr(label).head_ref) is None
                        or self.pr(label).state == "closed"
                    )
                ),
            }
        failures: set[tuple[int, str | None]] = set()
        if self.conflicts.intersection(path):
            failures.add((3, None))
        # Submit replaces GitHub's rebase of the stack like any submitted head.
        rebased = bool(self.rebased.intersection(path))
        replaceable = self.same_patch_heads(path)
        for label in path:
            if label in self.submitted:
                head = self.fake.ref_target(self.pr(label).head_ref)
                if head is None:
                    failures.add((1, "remote_branch_missing"))
                elif self.pr(label).state == "closed":
                    failures.add((1, "pr_not_open"))
                elif (
                    not rebased
                    and label not in replaceable
                    and head
                    not in {
                        self.submitted[label].submitted_baseline.commit_id,
                        self.jj.resolve_commit(self.ids[label]).commit_id,
                    }
                ):
                    failures.add((1, "remote_branch_moved"))
            elif self.open_pr(label) is not None:
                failures.add((1, "saved_pr_missing"))
        if self.queued(path):
            failures.add((1, None))
        if replaceable and self.merged(path):
            # Sync removes the merged changes before replacing these heads.
            failures.add((1, "remote_branch_moved"))
        selected = {self.pr(label).number for label in path if label in self.submitted}
        live = {
            self.pr(label).number for p in self.paths for label in p if label in self.submitted
        }
        for members in self.fake.github_stacks.values():
            active = {number for number in members if self.fake.prs[number].merged_at is None}
            if (
                selected & active
                and active - selected
                and (
                    selected - set(members)
                    or any(self.fake.is_queued(number) for number in active - selected)
                    # Stopping below a member that still has a local change would truncate
                    # a GitHub stack the rest of the local stack may still extend.
                    or (not maximal and (active - selected) & live)
                )
            ):
                failures.add((1, None))
        return failures

    def accept_submit(
        self, path: tuple[str, ...], *, prior_numbers: set[int] | None = None
    ) -> None:
        """Check the path's PRs; with prior_numbers, its new changes were just published."""

        state = self.store.load()
        changes = selected_stack(self.repo, self.ids[path[-1]]).changes
        assert tuple(change.change_id for change in changes) == tuple(
            self.ids[label] for label in path
        )
        refs = remote_refs(self.fake.git_dir)
        base = "main"
        for label, change in zip(path, changes, strict=True):
            if prior_numbers is None and label not in self.submitted:
                assert self.ids[label] not in state.prs
                continue
            record = state.prs[self.ids[label]]
            if label in self.submitted:
                assert record.pr_identity == self.submitted[label].pr_identity
            elif prior_numbers is not None:
                assert record.pr_identity.pr_number not in prior_numbers
            self.submitted[label] = record
            pr = self.pr(label)
            assert pr.state == "open" and pr.merged_at is None
            assert pr.head_ref == record.pr_identity.head_ref and pr.base_ref == base
            # Nothing in a sequence edits PR text on GitHub, so it always follows the change.
            assert pr.title == change.subject
            assert pr.body == default_pr_body(change.description, template="")
            assert refs[f"refs/heads/{pr.head_ref}"] == change.commit_id
            assert record.submitted_baseline.commit_id == change.commit_id
            base = pr.head_ref
        assert self.grouped(self.published(path))
        self.dirty.difference_update(self.published(path))

    def apply_edit(self, index: int, operation: StackEditOperation) -> None:
        path = self.paths[index]
        effect = apply_stack_edit(path, operation)
        label = operation.label
        revs = {item: f"change_id({self.ids[item]}) ~ immutable()" for item in path}
        rev = revs[label]
        if operation.kind in {"move_to_top", "move_after", "move_before"}:
            target = path[-1] if operation.kind == "move_to_top" else operation.target_label
            assert target is not None
            flag = "-B" if operation.kind == "move_before" else "-A"
            run_command(["jj", "rebase", "-r", rev, flag, revs[target]], self.repo)
        elif operation.kind in {"insert_after", "insert_before"}:
            new = operation.new_label
            assert new is not None
            args = (
                ["jj", "new", "-B", rev]
                if operation.kind == "insert_before"
                else ["jj", "new", rev]
            )
            run_command(args, self.repo)
            commit_file(self.repo, subject(new), filename(new))
            self.ids[new] = selected_stack(self.repo).head.change_id
            self.contents[new] = {filename(new): subject(new) + "\n"}
            if operation.kind == "insert_after" and path.index(label) + 1 < len(path):
                child = path[path.index(label) + 1]
                run_command(["jj", "rebase", "-s", revs[child], "-d", self.ids[new]], self.repo)
            self.dirty.add(new)
        elif operation.kind == "abandon":
            run_command(["jj", "abandon", rev], self.repo)
        elif operation.kind == "rewrite":
            self.write_change(
                label,
                filename(label),
                self.contents[label][filename(label)].rstrip() + " rewritten\n",
            )
            description = self.jj.resolve_commit(self.ids[label]).description.rstrip()
            run_command(
                ["jj", "describe", "-r", rev, "-m", f"{description}\n\nrewritten\n"],
                self.repo,
            )
        else:
            previous = path[path.index(label) - 1]
            self.contents[previous].update(self.contents[label])
            run_command(
                [
                    "jj",
                    "squash",
                    "--from",
                    rev,
                    "--into",
                    revs[previous],
                    "--use-destination-message",
                ],
                self.repo,
            )
        self.paths[index] = effect.live_labels
        self.dirty.update(effect.rewritten_labels)
        if effect.removed_label is not None:
            self.dirty.discard(effect.removed_label)
        self.observe_conflicts()

    def write_change(self, label: str, name: str, text: str) -> None:
        cid = self.ids[label]
        run_command(["jj", "new", cid], self.repo)
        write_file(self.repo / name, text)
        run_command(["jj", "squash", "--into", cid, "--use-destination-message"], self.repo)
        self.contents[label][name] = text

    def observe_conflicts(self) -> None:
        live = tuple(label for path in self.paths for label in path)
        copies = self.jj.query_commits_by_change_ids(tuple(self.ids[label] for label in live))
        self.conflicts = {
            label for label in live if any(copy.conflict for copy in copies[self.ids[label]])
        }

    def shared_edit(self, index: int, *, server: bool) -> None:
        path = self.paths[index]
        name = filename(self.merged(path)[0])
        if server:
            text = f"server {self.trunk[name]}\n"
            self.fake.advance_branch("main", path=name, contents=text)
            self.trunk[name] = blob(text)
        else:
            label = next(
                (
                    label
                    for label in path[len(self.merged(path)) :]
                    if name in self.contents[label]
                ),
                path[-1],
            )
            text = self.contents[label].get(name, f"local {label}").rstrip() + " edited\n"
            self.write_change(label, name, text)
            self.dirty.update(path[path.index(label) :])
            self.observe_conflicts()

    def resolve_label(self, label: str) -> None:
        cid = self.ids[label]
        names = self.jj._run_jj(("resolve", "--list", "-r", cid)).splitlines()
        run_command(["jj", "edit", cid], self.repo)
        for line in names:
            name = line.split()[0]
            text = self.contents[label][name].rstrip() + " resolved\n"
            write_file(self.repo / name, text)
            self.contents[label][name] = text
        run_command(["jj", "new"], self.repo)
        for path in self.paths:
            if label in path:
                self.dirty.update(path[path.index(label) :])
        self.observe_conflicts()

    def rebase_path(self, index: int) -> None:
        path = self.paths[index]
        run_command(["jj", "git", "fetch", "--remote", "origin"], self.repo)
        run_command(["jj", "rebase", "-s", self.ids[path[0]], "-d", "main"], self.repo)
        self.dirty.update(path)
        self.observe_conflicts()
        self.drop_landed(path)

    def drop_landed(self, path: tuple[str, ...]) -> None:
        # Once a path sits on trunk, a file change that trunk already has (say, a squashed change
        # whose old PR merged) no longer appears in the commit's diff.
        versions = dict(self.trunk)
        for label in path:
            if label in self.conflicts:
                return
            for name, text in list(self.contents[label].items()):
                if versions.get(name) == blob(text):
                    del self.contents[label][name]
                versions[name] = blob(text)

    def join_paths(self, source: int, target: int) -> None:
        lower, upper = self.paths[target], self.paths[source]
        run_command(
            ["jj", "rebase", "-s", self.ids[upper[0]], "-d", self.ids[lower[-1]]], self.repo
        )
        self.paths[target] = (*lower, *upper)
        self.paths.pop(source)
        self.dirty.update(upper)
        self.observe_conflicts()

    def move_between(
        self, source: int, target: int, position: int, anchor: int, before: bool
    ) -> None:
        source_path, target_path = self.paths[source], list(self.paths[target])
        label, target_label = source_path[position], target_path[anchor]
        run_command(
            [
                "jj",
                "rebase",
                "-r",
                self.ids[label],
                "-B" if before else "-A",
                self.ids[target_label],
            ],
            self.repo,
        )
        self.paths[source] = tuple(item for item in source_path if item != label)
        target_path.insert(anchor if before else anchor + 1, label)
        self.paths[target] = tuple(target_path)
        self.dirty.update((*self.paths[source], *target_path))
        if not self.paths[source]:
            self.paths.pop(source)
        self.observe_conflicts()

    def drift(self, kind: Drift, label: str | None = None) -> None:
        if kind == "trunk_advanced":
            contents = f"after {self.trunk.get('external.txt', 'initial')}\n"
            self.fake.advance_branch("main", path="external.txt", contents=contents)
            self.trunk["external.txt"] = blob(contents)
            return
        assert label is not None
        pr = self.pr(label)
        if kind == "closed_pr":
            self.fake.update_pr_state(pr, state="closed")
        elif kind == "reopened_pr":
            self.fake.update_pr_state(pr, state="open")
        elif kind == "remote_branch_deleted":
            self.fake._run_backing_git("update-ref", "-d", f"refs/heads/{pr.head_ref}")
            self.fake.update_pr_state(pr, state="closed")
        elif kind == "foreign_branch_fetched":
            target = self.submitted[label].submitted_baseline.commit_id
            update_remote_ref(self.fake, branch=f"agent/{label}", target=target)
            run_command(["jj", "git", "fetch", "--remote", "origin"], self.repo)
            # jj makes the fetched commit and its ancestors immutable, and those ancestors
            # may belong to another stack after a move.
            protected = self.jj._run_jj(
                ("log", "--no-graph", "-r", f"::{target}", "-T", 'change_id ++ "\\n"')
            ).split()
            self.foreign.update(item for item, change in self.ids.items() if change in protected)
        elif kind == "pr_base_retargeted":
            stack = self.fake.stack_number_for_pr(pr.number)
            if stack is not None:
                del self.fake.github_stacks[stack]
            self.fake.update_pr_base(pr, base_ref="main")
        else:
            pr.is_draft = not pr.is_draft

    def server_merge_prefix(self, label: str) -> tuple[str, ...] | None:
        """The labels GitHub's UI merges with this one's PR, bottom first, if it would merge."""

        pr = self.pr(label)
        if pr.state != "open":
            return None
        stack = self.fake.stack_number_for_pr(pr.number)
        active = (
            (pr.number,)
            if stack is None
            else tuple(
                n for n in self.fake.github_stacks[stack] if not self.fake.prs[n].merged_at
            )
        )
        numbers = active[: active.index(pr.number) + 1]
        labels = {record.pr_identity.pr_number: item for item, record in self.submitted.items()}
        prs = tuple(self.fake.prs[number] for number in numbers)
        if (
            prs[0].base_ref != "main"
            or any(
                candidate.state != "open"
                or candidate.is_draft
                or self.fake.is_queued(candidate.number)
                or self.fake.merge_blocked(candidate)
                or candidate.number not in labels
                for candidate in prs
            )
            or {labels[number] for number in numbers} & (self.foreign | self.rebased)
        ):
            return None
        return tuple(labels[number] for number in numbers)

    def server_mergeable(self) -> list[str]:
        if self.fake.merge_queue_enabled or self.fake.pending_survivor_rewrites:
            return []
        return [label for label in self.submitted if self.server_merge_prefix(label)]

    def merge_on_server(self, label: str, method: MergeMethod, *, rewrite: bool = True) -> None:
        """Merge one PR through GitHub's UI, with the rest of its GitHub stack below it."""

        labels = self.server_merge_prefix(label)
        assert labels is not None
        index = next((i for i, path in enumerate(self.paths) if label in path), None)
        if index is not None and index not in self.ready():
            self.fired.add(STATES[0])
        if any(
            self.fake.ref_target(self.pr(item).head_ref)
            != self.submitted[item].submitted_baseline.commit_id
            for item in labels
        ):
            self.fired.add(STATES[1])
        pr = self.pr(label)
        head = self.fake.ref_target(pr.head_ref)
        assert head is not None
        # GitHub merges every commit between trunk and the head, which an interrupted submit can
        # leave on top of a change that has no pull request yet.
        git = self.fake._run_backing_git
        landed = tree_changes(
            git("diff-tree", "--no-abbrev", "-r", git("merge-base", "main", head), head)
        )
        before = self.store.load()
        operation = FakeStackMergeOperation(
            expected_head_sha=head,
            merge_action="direct_merge",
            merge_method=method,
            pr_number=pr.number,
            uuid="external",
        )
        _complete_stack_merge(self.fake, operation, rewrite_survivors=rewrite)
        assert operation.status == "merged"
        assert self.store.load() == before
        self.apply_to_trunk(landed)

    def land(self, labels: tuple[str, ...]) -> None:
        for label in labels:
            baseline = self.submitted[label].submitted_baseline.commit_id
            self.apply_to_trunk(
                tree_changes(
                    self.jj._run_git(
                        ("diff-tree", "--no-commit-id", "--no-abbrev", "-r", baseline)
                    )
                )
            )

    def apply_to_trunk(self, changes: dict[str, tuple[str, str]]) -> None:
        for name, (kind, oid) in changes.items():
            if kind == "D":
                self.trunk.pop(name)
            else:
                self.trunk[name] = oid

    def enqueue_path(self, index: int, count: int) -> None:
        path = self.paths[index]
        labels = self.published(path)[:count]
        pr = self.pr(labels[-1])
        before = self.store.load(), remote_refs(self.fake.git_dir)
        self.ok("merge", "--pull-request", str(pr.number), "--no-wait")
        _complete_stack_merge(self.fake, self.fake.stack_merge_operations[pr.number])
        assert (self.store.load(), remote_refs(self.fake.git_dir)) == before
        assert self.fake.stack_merge_requests[-1] == self.queue_request(labels)
        assert self.queued(path) == labels

    def queue_request(self, labels: tuple[str, ...]) -> tuple[int, None, str, str]:
        return (
            self.pr(labels[-1]).number,
            None,
            "merge_queue",
            self.submitted[labels[-1]].submitted_baseline.commit_id,
        )

    def stack_commits(self, path: tuple[str, ...]) -> tuple[str, ...]:
        changes = selected_stack(self.repo, self.ids[path[-1]]).changes
        return tuple(change.commit_id for change in changes)

    def unmerged_numbers(self) -> list[int]:
        return [number for number, pr in self.fake.prs.items() if pr.merged_at is None]

    def landed_since(
        self, unmerged: list[int], excluding: tuple[str, ...] = ()
    ) -> tuple[str, ...]:
        """Labels whose PRs merged since `unmerged` was taken, in PR order."""

        return tuple(
            label
            for number in unmerged
            if self.fake.prs[number].merged_at is not None
            for label, record in self.submitted.items()
            if record.pr_identity.pr_number == number and label not in excluding
        )

    def run_queue(self, failing: int | None) -> None:
        """Let the fake queue drain, failing one entry's checks, and land what merged."""

        self.fake.queue_failures = set() if failing is None else {failing}
        unmerged = self.unmerged_numbers()
        self.fake.run_merge_queue()
        self.land(self.landed_since(unmerged))

    def queue_scope(self) -> tuple[str, ...]:
        """PRs the queue can merge or rewrite, including unqueued members above them."""

        numbers = {entry.pr_number for entry in self.fake.merge_queue}
        for members in self.fake.github_stacks.values():
            if numbers.intersection(members):
                numbers.update(members)
        return tuple(label for label in self.submitted if self.pr(label).number in numbers)

    def wait_for_queue(self, index: int, count: int, failing: int | None) -> None:
        """Merge through the queue and wait; the fake advances it on each observation."""

        path = self.paths[index]
        labels = self.published(path)[:count]
        failing_number = None if failing is None else self.pr(labels[failing]).number
        self.fake.queue_failures = set() if failing_number is None else {failing_number}
        unmerged = self.unmerged_numbers()
        request = self.queue_request(labels)
        if failing is None:
            self.merge_path(index, count, None)
        else:
            # The merged prefix lands; removed PRs keep their submitted heads and bases.
            # Earlier queue entries can also land and rewrite their unqueued descendants.
            advancing = {f"refs/heads/{self.pr(label).head_ref}" for label in self.queue_scope()}
            local = self.snapshot()
            stack_before = self.stack_commits(path)
            refs = remote_refs(self.fake.git_dir)
            bases = {label: self.pr(label).base_ref for label in labels[failing:]}
            code, output = self.cli("merge", "--pull-request", str(self.pr(labels[-1]).number))
            assert code == 1, output
            assert self.last_error is not None, output
            assert "failed checks" in str(self.last_error), str(self.last_error)
            after = self.snapshot()
            assert (after[0], *after[3:7]) == (local[0], *local[3:7])
            assert self.stack_commits(path) == stack_before
            refs = {
                k: v for k, v in refs.items() if k != "refs/heads/main" and k not in advancing
            }
            assert {k: v for k, v in remote_refs(self.fake.git_dir).items() if k in refs} == refs
            self.land(labels[:failing])
            for label in labels[failing:]:
                pr = self.pr(label)
                assert pr.merged_at is None and pr.state == "open"
                assert not self.fake.is_queued(pr.number)
                assert pr.base_ref == bases[label]
                assert (
                    self.fake.ref_target(pr.head_ref)
                    == self.submitted[label].submitted_baseline.commit_id
                )
            assert self.fake.stack_merge_requests[-1] == request
        # The queue ahead of this stack drained during the wait, landing other stacks' PRs.
        self.land(self.landed_since(unmerged, excluding=path[:count]))

    def rebase_on_server(self, index: int) -> None:
        path = self.paths[index]
        stack = self.fake.stack_number_for_pr(self.pr(path[0]).number)
        assert stack is not None
        self.fake.rebase_stack_onto_base(stack, base_ref="main")
        self.rebased.add(path[0])

    def sync_conflicts(
        self, path: tuple[str, ...], merged: tuple[str, ...] | None = None
    ) -> set[str]:
        merged = self.merged(path) if merged is None else merged
        if not any(
            self.contents[label].keys() & self.trunk.keys()
            for label in path
            if label not in merged
        ):
            return self.conflicts.intersection(path)
        versions = dict(self.trunk)
        conflicts: set[str] = set()
        changes = selected_stack(self.repo, self.ids[path[-1]]).changes
        for label, change in zip(path, changes, strict=True):
            if label in merged:
                continue
            if conflicts or label in self.conflicts:
                conflicts.add(label)
                continue
            parent = tree_entries(self.jj._run_git(("ls-tree", "-r", change.parents[0])))
            for name, text in self.contents[label].items():
                wanted = blob(text)
                if versions.get(name) not in {parent.get(name), wanted}:
                    conflicts.add(label)
                versions[name] = wanted
        return conflicts

    def sync_blocked(self, path: tuple[str, ...], merged: tuple[str, ...] | None = None) -> bool:
        merged = self.merged(path) if merged is None else merged
        remaining = path[len(merged) :]
        published = self.published(remaining)
        commits = {
            change.change_id: change.commit_id
            for change in selected_stack(self.repo, self.ids[path[-1]]).changes
        }
        return (
            path[: len(merged)] != merged
            or remaining[: len(published)] != published
            or any(self.pr(label).state != "open" for label in published)
            or self.github_stack_stops(path)
            or any(
                commits[self.ids[label]] != self.submitted[label].submitted_baseline.commit_id
                for label in merged
            )
        )

    def sync_path(self, index: int) -> None:
        path = self.paths[index]
        if self.queued(path):
            run_command(["jj", "git", "fetch", "--remote", "origin"], self.repo)
            before = self.snapshot()
            self.ok("sync", self.ids[path[-1]])
            assert self.snapshot() == before
            return
        if self.sync_blocked(path):
            run_command(["jj", "git", "fetch", "--remote", "origin"], self.repo)
            before = self.snapshot()
            code, output = self.cli("sync", self.ids[path[-1]])
            assert code == 1, (self.last_error, output)
            assert self.snapshot() == before
            return
        scope = self.recovery_scope(path)
        outside = self.outside(scope)
        conflicts = self.sync_conflicts(path)
        refs = remote_refs(self.fake.git_dir)
        code, output = self.cli("sync", self.ids[path[-1]])
        expected = (
            3
            if conflicts & self.submitted.keys()
            else int(any(self.dependents(label) for label in self.merged(scope)))
        )
        assert code == expected, (self.last_error, output)
        if self.rebased.intersection(path):
            self.accept_submit(path)
            self.rebased.remove(path[0])
        else:
            self.accept_sync(index, scope, conflicts, refs)
        assert self.outside(scope) == outside

    def accept_sync(
        self, index: int, scope: tuple[str, ...], conflicts: set[str], refs: dict[str, str]
    ) -> None:
        path = self.paths[index]
        merged = self.merged(path)
        self.conflicts.update(conflicts)
        self.drop_landed(path[len(merged) :])
        if not conflicts & self.submitted.keys():
            self.accept_merge(index, scope, refs)
            return
        # A conflict stops sync before it publishes, so no PR branch or baseline moves.
        for label in self.published(path):
            pr = self.pr(label)
            assert self.fake.ref_target(pr.head_ref) == refs[f"refs/heads/{pr.head_ref}"]
        for label in merged:
            self.check_removed(label)
        self.paths[index] = path[len(merged) :]
        self.dirty.update(self.paths[index])
        first = selected_stack(self.repo, self.ids[path[-1]]).changes[0]
        assert first.parents == (self.fake.ref_target("main"),)

    def sync_all_paths(self) -> None:
        live = {label for path in self.paths for label in path}
        orphans = self.merged(tuple(set(self.submitted) - live))
        scopes = [self.recovery_scope(path) for path in self.paths]
        # A merged PR with no local copy is cleaned up by syncing the live path whose unmerged
        # PRs share its GitHub stack; the rest are finished directly unless another PR depends
        # on them.
        via_path = {
            label: i
            for i, path in enumerate(self.paths)
            for label in scopes[i][len(path) :]
            if any(
                not self.pr(item).merged_at
                and self.fake.stack_number_for_pr(self.pr(item).number)
                == self.fake.stack_number_for_pr(self.pr(label).number)
                for item in self.published(path)
            )
        }
        direct = tuple(label for label in orphans if label not in via_path)
        finishes = tuple(label for label in direct if not self.dependents(label))
        affected = [
            i
            for i, p in enumerate(self.paths)
            if (self.merged(p) or i in via_path.values()) and not self.queued(p)
        ]
        ready = [i for i in affected if not self.sync_blocked(self.paths[i])]
        conflicts = {i: self.sync_conflicts(self.paths[i]) for i in ready}
        selected = (*finishes, *(label for i in ready for label in scopes[i]))
        untouched = tuple(self.ids[label] for label in live if label not in selected)
        blocked = (
            len(ready) != len(affected)
            or len(finishes) != len(direct)
            or any(
                self.dependents(label, excluding=self.paths[i])
                for i in ready
                for label in self.merged(scopes[i])
            )
            or any(
                self.pr(label).state == "closed" and self.pr(label).merged_at is None
                for label in self.submitted
            )
        )
        run_command(["jj", "git", "fetch", "--remote", "origin"], self.repo)
        outside = self.outside(selected)
        copies = self.jj.query_commits_by_change_ids(untouched)
        refs = remote_refs(self.fake.git_dir)
        code, output = self.cli("sync", "--all")
        expected = {1} if blocked else {0}
        if any(labels & self.submitted.keys() for labels in conflicts.values()):
            expected = expected | {3} if blocked else {3}
        assert code in expected, (self.last_error, output)
        for label in finishes:
            assert self.fake.ref_target(self.pr(label).head_ref) is None
            del self.submitted[label]
        for i in reversed(ready):
            self.accept_sync(i, scopes[i], conflicts[i], refs)
        assert self.outside(selected) == outside
        assert self.jj.query_commits_by_change_ids(untouched) == copies

    def merge_path(self, index: int, count: int, method: MergeMethod | None) -> None:
        path = self.paths[index]
        boundary = self.submitted[path[count - 1]]
        scope = self.recovery_scope(path)
        advancing = self.queue_scope() if method is None else ()
        outside = self.outside(scope, advancing=advancing)
        refs = remote_refs(self.fake.git_dir)
        local = self.stack_commits(path)
        # Merge syncs the path once GitHub merges, so decide how that sync ends beforehand.
        self.land(path[:count])
        stopped = self.sync_blocked(path, merged=path[:count])
        conflicts = set() if stopped else self.sync_conflicts(path, merged=path[:count])
        code, output = self.cli(
            "merge",
            *(() if method is None else ("--method", method)),
            "--pull-request",
            str(boundary.pr_identity.pr_number),
        )
        blocked = any(self.dependents(label) for label in (*path[:count], *scope[len(path) :]))
        expected = 1 if stopped else 3 if conflicts & self.submitted.keys() else int(blocked)
        assert code == expected, (self.last_error, output)
        assert self.fake.stack_merge_requests[-1] == (
            boundary.pr_identity.pr_number,
            method,
            "merge_queue" if method is None else "direct_merge",
            boundary.submitted_baseline.commit_id,
        )
        if stopped:
            # GitHub's merge stands; the local stack waits for a later sync.
            assert self.stack_commits(path) == local
            return
        self.accept_sync(index, scope, conflicts, refs)
        assert self.outside(scope, advancing=advancing) == outside

    def accept_merge(
        self, index: int, scope: tuple[str, ...], before: dict[str, str], *, cleaned: bool = True
    ) -> None:
        """Check a completed sync; `before` holds the remote refs from before the command."""

        path = self.paths[index]
        refs = remote_refs(self.fake.git_dir)
        # Sync can dissolve the GitHub stack connecting a survivor to merged PRs whose local
        # changes are gone. Check cleanup against the membership from before the command.
        merged = self.merged(scope)
        for label in merged:
            pr = self.pr(label)
            assert pr.merged_at is not None
            retained = self.dependents(label) or not cleaned
            ref = f"refs/heads/{pr.head_ref}"
            # GitHub may have merged its own rewrite, so a kept branch stays wherever it was.
            assert refs.get(ref) == (before.get(ref) if retained else None)
            self.check_removed(label)
            if not retained:
                del self.submitted[label]
            self.dirty.discard(label)
        remaining = tuple(label for label in path if label not in merged)
        if remaining:
            self.paths[index] = remaining
            self.accept_submit(remaining)
        else:
            self.paths.pop(index)

    def check_removed(self, label: str) -> None:
        # A retargeted child can land its parent by rebase before the parent's own PR
        # merges. The immutable copy then precedes that PR's merge commit.
        merge_commit = self.pr(label).merge_commit_sha
        assert merge_commit is not None
        copies = self.jj.query_commits_with_membership(
            change_ids_revset((self.ids[label],)),
            membership_revsets=(f"::{merge_commit}",),
        )
        assert len(copies) <= 1
        for copy, (landed,) in copies:
            assert landed and copy.immutable and not copy.divergent, copy

    def cleanup_label(self, label: str) -> None:
        pr = self.pr(label)
        self.ok("cleanup", "--pull-request", str(pr.number), "--close")
        assert self.fake.ref_target(pr.head_ref) is None
        del self.submitted[label]
        self.dirty.add(label)

    def cleanup_before_sync(self, index: int) -> None:
        before = self.snapshot()
        output = self.ok("cleanup", self.ids[self.paths[index][-1]])
        assert "sync" in output
        assert self.snapshot() == before

    def interruptible_syncs(self) -> list[int]:
        """Paths whose sync would succeed and clean up merged PRs nothing else depends on."""

        return [
            i
            for i, path in enumerate(self.paths)
            if self.merged(path)
            and not self.queued(path)
            and not self.rebased.intersection(path)
            and not self.foreign.intersection(path)
            and not self.sync_blocked(path)
            and not self.sync_conflicts(path)
            and not any(self.dependents(label, excluding=path) for label in self.merged(path))
        ]

    def interrupted_sync(self, index: int) -> None:
        """Sync a partially merged stack and fail after publication, before cleanup."""

        path = self.paths[index]
        scope = self.recovery_scope(path)
        outside = self.outside(scope)
        refs = remote_refs(self.fake.git_dir)
        with pytest.MonkeyPatch.context() as patch:
            install_submit_fault(patch, self.fake, "cleanup", "")
            code, output = self.cli("sync", self.ids[path[-1]])
            assert code != 0, output
        # The local stack and the surviving PRs are updated; the merged PRs keep their saved
        # links and branches until a later sync or cleanup removes them.
        self.accept_merge(index, scope, refs, cleaned=False)
        assert self.outside(scope) == outside

    def interrupted_submit(self, index: int, point: str, position: int) -> None:
        path = self.paths[index]
        label = path[position]
        if point == "update_pr":
            run_command(
                [
                    "jj",
                    "describe",
                    "-r",
                    self.ids[label],
                    "-m",
                    self.jj.resolve_commit(self.ids[label]).description + "\nupdated body",
                ],
                self.repo,
            )
            self.dirty.update(path[position:])
        numbers = set(self.fake.prs)
        before = self.store.load()
        changes = {
            change.change_id: change
            for change in selected_stack(self.repo, self.ids[path[-1]]).changes
        }
        with pytest.MonkeyPatch.context() as patch:
            install_submit_fault(patch, self.fake, point, subject(label))
            code, output = self.cli("submit", self.ids[path[-1]])
            assert code != 0, output
        state = self.store.load()
        assert before.prs.keys() <= state.prs.keys()
        for item in path:
            cid = self.ids[item]
            if cid in state.prs:
                record = state.prs[cid]
                if item in self.submitted:
                    assert record.pr_identity == self.submitted[item].pr_identity
                else:
                    assert record.pr_identity.pr_number not in numbers
                pr = self.fake.prs[record.pr_identity.pr_number]
                assert pr.head_ref.endswith(f"-{cid[:8]}")
                assert record.pr_identity.head_ref == pr.head_ref
                assert record.submitted_baseline.commit_id in {
                    changes[cid].commit_id,
                    before.prs[cid].submitted_baseline.commit_id if cid in before.prs else None,
                }
                self.submitted[item] = record
        created = set(self.fake.prs) - numbers
        assert not created or point == "create_pr"
        assert (
            created
            == {pr.number for item in path if (pr := self.open_pr(item)) is not None} - numbers
        )
        self.pr_count += len(created)

    def relink_label(self, label: str) -> None:
        pr = self.open_pr(label)
        assert pr is not None
        head = self.fake.ref_target(pr.head_ref)
        assert head is not None
        before = self.snapshot()[1:]
        self.ok("relink", "--replace-remote", str(pr.number), self.ids[label])
        self.submitted[label] = TrackedPR(
            pr_identity=PRIdentity(pr_number=pr.number, head_ref=pr.head_ref),
            submitted_baseline=SubmittedBaseline(commit_id=head),
        )
        assert self.snapshot()[1:] == before

    def snapshot(self) -> tuple[object, ...]:
        return (
            self.store.load(),
            remote_refs(self.fake.git_dir),
            {number: pr_state(pr) for number, pr in self.fake.prs.items()},
            deepcopy(self.fake.pr_reviews),
            deepcopy(self.fake.issue_comments),
            deepcopy(self.fake.github_stacks),
            self.jj.visible_pr_bookmark_targets(),
            self.jj._run_jj(("log", "--no-graph", "-r", "all()", "-T", "commit_id")),
        )

    def trunk_files(self) -> dict[str, str]:
        return tree_entries(self.fake._run_backing_git("ls-tree", "-r", "main"))

    def check_contents(self, label: str, commit: str, *, conflict: bool) -> None:
        # A commit's contents never change, so one already checked against the same
        # expectation needs no second look.
        expected = (commit, conflict, tuple(sorted(self.contents[label].items())))
        if self.verified.get(label) == expected:
            return
        lines = self.jj._run_jj(("diff", "--summary", "-r", commit)).splitlines()
        assert {line[2:] for line in lines} == self.contents[label].keys(), (label, lines)
        unresolved = (
            {
                line.split()[0]
                for line in self.jj._run_jj(("resolve", "--list", "-r", commit)).splitlines()
            }
            if conflict
            else set()
        )
        for name, text in self.contents[label].items():
            actual = self.jj._run_jj(("file", "show", "-r", commit, name))
            assert text in actual if name in unresolved else text == actual, (label, name, actual)
        self.verified[label] = expected

    @invariant()
    def model_matches(self) -> None:
        assert self.store.load().prs == {
            self.ids[label]: record for label, record in self.submitted.items()
        }
        assert len(self.fake.prs) == self.pr_count
        assert self.trunk_files() == self.trunk
        for path in self.paths:
            if self.foreign.intersection(path):
                continue
            changes = selected_stack(self.repo, self.ids[path[-1]]).changes
            assert tuple(change.change_id for change in changes) == tuple(
                self.ids[label] for label in path
            )
            for label, change in zip(path, changes, strict=True):
                assert change.conflict == (label in self.conflicts), label
                self.check_contents(label, change.commit_id, conflict=change.conflict)

    @precondition(lambda self: len(self.paths) < 3)
    @rule(size=st.integers(1, 3))
    def create_stack(self, size: int) -> None:
        self.new_stack(size)

    @precondition(lambda self: bool(self.edits()))
    @rule(data=st.data())
    def edit(self, data: st.DataObject) -> None:
        options = self.edits()
        kind = data.draw(st.sampled_from(sorted({op.kind for _, op in options})), label="edit")
        index, operation = data.draw(
            st.sampled_from([(i, op) for i, op in options if op.kind == kind]), label="change"
        )
        self.apply_edit(index, operation)

    def shared_paths(self) -> list[int]:
        return [
            i
            for i, path in enumerate(self.paths)
            if (merged := self.merged(path))
            and path[: len(merged)] == merged
            and len(merged) < len(path)
            and not self.foreign.intersection(path)
            and not self.conflicts.intersection(path)
            and not self.queued(path)
        ]

    @precondition(lambda self: bool(self.shared_paths()))
    @rule(data=st.data(), server=st.booleans())
    def shared_file(self, data: st.DataObject, server: bool) -> None:
        index = data.draw(st.sampled_from(self.shared_paths()), label="stack")
        self.shared_edit(index, server=server)

    @precondition(lambda self: bool(self.conflicts - self.foreign))
    @rule(data=st.data())
    def resolve(self, data: st.DataObject) -> None:
        labels = [
            next(label for label in path if label in self.conflicts)
            for path in self.paths
            if self.conflicts.intersection(path) and not self.foreign.intersection(path)
        ]
        if labels:
            self.resolve_label(data.draw(st.sampled_from(labels), label="change"))

    def trunk_overlapping(self) -> list[int]:
        return [
            i
            for i in self.editable()
            if any(self.contents[label].keys() & self.trunk.keys() for label in self.paths[i])
        ]

    @precondition(lambda self: bool(self.trunk_overlapping()))
    @rule(data=st.data())
    def rebase(self, data: st.DataObject) -> None:
        self.rebase_path(data.draw(st.sampled_from(self.trunk_overlapping()), label="stack"))

    @precondition(lambda self: any(not self.merged(p) for p in self.paths))
    @rule(data=st.data())
    def submit(self, data: st.DataObject) -> None:
        indices = [i for i, p in enumerate(self.paths) if not self.merged(p)]
        index = data.draw(st.sampled_from(indices), label="stack")
        last = len(self.paths[index]) - 1
        # Half the submits publish only the changes up to one in the middle.
        top = data.draw(st.just(last) | st.integers(0, last), label="head")
        self.submit_path(index, top)

    @precondition(lambda self: len(self.ready()) >= 2)
    @rule(data=st.data())
    def join(self, data: st.DataObject) -> None:
        source, target = data.draw(
            st.sampled_from([(a, b) for a in self.ready() for b in self.ready() if a != b]),
            label="stacks",
        )
        self.join_paths(source, target)

    @precondition(lambda self: len(self.ready()) >= 2)
    @rule(data=st.data(), before=st.booleans())
    def move(self, data: st.DataObject, before: bool) -> None:
        source, target = data.draw(
            st.sampled_from([(a, b) for a in self.ready() for b in self.ready() if a != b]),
            label="stacks",
        )
        position = data.draw(st.integers(0, len(self.paths[source]) - 1), label="change")
        anchor = data.draw(st.integers(0, len(self.paths[target]) - 1), label="destination")
        self.move_between(source, target, position, anchor, before)

    @precondition(lambda self: bool(self.merge_candidates()))
    @rule(data=st.data(), method=st.sampled_from(get_args(MergeMethod)))
    def merge(self, data: st.DataObject, method: MergeMethod) -> None:
        index, count = data.draw(st.sampled_from(self.merge_candidates()), label="prefix")
        if self.fake.merge_queue_enabled:
            if data.draw(st.booleans(), label="wait"):
                failing = data.draw(st.none() | st.integers(0, count - 1), label="failing entry")
                self.wait_for_queue(index, count, failing)
            else:
                self.enqueue_path(index, count)
        else:
            self.merge_path(index, count, method)

    @precondition(lambda self: bool(self.server_mergeable()))
    @rule(data=st.data(), method=st.sampled_from(get_args(MergeMethod)), rewrite=st.booleans())
    def server_merge(self, data: st.DataObject, method: MergeMethod, rewrite: bool) -> None:
        # GitHub's UI merges whatever GitHub allows, whether or not the local stack still
        # matches the GitHub stack, and again before any sync.
        label = data.draw(st.sampled_from(self.server_mergeable()), label="change")
        self.merge_on_server(label, method, rewrite=rewrite)

    def syncable(self) -> list[int]:
        return [
            i
            for i, p in enumerate(self.paths)
            if self.merged(p)
            or self.queued(p)
            or self.rebased.intersection(p)
            or self.recovery_scope(p)[len(p) :]
        ]

    @precondition(lambda self: bool(self.syncable()))
    @rule(data=st.data())
    def sync(self, data: st.DataObject) -> None:
        self.sync_path(data.draw(st.sampled_from(self.syncable()), label="stack"))

    @precondition(lambda self: bool(self.merged(tuple(self.submitted))))
    @rule()
    def sync_all(self) -> None:
        self.sync_all_paths()

    @precondition(lambda self: bool(self.fake.merge_queue))
    @rule(data=st.data())
    def server_queue(self, data: st.DataObject) -> None:
        numbers = [entry.pr_number for entry in self.fake.merge_queue]
        self.run_queue(data.draw(st.none() | st.sampled_from(numbers), label="failing entry"))

    def rebasable(self) -> list[int]:
        return [
            i
            for i, path in enumerate(self.paths)
            if i in self.ready() or path[0] in self.rebased
            if tuple(self.pr(label).number for label in self.published(path))
            in self.fake.github_stacks.values()
            if self.fake._run_backing_git("rev-parse", f"{self.pr(path[0]).head_ref}^")
            != self.fake.ref_target("main")
        ]

    @precondition(lambda self: bool(self.rebasable()))
    @rule(data=st.data())
    def server_rebase(self, data: st.DataObject) -> None:
        self.rebase_on_server(data.draw(st.sampled_from(self.rebasable()), label="stack"))

    @precondition(lambda self: bool(self.fake.pending_survivor_rewrites))
    @rule(advanced=st.booleans())
    def server_rewrite(self, advanced: bool) -> None:
        # GitHub finishes the rewrite after other merges may have landed, so the survivors are
        # often rooted past their stack's merge result.
        if advanced:
            self.drift("trunk_advanced")
        self.fake.rewrite_pending_survivors()

    def cleanup_candidates(self) -> tuple[str, ...]:
        live = {label for path in self.paths for label in path}
        return tuple(
            label
            for label in self.submitted
            if self.pr(label).merged_at is None
            and label not in self.rebased
            and (self.pr(label).state == "closed" or label not in live)
            and self.fake.stack_number_for_pr(self.pr(label).number) is None
            and not self.dependents(label)
        )

    @precondition(lambda self: bool(self.cleanup_candidates()))
    @rule(data=st.data())
    def cleanup(self, data: st.DataObject) -> None:
        self.cleanup_label(data.draw(st.sampled_from(self.cleanup_candidates()), label="change"))

    def drift_candidates(self, kind: Drift) -> list[str]:
        refs = self.fake.branch_heads() if kind == "reopened_pr" else {}
        queued_members = {
            number
            for members in self.fake.github_stacks.values()
            if any(self.fake.is_queued(number) for number in members)
            for number in members
        }
        # The model cannot follow a change with a second visible copy, so a fetched branch only
        # points at an unedited change; its ancestors in the path turn immutable with it.
        unedited = (
            {
                label
                for p in self.paths
                if not self.foreign.intersection(p)
                for label, commit in zip(p, self.stack_commits(p), strict=True)
                if label in self.submitted
                and commit == self.submitted[label].submitted_baseline.commit_id
            }
            if kind == "foreign_branch_fetched"
            else set()
        )
        return [
            label
            for p in self.paths
            if not self.merged(p) and not self.rebased.intersection(p)
            for label in p
            if label in self.submitted
            and not self.fake.is_queued(self.pr(label).number)
            and self.pr(label).number not in queued_members
            and self.pr(label).state == ("closed" if kind == "reopened_pr" else "open")
            and (
                kind != "reopened_pr"
                or (self.pr(label).head_ref in refs and self.pr(label).base_ref in refs)
            )
            and (kind != "foreign_branch_fetched" or label in unedited)
        ]

    @precondition(lambda self: self.disturbances < 3)
    @rule(data=st.data())
    def server_change(self, data: st.DataObject) -> None:
        self.disturbances += 1
        kinds: list[Drift] = [
            kind
            for kind in get_args(Drift)
            if kind == "trunk_advanced" or self.drift_candidates(kind)
        ]
        kind = data.draw(st.sampled_from(kinds), label="kind")
        if kind == "trunk_advanced":
            self.drift(kind)
        else:
            candidates = self.drift_candidates(kind)
            self.drift(kind, data.draw(st.sampled_from(candidates), label="change"))

    def approvable(self) -> tuple[str, ...]:
        return tuple(label for label in self.submitted if self.pr(label).state == "open")

    @precondition(lambda self: bool(self.approvable()))
    @rule(data=st.data())
    def server_approve(self, data: st.DataObject) -> None:
        self.approve((data.draw(st.sampled_from(self.approvable()), label="change"),))

    @precondition(lambda self: bool(self.paths) and self.disturbances < 3)
    @rule(data=st.data(), point=st.sampled_from(("after_remote_push", "create_pr", "update_pr")))
    def interrupt_submit(self, data: st.DataObject, point: str) -> None:
        indices = [
            i
            for i in self.editable()
            if not self.submit_failures(self.paths[i])
            and (
                all(label not in self.submitted for label in self.paths[i])
                if point == "create_pr"
                else all(label in self.submitted for label in self.paths[i])
                if point == "update_pr"
                else any(
                    self.jj.resolve_commit(self.ids[label]).commit_id
                    not in self.fake.branch_heads().values()
                    for label in self.paths[i]
                )
            )
        ]
        if indices:
            self.disturbances += 1
            index = data.draw(st.sampled_from(indices), label="stack")
            position = data.draw(st.integers(0, len(self.paths[index]) - 1), label="change")
            self.interrupted_submit(index, point, position)

    @precondition(lambda self: bool(self.interruptible_syncs()))
    @rule(data=st.data())
    def interrupt_sync(self, data: st.DataObject) -> None:
        self.interrupted_sync(
            data.draw(st.sampled_from(self.interruptible_syncs()), label="stack")
        )

    def relinkable(self) -> list[str]:
        return [
            label
            for i in self.editable()
            for label in self.paths[i]
            if (pr := self.open_pr(label)) is not None
            and self.fake.ref_target(pr.head_ref) is not None
            and (
                label not in self.submitted
                or self.submitted[label].submitted_baseline.commit_id
                != self.fake.ref_target(pr.head_ref)
            )
        ]

    @precondition(lambda self: bool(self.relinkable()))
    @rule(data=st.data())
    def relink(self, data: st.DataObject) -> None:
        self.relink_label(data.draw(st.sampled_from(self.relinkable()), label="change"))
