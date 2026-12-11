import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from nimbus.common import APIError, DropResponse, Handler, checked_name, checked_text, fixture, serve


SERVICE_IDS = {"upload", "search", "auth"}
PRIORITIES = {"P1", "P2", "P3"}


def validate_ticket(payload):
    if set(payload) != {"service_id", "subject", "description", "priority"}:
        raise APIError(422, "Неверные поля обращения.")
    if payload["service_id"] not in sorted(SERVICE_IDS) or payload["priority"] not in sorted(PRIORITIES):
        raise APIError(422, "Неизвестный сервис или приоритет.")
    return {
        **payload,
        "subject": checked_text(payload["subject"], 160),
        "description": checked_text(payload["description"], 2000),
    }


class Store:
    def __init__(self, path):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS created (
                    workspace TEXT, tenant TEXT, owner TEXT, key TEXT,
                    id TEXT UNIQUE, digest TEXT, data TEXT,
                    PRIMARY KEY (workspace, tenant, owner, key)
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, principal, key, payload):
        owner = principal["workspace"], principal["tenant_id"], principal["user_id"]
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT digest, data FROM created WHERE workspace=? AND tenant=? AND owner=? AND key=?",
                (*owner, key),
            ).fetchone()
            if row:
                if row[0] != digest:
                    raise APIError(409, "Ключ записи уже связан с другим содержимым.")
                return json.loads(row[1]), False
            ticket = dict(payload, ticket_id=f"T-{uuid.uuid4().hex[:16]}", status="open",
                          tenant_id=owner[1], user_id=owner[2])
            db.execute("INSERT INTO created VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (*owner, key, ticket["ticket_id"], digest, json.dumps(ticket)))
            return ticket, True

    def get(self, workspace, ticket_id):
        with self.connect() as db:
            row = db.execute("SELECT data FROM created WHERE workspace=? AND id=?",
                             (workspace, ticket_id)).fetchone()
        return json.loads(row[0]) if row else None

    def created(self, workspace):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT data FROM created WHERE workspace=? ORDER BY id", (workspace,)
            )]


class DomainHandler(Handler):
    def route(self, path):
        if path == ["health"] and self.command == "GET":
            with self.store.connect() as db:
                db.execute("SELECT 1 FROM created LIMIT 1").fetchone()
            return self.write_json({"ok": True})
        principal = self.principal()
        if (self.command == "GET" and principal["workspace"] != "live"
                and self.headers.get("X-Fault") == "tool_http_503" and path[0] in ("account", "status", "tickets")):
            raise APIError(503, "Моделируемая ошибка предметного сервиса.")
        state = fixture()
        account = next(x for x in state["accounts"] if x["tenant_id"] == principal["tenant_id"])
        if path == ["account"] and self.command == "GET":
            return self.write_json(account)
        if len(path) == 2 and path[0] == "status" and self.command == "GET":
            if path[1] not in SERVICE_IDS:
                raise APIError(422, "Неизвестный идентификатор сервиса.")
            result = next((x for x in state["service_statuses"]
                           if x["service_id"] == path[1] and x["region"] == account["region"]), None)
            if result is None:
                raise APIError(404, "Статус сервиса отсутствует.")
            return self.write_json(result)
        if len(path) == 2 and path[0] == "tickets" and self.command == "GET":
            ticket = self.store.get(principal["workspace"], path[1]) or next(
                (x for x in state["tickets"] if x["ticket_id"] == path[1]), None
            )
            if (not ticket or ticket["tenant_id"] != principal["tenant_id"]
                    or (principal["role"] != "operator" and ticket["user_id"] != principal["user_id"])):
                raise APIError(404, "Обращение недоступно.")
            return self.write_json(ticket)
        if path == ["tickets"] and self.command == "POST":
            key = checked_name(self.headers.get("Idempotency-Key"))
            payload = validate_ticket(self.read_json())
            ticket, created = self.store.create(principal, key, payload)
            if (created and principal["workspace"] != "live"
                    and self.headers.get("X-Fault") == "lost_write_response_once"):
                raise DropResponse()
            return self.write_json(ticket, 201 if created else 200)
        if path == ["lab", "tickets"] and self.command == "GET":
            self.administrator()
            if principal["workspace"] == "live":
                raise APIError(403, "Для проверки нужна изолированная область.")
            return self.write_json(self.store.created(principal["workspace"]))
        raise APIError(404, "Маршрут не найден.")


if __name__ == "__main__":
    DomainHandler.store = Store(os.environ.get("NIMBUS_DOMAIN_DB", "var/domain.sqlite3"))
    serve(DomainHandler, int(os.environ.get("PORT", "8081")))
