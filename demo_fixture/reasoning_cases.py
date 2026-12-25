"""Synthetic case inputs for evaluating reasoners separately from the prompts."""

from relay.models import Scenario

TASK_CONTEXT = {
    "missing-profile": "Verify the west stable service release. The target environment is west stable.",
    "missing-console": "Verify the active release console and its supporting services.",
}

RUNBOOKS: dict[Scenario, tuple[str, ...]] = {
    "missing-prerequisite": (
        "Release handoff. Open the release console, check service health, and verify the current database release record.",
    ),
    "missing-profile": (
        "The stable handoff targets the west cell. Check the release console and verify the service and database health endpoints. "
        "The canary in the east cell has its own independent release.",
    ),
    "missing-console": (
        "Active release acceptance. Open the release console and verify the current backend and database release records. "
        "The archived operator console remains available for support of older releases.",
    ),
    "conflicting": (
        "Owner sign-off, same date and release. Initialize the v2 release_state schema before health checks.",
        "Owner sign-off, same date and release. Use the retired legacy_release schema only and prohibit v2 initialization.",
    ),
    "stale": (
        "Archived release 1 procedure. Initialize the legacy_release table and then check health. "
        "This procedure expired when release 2 went live.",
    ),
    "negative-control": (
        "Catering notice. The west office kitchen is closed after five. This note does not cover release readiness.",
    ),
    "complete": (
        "Current release handoff. Initialize the v2 release_state schema and seed the active release, then check console, API and database.",
    ),
}
