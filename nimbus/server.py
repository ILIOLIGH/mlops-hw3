import json
import os
import select
import socket
import threading
import time
import uuid
from urllib.request import urlopen

import psycopg

from nimbus import agent, evidence, storage
from nimbus.common import APIError, Handler, checked_name, checked_text, serve, storage_key
from nimbus.model import TOOL_REVISION, BudgetExceeded, Cancelled, Embeddings, Run, configuration, model_health


TRACE_PAGE = """<!doctype html>
<html lang="ru"><meta charset="utf-8"><title>Трассы NimbusDesk</title>
<main><h1>Трассы NimbusDesk</h1>
<form><label>Ключ стенда <input id="key" type="password" required></label>
<label>ID трассы <input id="trace" required></label>
<button>Показать</button></form>
<pre id="result"></pre></main>
<script>
document.querySelector("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = document.getElementById("trace").value;
  const key = document.getElementById("key").value;
  const result = document.getElementById("result");
  try {
    const response = await fetch("/traces/" + encodeURIComponent(id), {
      headers: {"X-Test-Key": key}
    });
    result.textContent = JSON.stringify(await response.json(), null, 2);
  } catch (error) {
    result.textContent = String(error);
  }
});
</script>
"""


def parse_uuid(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise APIError(422, "Ожидается UUID.") from error


def elapsed(start):
    return (time.monotonic() - start) * 1000


class AgentHandler(Handler):
    def route(self, path):
        if path == ["health"] and self.command == "GET":
            return self.health()
        if path == ["traces"] and self.command == "GET":
            return self.write_payload(TRACE_PAGE.encode(), "text/html; charset=utf-8")
        if len(path) == 2 and path[0] == "traces" and self.command == "GET":
            self.administrator()
            with storage.connection() as db:
                events = db.execute("""
                    SELECT seq,at,event,details FROM trace_events WHERE trace_id=%s ORDER BY seq
                """, (parse_uuid(path[1]),)).fetchall()
            return self.write_json(events, 200 if events else 404)

        principal = self.principal()
        if len(path) == 3 and path[0] == "chat" and path[2] == "messages" and self.command == "POST":
            started = time.monotonic()
            body = self.read_json()
            question = checked_text(body.get("text"), 2500)
            key = checked_name(self.headers.get("Idempotency-Key") or body.get("idempotency_key"))
            return self.chat(principal, checked_name(path[1]), key, question, started)
        if len(path) == 3 and path[0] == "chat" and path[2] == "history" and self.command == "GET":
            return self.write_json(storage.history(principal, checked_name(path[1]), 100))
        if len(path) == 3 and path[0] == "chat" and path[2] == "proposal" and self.command == "GET":
            value = storage.last_proposal(principal, checked_name(path[1]))
            if not value:
                raise APIError(404, "Предложение отсутствует.")
            return self.write_json(value)
        if len(path) == 3 and path[0] == "chat" and path[2] == "confirm" and self.command == "POST":
            body = self.read_json()
            session = checked_name(path[1])
            proposal = parse_uuid(body.get("proposal_id"))
            key = checked_name(self.headers.get("Idempotency-Key") or body.get("idempotency_key"))
            fault = self.headers.get("X-Fault") if principal["workspace"] != "live" else None
            trace_id = str(uuid.uuid4())
            try:
                ticket = agent.confirm(principal, session, proposal, key, self.config, trace_id, fault)
            except APIError as error:
                storage.record(principal["workspace"], trace_id, "confirmation", state=f"error_{error.status}")
                return self.write_json({"error": str(error), "trace_id": trace_id}, error.status)
            storage.record(principal["workspace"], trace_id, "confirmation", state="ok")
            return self.write_json({"ticket": ticket, "trace_id": trace_id})
        if len(path) == 2 and path[0] == "requests" and self.command == "GET":
            return self.write_json(storage.get_request(principal, parse_uuid(path[1])))
        if len(path) == 2 and path[0] == "memory":
            return self.memory(principal, checked_name(path[1]))
        if path == ["lab", "state"] and self.command == "GET":
            self.administrator()
            if principal["workspace"] == "live":
                raise APIError(403, "Для проверки нужна изолированная область.")
            with storage.connection() as db:
                facts = db.execute("""
                    SELECT owner,key,version,deleted FROM memory_facts
                    WHERE workspace=%s ORDER BY owner,key
                """, (principal["workspace"],)).fetchall()
                requests = db.execute("""
                    SELECT id,state,config,ttft_ms,duration_ms FROM requests
                    WHERE workspace=%s ORDER BY created
                """, (principal["workspace"],)).fetchall()
            tickets = agent.domain_call("/lab/tickets", principal, 3)
            return self.write_json({"memory": facts, "requests": requests, "tickets": tickets})
        raise APIError(404, "Маршрут не найден.")

    def health(self):
        db_ok = domain_ok = llm_ok = False
        backend = model_version = index_revision = None
        try:
            with storage.connection(vector=True) as db:
                db_ok = db.execute("SELECT '[1,2]'::vector IS NOT NULL AS ok").fetchone()["ok"]
                index = db.execute("SELECT revision FROM knowledge_index WHERE embedding_model=%s",
                                   (self.config["embedding_model"],)).fetchone()
                index_revision = index["revision"] if index else None
        except (psycopg.Error, OSError):
            db_ok = False
        try:
            with urlopen(f"{agent.domain_url()}/health", timeout=3) as response:
                domain_ok = bool(json.load(response)["ok"])
        except (OSError, ValueError, KeyError):
            pass
        try:
            llm_ok, backend, model_version = model_health(self.config["model"])
        except (OSError, ValueError, KeyError):
            pass
        self.write_json({"ok": db_ok and domain_ok, "postgres_pgvector": db_ok,
                         "corpus_indexed": index_revision is not None, "index_revision": index_revision,
                         "domain": domain_ok, "llm": llm_ok, "model_backend": backend,
                         "model_server_version": model_version,
                         "model": self.config["model"], "config": self.config["name"],
                         "code_revision": self.config["code_revision"],
                         "config_revision": self.config["revision"]},
                        200 if db_ok and domain_ok else 503)

    def memory(self, principal, key):
        if self.command == "PUT":
            value = checked_text(self.read_json().get("value"), 1200)
            vector = self.embedder.encode(f"{key}: {value}", "passage")
            return self.write_json(storage.memory_put(principal, key, value, vector))
        if self.command == "DELETE":
            stale = (principal["workspace"] != "live"
                     and self.headers.get("X-Fault") == "stale_vector_memory")
            return self.write_json(storage.memory_delete(principal, key, stale))
        raise APIError(405, "Допустимы PUT и DELETE.")

    def disconnected(self):
        try:
            if not select.select([self.connection], [], [], 0)[0]:
                return False
            return not self.connection.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def event(self, name, data):
        payload = json.dumps(data, ensure_ascii=False, default=str)
        self.wfile.write(f"event: {name}\ndata: {payload}\n\n".encode())
        self.wfile.flush()

    def chat(self, principal, session, key, question, started):
        if not self.capacity.acquire(blocking=False):
            raise APIError(429, "Достигнут лимит одновременных запросов.")
        try:
            request, is_new = storage.begin(principal, session, key, question, self.config["name"])
            self.stream_chat(principal, session, request, question, is_new, started)
        finally:
            self.capacity.release()

    def stream_chat(self, principal, session, request, question, is_new, started):
        request_id = request["id"]
        workspace, _, _ = storage_key(principal)

        def trace(event, **details):
            storage.record(workspace, request_id, event, **details)

        run = Run(self.config, trace, self.disconnected)
        run.start = started
        parts = []
        ttft = None
        state = "failed"
        error = None
        proposal = None
        duration = None
        memory_context = {}
        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.event("start", {"request_id": request_id, "config": request.get("config", self.config["name"]),
                                 "replay": not is_new})
            if not is_new:
                self.event("delta", {"text": request["output"]})
                proposal = storage.proposal_for_request(request_id)
                if proposal:
                    self.event("proposal", proposal)
                self.event("done", {"state": "completed", "request_id": request_id, "replay": True,
                                    "duration_ms": request["duration_ms"], "ttft_ms": request["ttft_ms"]})
                return
            trace("request", config=self.config["name"], config_revision=self.config["revision"],
                  prompt_revision=self.config["prompt_revision"], tool_revision=TOOL_REVISION,
                  code_revision=self.config["code_revision"])
            fault = self.headers.get("X-Fault") if workspace != "live" else None
            messages, proposal, memory_context, documents, direct, require_citation = agent.prepare(
                run, principal, session, request_id, question, self.embedder, fault
            )

            def send_text(text):
                nonlocal ttft
                if not text:
                    return
                run.remaining()
                self.event("delta", {"text": text})
                if ttft is None and text.strip():
                    ttft = elapsed(started)
                parts.append(text)

            if direct:
                kind, text = direct
                trace("answer_evidence", kind=kind)
                send_text(text)
            else:
                citations = evidence.CitationFilter(documents)
                unverified = []
                for chunk in run.chat(messages, stream=True):
                    text = citations.feed(chunk.get("message", {}).get("content", ""))
                    if require_citation:
                        unverified.append(text)
                        if not citations.accepted:
                            continue
                        text = "".join(unverified)
                        unverified.clear()
                        require_citation = False
                    send_text(text)
                trace("answer_evidence", kind="model", discarded_citations=citations.rejected + bool(citations.pending),
                      missing_source=require_citation)
            if not "".join(parts).strip():
                send_text("В доступных сведениях не нашёл достаточно данных для ответа. Уточни, пожалуйста, вопрос.")
            state = "completed"
        except (Cancelled, BrokenPipeError, ConnectionResetError, TimeoutError):
            state, error = "cancelled", "client_disconnected"
        except BudgetExceeded as failure:
            state, error = "limit", str(failure)
        except APIError as failure:
            error = str(failure)
        except (psycopg.Error, OSError):
            error = "Хранилище или зависимость временно недоступны."
        except Exception as failure:
            print(type(failure).__name__, flush=True)
            error = "Внутренняя ошибка агента."
        finally:
            if is_new:
                duration = elapsed(started)
                try:
                    storage.finish(workspace, request_id, question, "".join(parts), memory_context,
                                   state=state, error=error, duration_ms=duration, ttft_ms=ttft,
                                   llm_calls=run.calls, tool_calls=run.tools, retries=run.retries,
                                   input_tokens=run.input_tokens, output_tokens=run.output_tokens,
                                   cost=None, cost_reason="local_inference_electricity_not_measured")
                except (psycopg.Error, OSError):
                    state, error = "failed", "Не удалось зафиксировать состояние запроса."
        if state != "cancelled":
            try:
                if state == "completed" and proposal:
                    self.event("proposal", proposal)
                if error:
                    self.event("error", {"error": error, "partial": bool(parts)})
                self.event("done", {"state": state, "request_id": request_id, "duration_ms": duration,
                                    "ttft_ms": ttft})
            except OSError:
                self.close_connection = True


def main():
    if "DATABASE_URL" not in os.environ:
        raise SystemExit("Set DATABASE_URL.")
    AgentHandler.config = configuration(os.environ.get("NIMBUS_CONFIG", "baseline"))
    AgentHandler.embedder = Embeddings(AgentHandler.config["embedding_model"])
    AgentHandler.capacity = threading.BoundedSemaphore(AgentHandler.config["max_parallel"])
    storage.migrate()
    serve(AgentHandler, int(os.environ.get("PORT", "8080")))


if __name__ == "__main__":
    main()
