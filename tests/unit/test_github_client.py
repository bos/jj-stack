from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx2
import pytest

from jj_stack.errors import CliError
from jj_stack.github.client import GithubClient, GithubClientError
from jj_stack.github.overview_comments import delete_stack_overview_comment
from jj_stack.github.resolution import GithubRepoAddress
from jj_stack.identifiers import CommitId
from jj_stack.models.github import (
    DEFAULT_PR_TEMPLATE_PATHS,
    GithubBranchRef,
    GithubPR,
    GithubPRHead,
)


def _github_client(handler) -> GithubClient:
    return GithubClient(
        httpx2.AsyncClient(
            base_url="https://api.github.test",
            transport=httpx2.MockTransport(handler),
        ),
        repo=GithubRepoAddress(
            owner="octo-org",
            repo="stacked-prs",
        ),
    )


@pytest.mark.parametrize(
    ("default_path", "body", "expected", "suffix_lookup"),
    (
        (
            ".github/PULL_REQUEST_TEMPLATE.md",
            "  ## Owner template\n",
            "## Owner template",
            False,
        ),
        (None, None, "", False),
        (
            "docs/pull_request_template.md",
            "## Owner template",
            "## Owner template",
            True,
        ),
    ),
)
def test_pr_template_uses_githubs_default_without_selecting_a_named_template(
    default_path: str | None, body: str | None, expected: str, suffix_lookup: bool
) -> None:
    requests = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal requests
        requests += 1
        payload = json.loads(request.content)
        variables = {"owner": "octo-org", "repo": "stacked-prs"}
        sources: dict[str, object] = {}
        for index, path in enumerate(DEFAULT_PR_TEMPLATE_PATHS):
            assert f'default_{index}: object(expression: "HEAD:{path}")' in payload["query"]
            sources[f"default_{index}"] = {"text": body} if path == default_path else None
        ref = {"name": "feature", "prefix": "refs/heads/", "target": {"oid": "a" * 40}}
        # Even a sole named template whose basename is pull_request_template.md has no default
        # file at these paths. GitHub's filename/body fields cannot distinguish that case.
        repository: dict[str, object] = {"pullRequestTemplates": [{"repository": sources}]}
        if suffix_lookup:
            variables.update(ref_prefix="refs/heads/jj-stack/", suffix_0="-abcd")
            ref["name"] = "jj-stack/feature-abcd"
            repository["suffix_0"] = {
                "nodes": [ref],
                "pageInfo": {"endCursor": None, "hasNextPage": False},
            }
        else:
            variables["qualified_0"] = "refs/heads/feature"
            repository["branch_0"] = ref
        assert payload["variables"] == variables
        return httpx2.Response(
            200,
            json={"data": {"repository": repository}},
        )

    async def run_test() -> str:
        async with _github_client(handler) as client:
            if suffix_lookup:
                targets, template = await client.get_publication_branches_by_suffix(
                    branch_prefix="jj-stack/", suffixes=("-abcd",), include_pr_template=True
                )
                assert targets == {"jj-stack/feature-abcd": "a" * 40}
            else:
                targets, template = await client.get_publication_branches(
                    branches=("feature",), include_pr_template=True
                )
                assert targets == {"feature": "a" * 40}
            return template

    assert asyncio.run(run_test()) == expected
    assert requests == 1


@pytest.mark.parametrize("changed", [None, "head", "base", "merge"])
def test_merge_details_paginate_without_mixing_pr_heads_or_bases(changed: str | None) -> None:
    pr = GithubPR(
        base=GithubBranchRef(ref="main"),
        head=GithubPRHead(ref="feature", sha="a" * 40),
        html_url="https://github.test/octo-org/stacked-prs/pull/1",
        node_id="PR_1",
        number=1,
        state="open",
        title="feature",
    )
    resolved = {"isResolved": True, "isOutdated": False, "path": "a.py", "line": 1}
    unresolved = {
        **resolved,
        "isResolved": False,
        "isOutdated": True,
        "comments": {"nodes": [{"bodyText": "Please fix this", "url": "https://thread"}]},
    }

    def connection(nodes, cursor=None):
        return {
            "nodes": nodes,
            "pageInfo": {"endCursor": cursor, "hasNextPage": cursor is not None},
        }

    def handler(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content)
        if "PullRequestMergeDetails" in payload["query"]:
            assert "isRequired(pullRequestNumber: 1)" in payload["query"]
            assert "databaseId name status conclusion" in payload["query"]
            assert "workflowRun { workflow { databaseId } }" in payload["query"]
        variables = payload["variables"]
        if "checks_1" not in variables:
            page = {
                "headRefOid": pr.head.sha,
                "baseRefName": "main",
                "potentialMergeCommit": {
                    "oid": "c" * 40,
                    "statusCheckRollup": {
                        "contexts": connection(
                            [{"name": "build", "state": "SUCCESS"}] * 100, "merge-next"
                        )
                    },
                },
                "reviewThreads": connection([resolved] * 100, "threads-next"),
                "statusCheckRollup": {
                    "contexts": connection(
                        [{"name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"}] * 100,
                        "checks-next",
                    )
                },
            }
        elif "threads_1" in variables:
            assert variables["threads_1"] == "threads-next"
            assert variables["checks_1"] == "checks-next"
            assert variables["merge_checks_1"] == "merge-next"
            page = {
                "headRefOid": "b" * 40 if changed == "head" else pr.head.sha,
                "baseRefName": "other" if changed == "base" else "main",
                "potentialMergeCommit": {
                    "oid": "d" * 40 if changed == "merge" else "c" * 40,
                    "statusCheckRollup": {
                        "contexts": connection([{"name": "security", "state": "SUCCESS"}])
                    },
                },
                "reviewThreads": connection([unresolved]),
                "statusCheckRollup": {
                    "contexts": connection(
                        [{"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}] * 100,
                        "checks-last",
                    )
                },
            }
        else:
            assert variables["checks_1"] == "checks-last"
            page = {
                "headRefOid": pr.head.sha,
                "baseRefName": "main",
                "potentialMergeCommit": {"oid": "c" * 40},
                "statusCheckRollup": {
                    "contexts": connection(
                        [
                            {
                                "name": "lint",
                                "status": "COMPLETED",
                                "conclusion": "FAILURE",
                                "isRequired": True,
                                "databaseId": 20,
                                "checkSuite": {
                                    "app": {"databaseId": 1},
                                    "workflowRun": {"workflow": {"databaseId": 2}},
                                },
                            },
                            {"name": "deploy", "state": "PENDING", "url": "https://check"},
                        ]
                    )
                },
            }
        return httpx2.Response(200, json={"data": {"repository": {"pr_1": page}}})

    async def run_test():
        async with _github_client(handler) as client:
            return await client.get_pr_merge_details(prs=(pr,))

    details = asyncio.run(run_test())[1]
    if changed:
        assert details is None
    else:
        assert details is not None
        assert len(details.merge_checks) == 101
        assert len(details.unresolved_threads) == 1
        thread = details.unresolved_threads[0]
        assert thread.is_outdated
        assert (thread.body, thread.url) == ("Please fix this", "https://thread")
        assert len(details.checks) == 202
        assert all(check.state == "SUCCESS" for check in details.checks[:200])
        assert [(check.name, check.state, check.url) for check in details.checks[-2:]] == [
            ("lint", "FAILURE", None),
            ("deploy", "PENDING", "https://check"),
        ]
        assert details.checks[-2].is_required
        assert (details.checks[-2].run_id, details.checks[-2].app_id) == (20, 1)
        assert details.checks[-2].workflow_id == 2
        assert not details.checks[-1].is_required


def test_github_client_caps_and_announces_a_long_rate_limit_wait(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    slept: list[float] = []
    attempts = 0

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx2.Response(
                429,
                headers={"Retry-After": "3600"},
                json={"message": "API rate limit exceeded"},
                request=request,
            )
        return httpx2.Response(
            200,
            json={
                "default_branch": "main",
                "full_name": "octo-org/stacked-prs",
                "node_id": "R_1",
            },
            request=request,
        )

    async def run_test() -> str:
        async with _github_client(handler) as client:
            return (await client.get_repo()).full_name

    with caplog.at_level(logging.WARNING, logger="jj_stack.github.client"):
        assert asyncio.run(run_test()) == "octo-org/stacked-prs"

    assert slept == [60.0]
    assert "GitHub rate limit reached" in caplog.text


def test_github_client_retries_secondary_rate_limits_without_retry_after() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx2.Response(
                403,
                headers={"X-RateLimit-Reset": "0"},
                json={"message": "You have exceeded a secondary rate limit."},
                request=request,
            )
        return httpx2.Response(
            200,
            json={
                "default_branch": "main",
                "full_name": "octo-org/stacked-prs",
                "node_id": "R_1",
            },
            request=request,
        )

    async def run_test() -> str:
        async with _github_client(handler) as client:
            repo = await client.get_repo()
        return repo.default_branch or ""

    assert asyncio.run(run_test()) == "main"
    assert attempts == 2


def test_github_client_does_not_retry_non_rate_limited_errors() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        return httpx2.Response(404, json={"message": "Not Found"}, request=request)

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.get_repo()

    with pytest.raises(GithubClientError, match="GitHub request failed: 404"):
        asyncio.run(run_test())

    assert attempts == 1


@pytest.mark.parametrize(
    ("body", "reason"),
    (
        ("<html>Proxy authentication required</html>", "had invalid data: Invalid JSON"),
        ('{"full_name": null}', "had invalid data"),
    ),
)
def test_github_client_rejects_an_unusable_success_response(body: str, reason: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            text=body,
            request=request,
        )

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.get_repo()

    with pytest.raises(GithubClientError, match=f"repo lookup response {reason}"):
        asyncio.run(run_test())


@pytest.mark.parametrize(
    ("base", "body", "title", "expected_payload"),
    (
        (None, "new body", "new title", {"body": "new body", "title": "new title"}),
        ("main", "", "new title", {"baseRefName": "main", "body": "", "title": "new title"}),
    ),
)
def test_github_client_sends_only_supplied_pr_updates(
    base: str | None,
    body: str | None,
    title: str | None,
    expected_payload: dict[str, str],
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        variables = json.loads(request.content)["variables"]
        assert variables == {"input": {"pullRequestId": "PR_7", **expected_payload}}
        pr = {
            "baseRefName": base or "old-base",
            "body": body or "",
            "headRefName": "jj-stack/feature",
            "headRefOid": "head-commit",
            "id": "PR_7",
            "number": 7,
            "state": "OPEN",
            "title": title or "old title",
            "url": "https://github.test/octo-org/stacked-prs/pull/7",
        }
        return httpx2.Response(
            200, json={"data": {"updatePullRequest": {"pullRequest": pr}}}, request=request
        )

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.update_pr(
                pr_id="PR_7",
                base=base,
                body=body,
                title=title,
            )

    asyncio.run(run_test())


def test_github_client_distinguishes_dissolved_and_locked_stack() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        assert request.method == "POST"
        assert request.url.path == "/repos/octo-org/stacked-prs/stacks/3/unstack"
        if attempts == 1:
            return httpx2.Response(204, request=request)
        return httpx2.Response(
            200,
            json={
                "number": 3,
                "pull_requests": [
                    {
                        "head": {"ref": "jj-stack/eight", "sha": "head-eight"},
                        "merged_at": None,
                        "number": 8,
                        "state": "open",
                    },
                    {
                        "head": {"ref": "jj-stack/nine", "sha": "head-nine"},
                        "merged_at": None,
                        "number": 9,
                        "state": "open",
                    },
                ],
            },
            request=request,
        )

    async def run_test() -> tuple[object, tuple[int, ...]]:
        async with _github_client(handler) as client:
            dissolved = await client.unstack(stack_number=3)
            remaining = await client.unstack(stack_number=3)
        if remaining is None:
            raise AssertionError("The second unstack should return its locked member.")
        return dissolved, remaining.pr_numbers

    assert asyncio.run(run_test()) == (None, (8, 9))


def test_github_client_paginates_stack_list() -> None:
    def _stack(number: int, *pr_numbers: int) -> dict[str, object]:
        return {
            "number": number,
            "pull_requests": [
                {
                    "head": {"ref": f"jj-stack/{pr_number}", "sha": f"head-{pr_number}"},
                    "merged_at": None,
                    "number": pr_number,
                    "state": "open",
                }
                for pr_number in pr_numbers
            ],
        }

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/repos/octo-org/stacked-prs/stacks"
        if request.url.params.get("page") == "2":
            return httpx2.Response(200, json=[_stack(2, 20, 21)], request=request)
        return httpx2.Response(
            200,
            headers={
                "Link": (
                    "<https://api.github.test/repos/octo-org/stacked-prs/stacks?page=2>; "
                    'rel="next"'
                )
            },
            json=[_stack(1, 10, 11)],
            request=request,
        )

    async def run_test() -> tuple[int, ...]:
        async with _github_client(handler) as client:
            return tuple(stack.number for stack in await client.list_stacks())

    assert asyncio.run(run_test()) == (1, 2)


def test_github_client_fails_the_whole_stack_listing_on_an_unexpected_payload() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json=[{"number": 3, "pull_requests": [{"number": "not-a-number"}]}],
            request=request,
        )

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.list_stacks()

    with pytest.raises(GithubClientError, match="stack list response had invalid data"):
        asyncio.run(run_test())


def test_github_client_batches_pr_lookup_by_number_with_graphql() -> None:
    queries: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/graphql"
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["variables"] == {"owner": "octo-org", "repo": "stacked-prs"}
        queries.append(payload["query"])
        return httpx2.Response(
            200,
            json={
                "data": {
                    "repository": {
                        "pr_7": {
                            "baseRefName": "main",
                            "body": "body 7",
                            "headRefOid": "head-commit",
                            "headRefName": "jj-stack/seven",
                            "headRepositoryOwner": {"login": "octo-org"},
                            "mergeQueueEntry": {
                                "id": "queue-entry",
                                "position": 3,
                                "estimatedTimeToMerge": 120,
                                "state": "AWAITING_CHECKS",
                                "mergeQueue": {"entries": {"totalCount": 8}},
                                "headCommit": {
                                    "statusCheckRollup": {
                                        "contexts": {
                                            "totalCount": 150,
                                            "checkRunCountsByState": [
                                                {"state": "SUCCESS", "count": 100},
                                                {"state": "QUEUED", "count": 40},
                                                {"state": "FAILURE", "count": 3},
                                            ],
                                            "statusContextCountsByState": [
                                                {"state": "PENDING", "count": 2},
                                                {"state": "SUCCESS", "count": 5},
                                            ],
                                        }
                                    }
                                },
                            },
                            "timelineItems": {
                                "nodes": [
                                    {"reason": "failed_checks", "beforeCommit": {"oid": "tested"}}
                                ]
                            },
                            "id": "PR_7",
                            "number": 7,
                            "state": "OPEN",
                            "statusCheckRollup": {"state": "SUCCESS"},
                            "title": "seven",
                            "url": "https://github.test/octo-org/stacked-prs/pull/7",
                        },
                        "pr_9": {
                            "baseRefName": "jj-stack/base",
                            "body": None,
                            "headRefOid": "head-commit",
                            "headRefName": "jj-stack/nine",
                            "headRepositoryOwner": {"login": "octo-org"},
                            "mergeQueueEntry": None,
                            "id": "PR_9",
                            "number": 9,
                            "state": "MERGED",
                            "title": "nine",
                            "url": "https://github.test/octo-org/stacked-prs/pull/9",
                        },
                        "pr_11": None,
                    }
                },
                # GitHub reports an unresolvable alias as `null` in `data` *and* an error.
                "errors": [
                    {
                        "type": "NOT_FOUND",
                        "path": ["repository", "pr_11"],
                        "message": "Could not resolve to a PullRequest with the number of 11.",
                    }
                ],
            },
            request=request,
        )

    async def run_test() -> tuple[str, str, str | None, bool, str | None, bool]:
        async with _github_client(handler) as client:
            prs = await client.get_prs_by_numbers(
                pr_numbers=(7, 9, 11, *range(100, 124)),
                merge_progress=True,
            )
        pr_7 = prs[7]
        pr_9 = prs[9]
        if pr_7 is None or pr_9 is None:
            raise AssertionError("GraphQL lookup should return both pull requests.")
        queue = pr_7.merge_queue_entry
        assert queue is not None and queue.checks is not None
        assert (queue.position, queue.total, queue.estimated_seconds) == (3, 8, 120)
        assert (queue.checks.total, queue.checks.remaining, queue.checks.failed) == (150, 42, 3)
        assert (pr_7.queue_removal_reason, pr_7.queue_test_commit) == ("failed_checks", "tested")
        return (
            pr_7.head.ref,
            pr_9.state,
            pr_7.head.label,
            pr_7.is_queued,
            pr_7.check_rollup_status,
            prs[11] is None,
        )

    assert asyncio.run(run_test()) == (
        "jj-stack/seven",
        "merged",
        "octo-org:jj-stack/seven",
        True,
        "passed",
        True,
    )
    first_chunk = next(query for query in queries if "pr_7: pullRequest(number: 7)" in query)
    assert "pr_9: pullRequest(number: 9)" in first_chunk
    assert "pr_11: pullRequest(number: 11)" in first_chunk
    assert "mergeQueueEntry" in first_chunk
    assert "estimatedTimeToMerge" in first_chunk
    assert "headCommit" in first_chunk
    assert "checkRunCountsByState" in first_chunk
    assert "ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT" in first_chunk
    assert "statusCheckRollup" in first_chunk
    assert sum(query.count("pullRequest(number:") for query in queries) == 27
    assert len(queries) > 1


def test_github_client_observes_exact_and_suffix_matched_branch_targets() -> None:
    suffix_queries: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/graphql"
        payload = json.loads(request.content.decode("utf-8"))
        query = payload["query"]
        if "BranchTargetsBySuffix" in query:
            suffix_queries.append(query)
            variables = payload["variables"]
            assert variables["owner"] == "octo-org"
            assert variables["repo"] == "stacked-prs"
            assert variables["suffix_0"] == "-aaaaaaaa"
            assert variables["ref_prefix"] == "refs/heads/jj-stack/"
            assert "query: $suffix_0" in query
            assert "refPrefix: $ref_prefix" in query
            if "after: $cursor_0" in query:
                assert variables["cursor_0"] == "page-1"
                nodes = [
                    {
                        "name": "old-slug-aaaaaaaa",
                        "prefix": "refs/heads/jj-stack/",
                        "target": {"oid": "old-target"},
                    }
                ]
                page_info = {"endCursor": "page-2", "hasNextPage": False}
            else:
                nodes = [
                    {
                        "name": "contains-aaaaaaaa-elsewhere",
                        "prefix": "refs/heads/jj-stack/",
                        "target": {"oid": "unrelated-target"},
                    }
                ]
                page_info = {"endCursor": "page-1", "hasNextPage": True}
            repo = {
                "suffix_0": {
                    "nodes": nodes,
                    "pageInfo": page_info,
                }
            }
        else:
            assert payload["variables"] == {
                "owner": "octo-org",
                "repo": "stacked-prs",
                "qualified_0": "refs/heads/jj-stack/current",
                "qualified_1": "refs/heads/jj-stack/missing",
            }
            assert "ref(qualifiedName: $qualified_0)" in query
            assert "ref(qualifiedName: $qualified_1)" in query
            repo = {
                "branch_0": {
                    "name": "jj-stack/current",
                    "prefix": "refs/heads/",
                    "target": {"oid": "current-target"},
                },
                "branch_1": None,
            }
        return httpx2.Response(
            200,
            json={"data": {"repository": repo}},
            request=request,
        )

    async def run_test() -> tuple[dict[str, CommitId], dict[str, CommitId]]:
        async with _github_client(handler) as client:
            exact = await client.get_branch_targets(
                branches=("jj-stack/current", "jj-stack/missing"),
            )
            recovered, _ = await client.get_publication_branches_by_suffix(
                branch_prefix="jj-stack/",
                suffixes=("-aaaaaaaa",),
                include_pr_template=False,
            )
        return exact, recovered

    assert asyncio.run(run_test()) == (
        {"jj-stack/current": "current-target"},
        {"jj-stack/old-slug-aaaaaaaa": "old-target"},
    )
    assert len(suffix_queries) == 2


def test_github_client_detects_merge_queue_branch_rule() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["variables"] == {
            "owner": "octo-org",
            "repo": "stacked-prs",
            "branch": "main",
            "qualified": "refs/heads/main",
        }
        return httpx2.Response(
            200,
            json={
                "data": {
                    "repository": {
                        "mergeQueue": None,
                        "ref": {"rules": {"nodes": [{"type": "MERGE_QUEUE"}]}},
                    }
                }
            },
            request=request,
        )

    async def run_test() -> bool:
        async with _github_client(handler) as client:
            return await client.base_branch_uses_merge_queue(branch="main")

    assert asyncio.run(run_test())


@pytest.mark.parametrize(
    ("error_entry", "expected_detail"),
    (
        pytest.param(
            {
                "type": "NOT_FOUND",
                "path": ["repository"],
                "message": (
                    "Could not resolve to a Repository with the name 'octo-org/stacked-prs'."
                ),
            },
            "Could not resolve to a Repository",
            id="not-found-for-the-repository-itself",
        ),
        pytest.param(
            {
                "type": "FORBIDDEN",
                "path": ["repository", "pr_7"],
                "message": "Resource not accessible by personal access token.",
            },
            "Resource not accessible",
            id="another-error-type-on-a-tolerated-path",
        ),
    ),
)
def test_github_client_fails_closed_on_graphql_errors_that_are_not_a_missing_alias(
    error_entry: dict[str, object],
    expected_detail: str,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={"data": {"repository": None}, "errors": [error_entry]},
            request=request,
        )

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.get_prs_by_numbers(pr_numbers=(7,))

    with pytest.raises(GithubClientError) as raised:
        asyncio.run(run_test())

    assert expected_detail in str(raised.value)
    # `is_repo_not_found` keys on NOT_FOUND at the repository path, so only the first row
    # reports it.
    assert raised.value.is_repo_not_found() == (error_entry["type"] == "NOT_FOUND")


def test_github_client_rejects_graphql_payload_missing_repo_data() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/graphql"
        return httpx2.Response(
            200,
            json={"data": {}},
            request=request,
        )

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.get_prs_by_numbers(
                pr_numbers=(7,),
            )

    with pytest.raises(GithubClientError, match="invalid repo data"):
        asyncio.run(run_test())


def test_github_client_rejects_incomplete_pr_connection() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/graphql"
        return httpx2.Response(
            200,
            json={"data": {"repository": {"base_0": {}}}},
            request=request,
        )

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.get_prs_by_base_refs(
                base_refs=("jj-stack/seven",),
            )

    with pytest.raises(GithubClientError, match="invalid repo data: base_0 Field required"):
        asyncio.run(run_test())


def test_github_client_batches_open_pr_lookup_by_head_ref_with_graphql() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/graphql"
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["variables"] == {
            "owner": "octo-org",
            "repo": "stacked-prs",
            "ref_0": "jj-stack/nine",
            "ref_1": "jj-stack/seven",
        }
        assert "headRefName: $ref_0" in payload["query"]
        assert "headRefName: $ref_1" in payload["query"]
        assert "headRepositoryOwner" in payload["query"]
        assert "reviewDecision" in payload["query"]
        assert "mergeStateStatus" in payload["query"]
        assert "states: [OPEN]" in payload["query"]
        return httpx2.Response(
            200,
            json={
                "data": {
                    "repository": {
                        "head_0": {
                            "nodes": [
                                {
                                    "baseRefName": "jj-stack/base",
                                    "body": None,
                                    "headRefOid": "head-commit",
                                    "headRefName": "jj-stack/nine",
                                    "headRepositoryOwner": {"login": "octo-org"},
                                    "id": "PR_9",
                                    "number": 9,
                                    "state": "OPEN",
                                    "title": "nine",
                                    "url": "https://github.test/octo-org/stacked-prs/pull/9",
                                }
                            ]
                        },
                        "head_1": {
                            "nodes": [
                                {
                                    "baseRefName": "main",
                                    "body": "body 7",
                                    "headRefOid": "head-commit",
                                    "headRefName": "jj-stack/seven",
                                    "headRepositoryOwner": {"login": "octo-org"},
                                    "id": "PR_7",
                                    "number": 7,
                                    "reviewDecision": "APPROVED",
                                    "state": "OPEN",
                                    "title": "seven",
                                    "url": "https://github.test/octo-org/stacked-prs/pull/7",
                                }
                            ]
                        },
                    }
                }
            },
            request=request,
        )

    async def run_test() -> tuple[str, str, str | None, str | None]:
        async with _github_client(handler) as client:
            prs = await client.get_open_prs_by_head_refs(
                head_refs=("jj-stack/seven", "jj-stack/nine"),
            )
        pr_7 = prs["jj-stack/seven"][0]
        pr_9 = prs["jj-stack/nine"][0]
        return (
            pr_7.head.ref,
            pr_9.state,
            pr_7.head.label,
            pr_7.review_decision,
        )

    assert asyncio.run(run_test()) == (
        "jj-stack/seven",
        "open",
        "octo-org:jj-stack/seven",
        "approved",
    )


def test_github_client_paginates_comments_and_skips_unavailable_revisions() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/graphql"
        payload = json.loads(request.content.decode("utf-8"))
        # The second request carries the cursor the first page returned.
        next_page = payload["variables"].get("comments_cursor_7") == "comments-1"
        pr_payload: dict[str, object] = {
            "comments": {
                "nodes": [
                    {
                        "body": (
                            "<!-- jj-stack-overview -->" if next_page else "ordinary comment"
                        ),
                        "databaseId": 71 if next_page else 70,
                    }
                ],
                "pageInfo": {
                    "endCursor": None if next_page else "comments-1",
                    "hasNextPage": not next_page,
                },
            }
        }
        if not next_page:
            pr_payload["timelineItems"] = {
                "filteredCount": 4,
                "nodes": [
                    {
                        "afterCommit": {"oid": "22222222"},
                        "beforeCommit": {"oid": "11111111"},
                    },
                    {
                        "afterCommit": {"oid": "33333333"},
                        "beforeCommit": None,
                    },
                    {
                        "afterCommit": None,
                        "beforeCommit": {"oid": "33333333"},
                    },
                    {
                        "afterCommit": {"oid": "55555555"},
                        "beforeCommit": {"oid": "44444444"},
                    },
                ],
            }
        return httpx2.Response(
            200,
            json={
                "data": {
                    "repository": {
                        "pr_7": pr_payload,
                    }
                }
            },
            request=request,
        )

    async def run_test() -> tuple[int | None, list[tuple[int, str, str, bool]]]:
        async with _github_client(handler) as client:
            comments, revisions = await client.find_issue_comments_and_revisions(
                body_markers=("<!-- jj-stack-overview -->",),
                pr_numbers=(7,),
                revision_limit=7,
            )
        comment = comments["<!-- jj-stack-overview -->"][7]
        return (
            comment.id if comment is not None else None,
            [
                (
                    revision.version,
                    revision.before_commit_id,
                    revision.commit_id,
                    revision.is_current,
                )
                for revision in revisions[7]
            ],
        )

    assert asyncio.run(run_test()) == (
        71,
        [
            (2, "11111111", "22222222", False),
            (5, "44444444", "55555555", True),
        ],
    )


@pytest.mark.parametrize("truncated", [False, True])
def test_github_client_filters_batched_head_lookup_results_to_repo_owner(truncated: bool) -> None:
    def _node(number: int, owner: str) -> dict[str, object]:
        return {
            "baseRefName": "main",
            "body": "body",
            "headRefOid": "head-commit",
            "headRefName": "jj-stack/seven",
            "headRepositoryOwner": {"login": owner},
            "id": f"PR_{number}",
            "number": number,
            "state": "OPEN",
            "title": f"pr {number}",
            "url": f"https://github.test/octo-org/stacked-prs/pull/{number}",
        }

    def handler(request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["variables"] == {
            "owner": "octo-org",
            "repo": "stacked-prs",
            "ref_0": "jj-stack/seven",
        }
        # GitHub returns fork pull requests on a same-named branch too, oldest first, and
        # truncates the page to `first` before jj-stack can filter by head owner.
        first = int(payload["query"].partition("first:")[2].partition(",")[0])
        nodes = [
            _node(5, "fork-user"),
            _node(6, "other-fork-user"),
            _node(7, "octo-org"),
        ]
        page = {"nodes": nodes[:first], "pageInfo": {"hasNextPage": truncated}}
        return httpx2.Response(
            200,
            json={"data": {"repository": {"head_0": page}}},
            request=request,
        )

    async def run_test() -> list[int]:
        async with _github_client(handler) as client:
            prs = await client.get_open_prs_by_head_refs(
                head_refs=("jj-stack/seven",),
            )
        return [pr.number for pr in prs["jj-stack/seven"]]

    if truncated:
        with pytest.raises(GithubClientError, match="incomplete list"):
            asyncio.run(run_test())
    else:
        assert asyncio.run(run_test()) == [7]


@pytest.mark.parametrize(
    ("body", "expected_reason"),
    (
        pytest.param(
            {
                "message": "Validation Failed",
                "errors": [
                    {
                        "resource": "Label",
                        "code": "invalid",
                        "message": "Label x is not a valid name.",
                    }
                ],
            },
            "request failed (GitHub 422: Validation Failed: Label x is not a valid name.)",
            id="quotes-githubs-json-explanation",
        ),
        pytest.param(
            "<html><body>Blocked by proxy</body></html>",
            "request failed (GitHub 422)",
            id="ignores-a-body-that-is-not-githubs-json",
        ),
    ),
)
def test_github_client_quotes_githubs_own_explanation_for_a_refusal(
    body: dict[str, object] | str,
    expected_reason: str,
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if isinstance(body, str):
            return httpx2.Response(422, request=request, text=body)
        return httpx2.Response(422, request=request, json=body)

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.add_labels(issue_number=1, labels=["x"])

    with pytest.raises(GithubClientError) as raised:
        asyncio.run(run_test())

    assert raised.value.user_facing_reason() == expected_reason


def test_user_facing_reason_reports_auth_failure_for_401() -> None:
    error = GithubClientError("GitHub request failed: 401", status_code=401)

    assert (
        error.user_facing_reason()
        == "authentication failed - check GITHUB_TOKEN, GH_TOKEN, or your gh login"
    )


@pytest.mark.parametrize(
    ("headers", "expected_reason"),
    (
        pytest.param(
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "+3600"},
            "GitHub primary rate limit reached, resets in about 60 min - rerun later",
            id="primary-limit-from-the-remaining-header",
        ),
        pytest.param(
            {"Retry-After": "60"},
            "GitHub secondary rate limit reached, resets in about 1 min - rerun later",
            id="secondary-limit-from-retry-after",
        ),
    ),
)
def test_github_client_reports_an_exhausted_rate_limit_as_a_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    expected_reason: str,
) -> None:
    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    resolved = {
        name: (str(int(time.time()) + int(value[1:])) if value.startswith("+") else value)
        for name, value in headers.items()
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        # A body that says nothing about rate limits: the retry loop reads the headers, so
        # the diagnostic has to read the same verdict rather than the prose.
        return httpx2.Response(
            403,
            headers=resolved,
            json={"message": "Forbidden"},
            request=request,
        )

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.get_repo()

    with pytest.raises(GithubClientError) as raised:
        asyncio.run(run_test())

    assert raised.value.user_facing_reason() == expected_reason


def test_github_client_reports_a_permissions_403_as_access_denied() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        # GitHub sends the quota headers on nearly every response, this one included, so a
        # rate-limit verdict must not be read from their mere presence.
        return httpx2.Response(
            403,
            headers={
                "X-RateLimit-Limit": "5000",
                "X-RateLimit-Remaining": "4998",
                "X-RateLimit-Reset": str(int(time.time()) + 3600),
            },
            json={"message": "Resource not accessible by personal access token"},
            request=request,
        )

    async def run_test() -> None:
        async with _github_client(handler) as client:
            await client.get_repo()

    with pytest.raises(GithubClientError) as raised:
        asyncio.run(run_test())

    assert (
        raised.value.user_facing_reason()
        == "access denied - check that your token can access the repo"
    )
    # Waiting cannot fix a permissions failure, so it must not be retried either.
    assert attempts == 1


def _delete_overview_comment(status: int) -> bool:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert (request.method, request.url.path) == (
            "DELETE",
            "/repos/octo-org/stacked-prs/issues/comments/17",
        )
        return httpx2.Response(status, json={"message": "refused"}, request=request)

    async def run() -> bool:
        async with _github_client(handler) as client:
            return await delete_stack_overview_comment(comment_id=17, github_client=client)

    return asyncio.run(run())


def test_overview_comment_deletion_accepts_a_missing_comment_and_fails_otherwise() -> None:
    """A comment removed out of band after planning is done; other refusals stop the caller."""

    assert _delete_overview_comment(204) is True
    assert _delete_overview_comment(404) is False
    with pytest.raises(CliError, match="Could not delete stack overview comment #17"):
        _delete_overview_comment(403)
