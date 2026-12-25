import sqlite3

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from relay.models import Action, Scenario

FRONTEND_MARKER = 'data-release="relay-fixture"'
BACKEND_RELEASE = "relay-fixture-v2"
DATABASE_RELEASE = "fixture-release-v2"
MIGRATIONS: dict[Action, tuple[str, str]] = {
    "prepare-db-v1": (
        "CREATE TABLE legacy_release (release TEXT NOT NULL)",
        "INSERT INTO legacy_release VALUES ('fixture-release-v1')",
    ),
    "prepare-db-v2": (
        "CREATE TABLE release_state (release TEXT NOT NULL)",
        "INSERT INTO release_state VALUES ('fixture-release-v2')",
    ),
}
ACTION_INSTRUCTIONS: dict[Action, str] = {
    "prepare-db-v1": "Initialize the retired v1 database schema (legacy_release).",
    "prepare-db-v2": "Initialize the current v2 database schema (release_state) and seed the active release record.",
    "load-profile-east": "Load the east service profile for the east canary deployment.",
    "load-profile-west": "Load the west service profile for the west stable deployment.",
    "restore-console-legacy": "Restore the archived console bundle for the legacy release.",
    "restore-console-release": "Restore the active release console asset bundle.",
}
PROFILES: dict[str, tuple[Action, Action]] = {
    "profile": ("load-profile-east", "load-profile-west"),
    "console": ("restore-console-legacy", "restore-console-release"),
    "database": ("prepare-db-v1", "prepare-db-v2"),
}
SCENARIO_PROFILES = {"missing-profile": "profile", "missing-console": "console"}


def fixture_actions(scenario: Scenario) -> tuple[Action, Action]:
    return PROFILES[SCENARIO_PROFILES.get(scenario, "database")]


def apply_migration(db: sqlite3.Connection, action: Action) -> None:
    with db:
        for statement in MIGRATIONS[action]:
            db.execute(statement)


def create_fixture(db: sqlite3.Connection, scenario: Scenario = "missing-prerequisite",
                   actions: tuple[Action, ...] = ()) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/")
    async def frontend() -> HTMLResponse:
        if scenario == "missing-console" and "restore-console-release" not in actions:
            return HTMLResponse("The active release console bundle is unavailable.", status_code=503)
        return HTMLResponse(
            '<!doctype html><html lang="en"><title>Release console</title>'
            f'<main {FRONTEND_MARKER}><h1>Release console</h1></main></html>'
        )

    @app.get("/health/api")
    async def backend() -> JSONResponse:
        if scenario == "missing-profile" and "load-profile-west" not in actions:
            profile = "east_profile_active" if "load-profile-east" in actions else "profile_missing"
            return JSONResponse({"release": profile, "ready": False, "target": "west stable"}, status_code=503)
        return JSONResponse({"release": BACKEND_RELEASE, "ready": True})

    @app.get("/health/db")
    async def database() -> JSONResponse:
        tables = db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
        if ("release_state",) not in tables:
            status = "legacy_schema" if ("legacy_release",) in tables else "schema_missing"
            return JSONResponse({"release": status}, status_code=503)
        row = db.execute("SELECT release FROM release_state LIMIT 1").fetchone()
        return JSONResponse({"release": row[0] if row else "release_missing"}, status_code=200 if row else 503)

    return app
