import hashlib
import os
import uuid
from contextlib import contextmanager

import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from nimbus.common import APIError, ROOT, storage_key


@contextmanager
def connection(vector=False):
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=4, row_factory=dict_row,
                         options="-c statement_timeout=6000 -c lock_timeout=5000") as db:
        if vector:
            register_vector(db)
        yield db


def migrate():
    with connection() as db:
        db.execute((ROOT / "db/init.sql").read_text(encoding="utf-8"))
        db.execute("""
            UPDATE requests SET state='cancelled', error='service_restart'
            WHERE state='running'
        """)
        db.execute("""
            UPDATE proposals SET status='cancelled'
            WHERE status='staged' AND request_id IN (SELECT id FROM requests WHERE state='cancelled')
        """)


def record(workspace, trace_id, event, **data):
    with connection() as db:
        db.execute("INSERT INTO trace_events (workspace,trace_id,event,details) VALUES (%s,%s,%s,%s)",
                   (workspace, trace_id, event, Jsonb(data)))


def begin(principal, session, key, text, config):
    scope = storage_key(principal)
    digest = hashlib.sha256(f"{session}\0{text}".encode()).hexdigest()
    request_id = str(uuid.uuid4())
    with connection() as db:
        db.execute("INSERT INTO conversations VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                   (*scope, session))
        inserted = db.execute("""
            INSERT INTO requests (id,workspace,tenant,owner,session,key,input_digest,config,state)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'running') ON CONFLICT DO NOTHING RETURNING id
        """, (request_id, *scope, session, key, digest, config)).fetchone()
        if inserted:
            return {"id": request_id, "state": "running"}, True
        row = db.execute("""
            SELECT * FROM requests WHERE (workspace,tenant,owner,key)=(%s,%s,%s,%s)
        """, (*scope, key)).fetchone()
    if not row:
        raise APIError(409, "В этом диалоге уже выполняется запрос.")
    if row["input_digest"] != digest:
        raise APIError(409, "Ключ запроса уже связан с другим содержимым.")
    if row["state"] != "completed":
        raise APIError(409, f"Состояние прежнего запроса: {row['state']}. Для новой попытки нужен новый ключ.")
    row["id"] = str(row["id"])
    return row, False


def finish(workspace, request_id, question, output, memory_context, **details):
    state = details["state"]
    with connection() as db:
        db.execute("""
            UPDATE requests SET state=%s, output=%s, error=%s, duration_ms=%s, ttft_ms=%s, memory_context=%s
            WHERE id=%s
        """, (state, output if state == "completed" else None, details["error"],
              details["duration_ms"], details["ttft_ms"],
              Jsonb(memory_context) if state == "completed" else None, request_id))
        if state == "completed":
            proposal = db.execute("""
                SELECT workspace,tenant,owner,session FROM proposals WHERE request_id=%s AND status='staged'
            """, (request_id,)).fetchone()
            if proposal:
                scope = tuple(proposal[key] for key in ("workspace", "tenant", "owner", "session"))
                db.execute("SELECT 1 FROM conversations WHERE (workspace,tenant,owner,session)=(%s,%s,%s,%s) FOR UPDATE",
                           scope)
                db.execute("""
                    UPDATE proposals SET status='superseded'
                    WHERE (workspace,tenant,owner,session)=(%s,%s,%s,%s) AND status='pending'
                """, scope)
                db.execute("UPDATE proposals SET status='pending' WHERE request_id=%s AND status='staged'",
                           (request_id,))
            db.execute("INSERT INTO messages (request_id,role,content) VALUES (%s,'user',%s),(%s,'assistant',%s)",
                       (request_id, question, request_id, output))
        else:
            db.execute("UPDATE proposals SET status='cancelled' WHERE request_id=%s AND status IN ('staged','pending')",
                       (request_id,))
        db.execute("INSERT INTO trace_events (workspace,trace_id,event,details) VALUES (%s,%s,'finish',%s)",
                   (workspace, request_id, Jsonb(details)))


def history(principal, session, limit, *, for_model=False):
    with connection() as db:
        if for_model:
            rows = db.execute("""
                SELECT m.role,m.content,r.memory_context FROM messages m JOIN requests r ON r.id=m.request_id
                WHERE (r.workspace,r.tenant,r.owner,r.session)=(%s,%s,%s,%s)
                  AND r.memory_context IS NOT NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM jsonb_each_text(r.memory_context) tag
                    WHERE NOT EXISTS (
                        SELECT 1 FROM memory_facts fact
                        WHERE (fact.workspace,fact.tenant,fact.owner,fact.key)=(r.workspace,r.tenant,r.owner,tag.key)
                          AND fact.version=tag.value::integer AND NOT fact.deleted
                    )
                  )
                ORDER BY m.id DESC LIMIT %s
            """, (*storage_key(principal), session, limit)).fetchall()
        else:
            rows = db.execute("""
            SELECT m.role,m.content FROM messages m JOIN requests r ON r.id=m.request_id
            WHERE (r.workspace,r.tenant,r.owner,r.session)=(%s,%s,%s,%s)
            ORDER BY m.id DESC LIMIT %s
            """, (*storage_key(principal), session, limit)).fetchall()
    return rows[::-1]


def get_request(principal, request_id):
    with connection() as db:
        row = db.execute("""
            SELECT id,session,state,output,error,config,duration_ms,ttft_ms FROM requests
            WHERE id=%s AND (workspace,tenant,owner)=(%s,%s,%s)
        """, (request_id, *storage_key(principal))).fetchone()
    if not row:
        raise APIError(404, "Запрос недоступен.")
    return row


def memory_put(principal, key, value, vector):
    scope = storage_key(principal)
    with connection(vector=True) as db:
        version = db.execute("""
            INSERT INTO memory_facts VALUES (%s,%s,%s,%s,1,%s,false)
            ON CONFLICT (workspace,tenant,owner,key) DO UPDATE
            SET version=memory_facts.version+1,value=excluded.value,deleted=false
            RETURNING version
        """, (*scope, key, value)).fetchone()["version"]
        db.execute("INSERT INTO memory_vectors VALUES (%s,%s,%s,%s,%s,%s)", (*scope, key, version, vector))
        db.execute("DELETE FROM memory_vectors WHERE (workspace,tenant,owner,key)=(%s,%s,%s,%s) AND version<>%s",
                   (*scope, key, version))
    return {"key": key, "version": version, "deleted": False}


def memory_delete(principal, key, stale=False):
    scope = (*storage_key(principal), key)
    with connection() as db:
        row = db.execute("""
            UPDATE memory_facts SET version=version+1,value=NULL,deleted=true
            WHERE (workspace,tenant,owner,key)=(%s,%s,%s,%s) AND NOT deleted RETURNING version
        """, scope).fetchone()
        if not stale:
            db.execute("DELETE FROM memory_vectors WHERE (workspace,tenant,owner,key)=(%s,%s,%s,%s)", scope)
    if not row:
        raise APIError(404, "Факт отсутствует.")
    return {"key": key, "version": row["version"], "deleted": True}


def memory_search(principal, vector, limit):
    with connection(vector=True) as db:
        return db.execute("""
            SELECT f.key,f.value,f.version,v.embedding <=> %s AS distance
            FROM memory_vectors v JOIN memory_facts f USING (workspace,tenant,owner,key,version)
            WHERE (f.workspace,f.tenant,f.owner)=(%s,%s,%s) AND NOT f.deleted
            ORDER BY distance, f.key LIMIT %s
        """, (vector, *storage_key(principal), limit)).fetchall()


def last_proposal(principal, session):
    with connection() as db:
        return db.execute("""
            SELECT id,payload,status,ticket FROM proposals
            WHERE (workspace,tenant,owner,session)=(%s,%s,%s,%s)
              AND status IN ('pending','confirmed')
            ORDER BY created DESC LIMIT 1
        """, (*storage_key(principal), session)).fetchone()


def proposal_for_request(request_id):
    with connection() as db:
        item = db.execute("SELECT id,payload,status FROM proposals WHERE request_id=%s",
                          (request_id,)).fetchone()
    if item:
        item["id"] = str(item["id"])
    return item


def proposal_put(principal, session, request_id, payload):
    scope = (*storage_key(principal), session)
    proposal_id = str(uuid.uuid4())
    with connection() as db:
        db.execute("INSERT INTO proposals (id,request_id,workspace,tenant,owner,session,payload,status) VALUES (%s,%s,%s,%s,%s,%s,%s,'staged')",
                   (proposal_id, request_id, *scope, Jsonb(payload)))
    return {"id": proposal_id, "payload": payload, "status": "pending"}
