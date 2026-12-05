"""Durable App credentials and installations."""

import json
from dataclasses import asdict
from datetime import datetime

from blizzard_mock.forge.domain.apps import DEFAULT_TOKEN_LIFETIME, MockApp, MockInstallation, MockToken
from blizzard_mock.forge.internal.sqlite.database import Database


class SQLiteAppRegistry:
    def __init__(self, db: Database) -> None:
        self.db = db

    def put_app(self, app: MockApp) -> None:
        self.db.put("app", "", app.app_id, json.dumps(asdict(app)))

    def get_app(self, app_id: int) -> MockApp | None:
        v = self.db.get("app", "", app_id)
        return MockApp(**json.loads(v)) if v is not None else None

    def put_installation(self, installation: MockInstallation) -> None:
        d = asdict(installation)
        d["repositories"] = sorted(d["repositories"])
        d["suspended_at"] = d["suspended_at"].isoformat() if d["suspended_at"] else None
        self.db.put("installation", "", installation.installation_id, json.dumps(d))

    def get_installation(self, installation_id: int) -> MockInstallation | None:
        v = self.db.get("installation", "", installation_id)
        if v is None:
            return None
        d = json.loads(v)
        d["repositories"] = set(d["repositories"])
        d["suspended_at"] = datetime.fromisoformat(d["suspended_at"]) if d["suspended_at"] else None
        return MockInstallation(**d)

    def delete_installation(self, installation_id: int) -> bool:
        with self.db.transaction():
            exists = self.get_installation(installation_id) is not None
            self.db.delete("installation", "", installation_id)
            return exists

    def put_token(self, token: MockToken) -> None:
        d = asdict(token)
        d["expires_at"] = d["expires_at"].isoformat() if d["expires_at"] else None
        self.db.put("token", "", token.value, json.dumps(d))

    def get_token(self, value: str) -> MockToken | None:
        v = self.db.get("token", "", value)
        if v is None:
            return None
        d = json.loads(v)
        d["scopes"] = tuple(d["scopes"])
        d["expires_at"] = datetime.fromisoformat(d["expires_at"]) if d["expires_at"] else None
        return MockToken(**d)

    def installation_tokens(self, installation_id: int) -> list[MockToken]:
        return [
            t
            for _, key, _ in self.db.rows("token")
            if (t := self.get_token(key)) is not None and t.installation_id == installation_id
        ]

    def token_lifetime(self) -> int:
        return int(self.db.get("app_config", "", "lifetime") or DEFAULT_TOKEN_LIFETIME)

    def set_token_lifetime(self, seconds: int) -> None:
        self.db.put("app_config", "", "lifetime", str(seconds))

    def clear(self) -> None:
        with self.db.transaction():
            for f in ("app", "installation", "token", "app_config"):
                self.db.delete(f)
