from pathlib import Path

from blizzard_mock.forge.domain.models import CheckRun
from blizzard_mock.forge.domain.statuses import StatusSpec
from blizzard_mock.forge.internal.sqlite.check_store import SQLiteCheckRunStore
from blizzard_mock.forge.internal.sqlite.database import Database
from blizzard_mock.forge.internal.sqlite.status_store import SQLiteStatusStore


def test_reopen_and_reset(tmp_path: Path) -> None:
    db = Database(tmp_path)
    checks = SQLiteCheckRunStore(db)
    statuses = SQLiteStatusStore(db)
    checks.replace_all("repo", "empty", [])
    run = CheckRun(id=1, name="ci", status="in_progress", head_sha="sha")
    checks.put("repo", "sha", run)
    statuses.replace(
        "repo", "sha", [StatusSpec(context="ci", state="pending"), StatusSpec(context="ci", state="success")]
    )
    statuses.set_read_error("repo", "sha", 503)
    db.close()

    db = Database(tmp_path)
    checks = SQLiteCheckRunStore(db)
    statuses = SQLiteStatusStore(db)
    assert checks.runs("repo", "missing") is None
    assert checks.runs("repo", "empty") == []
    assert checks.runs("repo", "sha") == [run]
    assert [s.id for s in statuses.history("repo", "sha")] == [2, 1]
    assert statuses.read_error("repo", "sha") == 503
    statuses.clear_all()
    statuses.replace("repo", "sha", [StatusSpec(context="ci", state="success")])
    assert statuses.history("repo", "sha")[0].id == 3
    statuses.reset()
    statuses.replace("repo", "sha", [StatusSpec(context="ci", state="success")])
    assert statuses.history("repo", "sha")[0].id == 1
    checks.clear_all()
    assert checks.runs("repo", "empty") is None
    db.close()
