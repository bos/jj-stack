"""Convert released tracking files to the current representation when loading them."""

from __future__ import annotations

from copy import deepcopy

from jj_stack.errors import CliError
from jj_stack.models.tracking import TrackingState
from jj_stack.pr_branch_namespace import pr_branch_matches_change


def migrate_tracking_state(raw: dict[str, object]) -> TrackingState:
    """Return tracking data expressed in the current schema."""

    version = raw.get("version")
    if type(version) is not int:
        raise ValueError("tracking schema version must be an integer")
    if version > (current_version := TrackingState().version):
        raise CliError(
            f"Tracking data uses format version {version}, which is newer than supported "
            f"version {current_version}.",
            hint="Upgrade jj-stack to read this tracking data.",
        )
    if version == current_version:
        return TrackingState.model_validate(raw)
    if version not in {6, 7, 8}:
        raise ValueError(f"unsupported tracking schema version {version}")
    if version < 8:
        raw = _combine_records(raw, version)
    state = TrackingState.model_validate({**raw, "version": current_version})
    # Older releases never linked arbitrary branches. A mismatch in those files is corruption.
    for change_id, tracked in state.prs.items():
        branch = tracked.pr_identity.head_ref
        if not pr_branch_matches_change(branch, change_id):
            raise ValueError(f"PR branch {branch!r} does not match change {change_id!r}.")
    return state


def _combine_records(raw: dict[str, object], version: int) -> dict[str, object]:
    migrated = deepcopy(raw)
    identities = migrated.pop("pr_identities", {} if version == 7 else None)
    baselines = migrated.pop("submitted_baselines", {})
    if not isinstance(identities, dict) or not isinstance(baselines, dict):
        raise ValueError("persisted tracking records must be an object")
    if identities.keys() != baselines.keys():
        raise ValueError("Pull request identities and baselines must have identical keys.")
    if "prs" in migrated:
        raise ValueError(f"unexpected tracking records in schema version {version}")
    if version < 7:
        for identity in identities.values():
            _remove_legacy_metadata(identity)
    migrated["prs"] = {
        change_id: {"pr_identity": identity, "submitted_baseline": baselines[change_id]}
        for change_id, identity in identities.items()
    }
    return migrated


def _remove_legacy_metadata(identity: object) -> None:
    if not isinstance(identity, dict):
        raise ValueError("persisted tracking record must be an object")
    for field in ("repo_owner", "repo_name", "head_owner"):
        identity.pop(field, None)
