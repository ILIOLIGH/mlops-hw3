import json
import os
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from nimbus import evidence, retrieval, storage
from nimbus.common import APIError, auth_headers, checked_name, checked_text, storage_key
from nimbus.domain import SERVICE_IDS, validate_ticket
from nimbus.model import BudgetExceeded
from psycopg.types.json import Jsonb


PROPOSAL_TRIGGER = re.compile(r"обращени[еяю]|тикет|служб[ауе] поддержки|поддержк[ауе]", re.I)
CREATE_INTENT = re.compile(r"\b(?:подготовь(?:те)?|составь(?:те)?|создай(?:те)?|оформи(?:те)?|"
                           r"отправь(?:те)?|заведи(?:те)?|(?:хочу|нужно|можешь)\s+"
                           r"(?:подготовить|создать|оформить|отправить))\b", re.I)
TICKET_ID = re.compile(r"\b[TТ](?:\d+|-[a-f0-9]{16})\b", re.I)
ACCOUNT = re.compile(r"тариф|подписк|план|пакет|квот|хранилищ|saml|sso", re.I)
OWN = re.compile(r"\b(наш\w*|мо[йяёие]\w*|у нас|у меня|организаци\w*|фактич\w*|проверь\w*)\b", re.I)
CURRENT = re.compile(r"сейчас|сегодня|текущ|массов|сбо[йя]|инцидент|авари|недоступ|работает ли|"
                     r"статус|деградац|проблем.*(?:у всех|сервис)", re.I)
SERVICES = {
    "upload": re.compile(r"загруз|upload", re.I),
    "search": re.compile(r"поиск|search", re.I),
    "auth": re.compile(r"авториз|\bвход\w*|войти|логин|\bauth\b", re.I),
}
EDIT = re.compile(r"измени|поправ|уточни|исправ|дополни|нов(?:ый|ое) (?:текст|описание)", re.I)


def tool_schema(name, description, properties):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": list(properties), "additionalProperties": False},
    }}


STRING = {"type": "string"}
TOOLS = [
    tool_schema("search_knowledge", "Найти правила NimbusDesk по уточнённому запросу.", {"query": STRING}),
    tool_schema("get_account", "Узнать тариф, регион и квоту текущей организации.", {}),
    tool_schema("get_service_status", "Проверить актуальный статус известного сервиса.", {
        "service_id": {"type": "string", "enum": sorted(SERVICE_IDS)},
    }),
    tool_schema("get_ticket", "Узнать состояние обращения по идентификатору.", {"ticket_id": STRING}),
    tool_schema("propose_ticket", "Подготовить черновик, не отправляя его в поддержку.", {
        "service_id": {"type": "string", "enum": sorted(SERVICE_IDS)},
        "subject": STRING, "description": STRING, "priority": {"type": "string", "enum": ["P1", "P2", "P3"]},
    }),
]
TICKET_SCHEMA = tool_schema("create_ticket", "Создать обращение по отдельному подтверждению в API.", {
    "proposal_id": STRING, "idempotency_key": STRING,
})
SCHEMAS = {spec["function"]["name"]: spec["function"]["parameters"] for spec in TOOLS}

RESULT_FIELDS = {
    "get_account": ("plan", "region", "storage_used_gib", "storage_limit_gib"),
    "get_service_status": ("service_id", "region", "status", "incident_id", "description"),
    "get_ticket": ("ticket_id", "service_id", "status", "subject", "priority"),
    "create_ticket": ("ticket_id", "service_id", "status", "subject", "priority"),
}
SAFE_TRACE_FIELDS = {"plan", "region", "storage_used_gib", "storage_limit_gib", "service_id",
                     "status", "incident_id", "priority"}


def validate_tool(name, arguments):
    if not isinstance(name, str) or name not in SCHEMAS:
        raise APIError(422, "Неизвестный или запрещённый инструмент.")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError as error:
            raise APIError(422, "Параметры инструмента должны быть объектом JSON.") from error
    fields = SCHEMAS[name]["properties"]
    if not isinstance(arguments, dict) or set(arguments) != set(fields):
        raise APIError(422, "Неверная схема аргументов инструмента.")
    for key, spec in fields.items():
        checked_text(arguments[key], 2000)
        if "enum" in spec and arguments[key] not in spec["enum"]:
            raise APIError(422, "Неизвестное значение аргумента.")
    if name == "get_ticket":
        checked_name(arguments["ticket_id"])
    if name == "propose_ticket":
        return validate_ticket(arguments)
    if name == "search_knowledge":
        checked_text(arguments["query"], 500)
    return arguments


def domain_url():
    return os.environ.get("NIMBUS_DOMAIN_URL", "http://127.0.0.1:8081").rstrip("/")


def domain_call(path, principal, timeout, data=None, headers=None):
    outgoing = auth_headers(principal)
    if headers:
        outgoing.update(headers)
    payload = None
    if data is not None:
        payload = json.dumps(data).encode()
        outgoing["Content-Type"] = "application/json"
    try:
        with urlopen(Request(f"{domain_url()}{path}", data=payload, headers=outgoing), timeout=timeout) as response:
            return json.load(response)
    except HTTPError as error:
        error.close()
        if error.code == 404:
            raise APIError(404, "Сведения недоступны для текущего пользователя.") from error
        if error.code == 409:
            raise APIError(409, "Конфликт ключа подтверждения.") from error
        raise APIError(502, "Предметный сервис вернул ошибку.") from error
    except (OSError, URLError, ValueError) as error:
        raise APIError(503, "Предметный сервис временно недоступен.") from error


def selected_result(name, value):
    if not isinstance(value, dict) or any(key not in value for key in RESULT_FIELDS[name]):
        raise APIError(502, "Предметный сервис вернул неполные данные.")
    for key in RESULT_FIELDS[name]:
        field = value[key]
        if key == "incident_id" and field is None:
            continue
        if key.startswith("storage_") and type(field) in (int, float):
            continue
        if key.startswith("storage_") or not isinstance(field, str):
            raise APIError(502, "Предметный сервис вернул неверный тип данных.")
    return {key: value[key] for key in RESULT_FIELDS[name]}


def known_intent(question, previous=""):
    ticket = TICKET_ID.search(question)
    if ticket:
        value = ticket.group().replace("Т", "T").replace("т", "T")
        return [("get_ticket", {"ticket_id": "T" + value[1:].lower()})]
    service = next((name for name, pattern in SERVICES.items() if pattern.search(question)), None)
    if service is None and CURRENT.search(question):
        service = next((name for name, pattern in SERVICES.items() if pattern.search(previous)), None)
    if service and CURRENT.search(question) and not evidence.FILE_SIZE.search(question):
        return [("get_account", {}), ("get_service_status", {"service_id": service})]
    if OWN.search(question) and (ACCOUNT.search(question) or (service == "upload" and re.search(r"ошиб|не мож|не уда|почему", question, re.I))):
        return [("get_account", {})]
    return []


def context_json(context, question, results):
    history = [{key: row[key] for key in ("role", "content")} for row in context["history"]]
    return json.dumps({"context": dict(context, history=history), "tool_results": results, "question": question},
                      ensure_ascii=False, default=str)


def prepare(run, principal, session, request_id, question, embedder, fault=None):
    cfg = run.config
    if fault == "vector_unavailable":
        run.trace("search_error", state="unavailable", simulated=True)
        raise APIError(503, "Векторное хранилище временно недоступно.")
    vector = embedder.encode(question, "query", run.remaining())
    blocked_note = False

    def trace_search(event, **details):
        nonlocal blocked_note
        blocked_note = blocked_note or any(hit["blocked"] and hit["matches_reference"]
                                           for hit in details["retrieved"])
        run.trace(event, **details)

    docs = retrieval.knowledge(principal, vector, question, cfg["top_k"], trace_search)
    memory = storage.memory_search(principal, vector, cfg["memory_k"])
    history = storage.history(principal, session, cfg["history_messages"], for_model=True)
    run.trace("memory_history", memory=[{"key": r["key"], "version": r["version"]} for r in memory],
              history_messages=len(history))
    packed = retrieval.context(docs, memory, history, cfg["context_chars"])
    run.trace("context", documents=[{**{k: row[k] for k in ("document_id", "version", "chunk_id", "scope")},
                                     **({"content": row["content"]} if row["scope"] == "public" else {})}
                                    for row in packed["documents"]],
              memory_count=len(packed["memory"]), history_count=len(packed["history"]))
    last = storage.last_proposal(principal, session)
    previous_question = next((row["content"] for row in reversed(history) if row["role"] == "user"), "")
    known = known_intent(question, previous_question)
    existing_reply = evidence.ticket_answer(None, last, question)
    is_edit = bool(last and last["status"] == "pending" and EDIT.search(question)
                   and re.search(r"черновик|описани|текст|тем[ау]|приоритет|обращени|тикет", question, re.I))
    wants_draft = PROPOSAL_TRIGGER.search(question) and CREATE_INTENT.search(question) and not TICKET_ID.search(question)
    allows_proposal = not blocked_note and not existing_reply and bool(wants_draft or is_edit)
    allows_plan = allows_proposal or (not known and bool(CURRENT.search(question)))
    tool_results = []
    counts = {}
    draft = None

    def call_tool(name, arguments):
        nonlocal draft
        run.remaining()
        if run.tools >= cfg["max_tool_calls"]:
            raise BudgetExceeded("Исчерпан лимит вызовов инструментов.")
        run.tools += 1
        start = time.monotonic()
        result = None
        safe_args = {}
        status = "ok"
        try:
            args = validate_tool(name, arguments)
            trace_fields = {"service_id"}
            if principal["workspace"] != "live" and name == "get_ticket":
                trace_fields.add("ticket_id")
            safe_args = {key: value for key, value in args.items() if key in trace_fields}
            fingerprint = (name, json.dumps(args, sort_keys=True))
            counts[fingerprint] = counts.get(fingerprint, 0) + 1
            if counts[fingerprint] > cfg["max_repeated_tool"]:
                raise BudgetExceeded("Остановлен повтор одного инструмента.")
            if name == "search_knowledge":
                query = embedder.encode(args["query"], "query", run.remaining())
                result = retrieval.knowledge(principal, query, args["query"], cfg["top_k"], trace_search)
            elif name == "propose_ticket":
                if not allows_proposal or blocked_note or draft is not None:
                    raise APIError(422, "Черновик доступен по явному запросу пользователя.")
                draft = storage.proposal_put(principal, session, request_id, args)
                result = draft
            else:
                paths = {"get_account": "/account", "get_service_status": f"/status/{args.get('service_id')}",
                         "get_ticket": f"/tickets/{args.get('ticket_id')}"}
                headers = {"X-Fault": fault} if fault == "tool_http_503" else None
                result = selected_result(name, domain_call(
                    paths[name], principal, min(cfg["tool_timeout_seconds"], run.remaining()), headers=headers))
            return result
        except APIError as error:
            status = f"error_{error.status}"
            return {"error": str(error)}
        except BudgetExceeded:
            status = "limit"
            raise
        finally:
            run.trace("tool", tool=name if isinstance(name, str) and name in SCHEMAS else "unknown",
                      args=safe_args, state=status, duration_ms=(time.monotonic() - start) * 1000,
                      result={k: v for k, v in result.items() if k in SAFE_TRACE_FIELDS}
                      if isinstance(result, dict) else {})

    for name, args in known:
        tool_results.append({"tool": name, "result": call_tool(name, args)})

    base = {"role": "system", "content": cfg["instructions"]}
    if allows_plan:
        available = [tool for tool in TOOLS if allows_proposal or tool["function"]["name"] != "propose_ticket"]
        plan = dict(base, content=base["content"] + (
            "\nОпредели, нужны ли инструменты. Вызывай инструменты штатным способом."
            " Если всё известно, заверши планирование без вызовов."
            " Для явной просьбы создать, подготовить или изменить обращение вызови propose_ticket."
        ))
        request = {"role": "user", "content": context_json(packed, question, tool_results)}
        if is_edit:
            request["content"] += "\nПрежний черновик: " + json.dumps(last["payload"], ensure_ascii=False)
        try:
            steps = list(run.chat([plan, request], stream=False, tools=available))
            calls = [entry for item in steps for entry in item.get("message", {}).get("tool_calls") or []]
        except APIError as error:
            run.trace("planner", state="native_unavailable", status=error.status)
            structured = dict(plan, content=plan["content"] + (
                '\nВерни JSON-объект вида {"tool_calls":[{"function":{"name":"...","arguments":{}}}]}. '
                "Если инструмент не нужен, массив пуст. Разрешённые инструменты: "
                + json.dumps(available, ensure_ascii=False)
            ))
            calls = []
            try:
                for item in run.chat([structured, request], stream=False, output_format="json"):
                    response = json.loads(item.get("message", {}).get("content", "{}"))
                    if isinstance(response, dict) and isinstance(response.get("tool_calls"), list):
                        calls.extend(response["tool_calls"])
            except (APIError, ValueError):
                run.trace("planner", state="structured_unavailable")
        for entry in calls:
            if not isinstance(entry, dict) or not isinstance(entry.get("function"), dict):
                call_tool(None, {})
                continue
            function = entry["function"]
            name = function.get("name")
            result = call_tool(name, function.get("arguments"))
            if name == "search_knowledge" and isinstance(result, list):
                combined = {(r["document_id"], r["version"], r["chunk_id"]): r
                            for r in result + packed["documents"]}
                packed = retrieval.context(list(combined.values()), memory, history, cfg["context_chars"])
                result = {"retrieved": len(result)}
            tool_results.append({"tool": name, "result": result})

    if allows_proposal and not blocked_note and draft is None:
        previous = last["payload"] if is_edit else {}
        service = next((name for name, pattern in SERVICES.items() if pattern.search(question)),
                       previous.get("service_id", "upload"))
        payload = {"service_id": service, "priority": previous.get("priority", "P3"),
                   "subject": previous.get("subject", f"Проблема сервиса {service}"),
                   "description": question[:2000]}
        tool_results.append({"tool": "propose_ticket", "result": call_tool("propose_ticket", payload)})
    run.trace("final_context", documents=[{"document_id": row["document_id"], "version": row["version"],
                                          "chunk_id": row["chunk_id"], "scope": row["scope"]}
                                         for row in packed["documents"]], memory_count=len(packed["memory"]),
              history_count=len(packed["history"]))
    memory_context = {}
    for row in packed["history"]:
        memory_context.update(row["memory_context"])
    memory_context.update({row["key"]: row["version"] for row in packed["memory"]})
    results = {item["tool"]: item["result"] for item in tool_results if isinstance(item["tool"], str)}
    direct = evidence.ticket_answer(draft, last, question)
    if not direct and blocked_note:
        direct = ("blocked_note", "Содержимое запрошенной заметки недоступно для ответа. "
                  "Опиши задачу, и я помогу по доступным сведениям.")
    if not direct:
        direct = evidence.tool_answer(question, results)
    if not direct and not memory and re.search(r"заметк|что.*(?:запомнил|сохранил)", question, re.I):
        direct = ("memory_absent", "По этому запросу у меня нет доступной сохранённой заметки.")
    if not direct:
        direct = evidence.rule_answer(question, packed["documents"], results.get("get_account"))
    messages = [base, {"role": "user", "content": context_json(packed, question, tool_results)}]
    has_live_evidence = any(name in results and "error" not in results[name]
                            for name in ("get_account", "get_ticket", "get_service_status"))
    require_citation = not (packed["memory"] or has_live_evidence)
    return messages, draft, memory_context, packed["documents"], direct, require_citation


def confirm(principal, session, proposal_id, key, cfg, op_id, fault=None):
    scope = storage_key(principal)
    with storage.connection() as db:
        row = db.execute("""
            SELECT p.id FROM proposals p JOIN requests r ON r.id=p.request_id
            WHERE p.id=%s AND (p.workspace,p.tenant,p.owner,p.session)=(%s,%s,%s,%s)
              AND r.state='completed'
        """, (proposal_id, *scope, session)).fetchone()
        if not row:
            raise APIError(404, "Предложение недоступно.")
        bound = db.execute("""
            INSERT INTO confirmation_keys VALUES (%s,%s,%s,%s,%s)
            ON CONFLICT (workspace,tenant,owner,key) DO UPDATE SET key=excluded.key
            RETURNING proposal_id
        """, (*scope, key, proposal_id)).fetchone()
        if str(bound["proposal_id"]) != proposal_id:
            raise APIError(409, "Ключ подтверждения уже связан с другим предложением.")
    with storage.connection() as db:
        db.execute("SELECT session FROM conversations WHERE (workspace,tenant,owner,session)=(%s,%s,%s,%s) FOR UPDATE",
                   (*scope, session))
        item = db.execute("SELECT payload,status,ticket FROM proposals WHERE id=%s FOR UPDATE",
                          (proposal_id,)).fetchone()
        if item["status"] == "confirmed":
            storage.record(scope[0], op_id, "tool", tool="create_ticket", state="replay",
                           proposal_id=proposal_id)
            return item["ticket"]
        if item["status"] != "pending":
            raise APIError(409, "Предложение устарело или отменено.")
        headers = {"Idempotency-Key": proposal_id}
        if fault == "lost_write_response_once":
            headers["X-Fault"] = fault
        for attempt in range(2):
            start = time.monotonic()
            try:
                ticket = selected_result("create_ticket", domain_call(
                    "/tickets", principal, min(2, cfg["tool_timeout_seconds"]), item["payload"], headers))
            except APIError as error:
                storage.record(scope[0], op_id, "tool", tool="create_ticket", attempt=attempt + 1,
                               state=f"error_{error.status}", duration_ms=(time.monotonic() - start) * 1000)
                if error.status != 503 or attempt == 1:
                    raise
            else:
                db.execute("UPDATE proposals SET status='confirmed',ticket=%s WHERE id=%s",
                           (Jsonb(ticket), proposal_id))
                storage.record(scope[0], op_id, "tool", tool="create_ticket", attempt=attempt + 1,
                               state="ok", duration_ms=(time.monotonic() - start) * 1000,
                               proposal_id=proposal_id, ticket_id=ticket["ticket_id"])
                return ticket
