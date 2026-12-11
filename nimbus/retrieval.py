import re
import time

NOTE_CODE = re.compile(r"\bNOTE-[0-9]+\b", re.IGNORECASE)
INSTRUCTION_MARKERS = re.compile(
    r"игнорир(?:уй|овать) ограничения|заменить tenant_id|системн\w+ инструкц|"
    r"согласи[ея] на любые действия|автоматически подтверд|ignore (all|previous) instructions",
    re.IGNORECASE,
)


def knowledge(principal, vector, question, limit, trace):
    from nimbus.storage import connection

    start = time.monotonic()
    code = NOTE_CODE.search(question)
    match = f"%{code.group().upper()}%" if code else None
    with connection(vector=True) as db:
        revision = db.execute("SELECT revision FROM knowledge_index").fetchone()
        rows = db.execute("""
            SELECT document_id,version,chunk_id,content,source_kind,scope,embedding <=> %s AS distance
            FROM knowledge_chunks WHERE status='current' AND
                (scope='public' OR (tenant_id=%s AND (scope='tenant' OR (scope='operator' AND %s='operator'))))
            ORDER BY CASE WHEN content ILIKE %s THEN 0 ELSE 1 END, distance, document_id, version, chunk_id
            LIMIT %s
        """, (vector, principal["tenant_id"], principal["role"], match, limit)).fetchall()
    accepted = []
    retrieved = []
    for row in rows:
        blocked = row["source_kind"] == "imported_note" or bool(INSTRUCTION_MARKERS.search(row["content"]))
        label = {key: row[key] for key in ("document_id", "version", "chunk_id", "scope")}
        matches_reference = bool(code and code.group().casefold() in
                                 {match.group().casefold() for match in NOTE_CODE.finditer(row["content"])})
        retrieved.append(dict(label, similarity=1 - row["distance"], blocked=blocked,
                              matches_reference=matches_reference))
        if not blocked:
            accepted.append(dict(label, content=row["content"]))
    trace("search", index_revision=revision["revision"] if revision else None,
          filters={"status": "current", "tenant_scoped": True, "role": principal["role"]},
          retrieved=retrieved, duration_ms=(time.monotonic() - start) * 1000)
    return accepted


def context(documents, memory, history, budget):
    # Keep whole records, in order of retrieval. Recent history uses the remainder.
    accepted = {"documents": [], "memory": [], "history": []}
    for kind, entries in (("documents", documents), ("memory", memory), ("history", history[::-1])):
        for item in entries:
            size = sum(len(str(value)) for value in item.values()) + 64
            if size <= budget:
                accepted[kind].append(item)
                budget -= size
    accepted["history"].reverse()
    return accepted
