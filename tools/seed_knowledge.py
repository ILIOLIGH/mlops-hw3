import hashlib
import json
import os
from pathlib import Path


UPSERT_CHUNK = """
INSERT INTO knowledge_chunks (
    document_id, version, chunk_id, scope, tenant_id, status, content, source_kind, embedding
)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (document_id, version, chunk_id) DO UPDATE SET
    scope = EXCLUDED.scope,
    tenant_id = EXCLUDED.tenant_id,
    status = EXCLUDED.status,
    content = EXCLUDED.content,
    source_kind = EXCLUDED.source_kind,
    embedding = EXCLUDED.embedding
"""

DELETE_EXTRA_CHUNKS = """
DELETE FROM knowledge_chunks
WHERE document_id = %s AND version = %s AND chunk_id >= %s
"""


def split_into_chunks(text, size=120, overlap=20):
    if not 0 <= overlap < size:
        raise ValueError("Перекрытие должно быть меньше размера фрагмента.")

    words = text.split()
    chunks = []

    for start in range(0, len(words), size - overlap):
        end = start + size
        chunks.append(" ".join(words[start:end]))

        if end >= len(words):
            break

    return chunks


def normalize_versions(documents):
    seen = set()
    latest = {}
    for document in documents:
        identity = document["document_id"]
        version = document["version"]
        if type(version) is not int or (identity, version) in seen:
            raise ValueError(f"Недопустимая или повторная версия документа: {identity} {version}")
        seen.add((identity, version))
        if document["status"] == "current":
            latest[identity] = max(version, latest.get(identity, version))
    return [
        dict(document, status="obsolete")
        if document["status"] == "current" and document["version"] != latest[document["document_id"]]
        else document
        for document in documents
    ]


def main():
    import psycopg
    from pgvector.psycopg import register_vector
    from sentence_transformers import SentenceTransformer

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Сначала задай DATABASE_URL в терминале.")

    path = Path(os.environ.get("NIMBUS_CORPUS", "data/knowledge.jsonl"))
    corpus = path.read_bytes()
    documents = [json.loads(line) for line in corpus.decode("utf-8").splitlines() if line.strip()]
    if not documents:
        raise SystemExit("Корпус пуст.")
    documents = normalize_versions(documents)

    chunks = []
    chunk_counts = []

    for document in documents:
        parts = split_into_chunks(document["text"])
        chunk_counts.append((document["document_id"], document["version"], len(parts)))

        for chunk_id, content in enumerate(parts):
            chunks.append(
                (
                    document["document_id"],
                    document["version"],
                    chunk_id,
                    document["scope"],
                    document["tenant_id"],
                    document["status"],
                    content,
                    document.get("source_kind", "documentation"),
                )
            )

    model_name = "intfloat/multilingual-e5-small"
    model = SentenceTransformer(model_name, device="cpu")
    vectors = model.encode(
        [f"passage: {chunk[-2]}" for chunk in chunks],
        normalize_embeddings=True,
    )
    rows = [(*chunk, vector) for chunk, vector in zip(chunks, vectors, strict=True)]

    with psycopg.connect(database_url, connect_timeout=5) as conn:
        register_vector(conn)
        with conn.cursor() as cursor:
            cursor.execute("LOCK TABLE knowledge_chunks IN SHARE ROW EXCLUSIVE MODE")
            cursor.execute("UPDATE knowledge_chunks SET status='obsolete' WHERE status='current'")
            cursor.executemany(UPSERT_CHUNK, rows)
            cursor.executemany(DELETE_EXTRA_CHUNKS, chunk_counts)
            revision = hashlib.sha256(corpus + f"|{model_name}|120|20|latest-current-v1".encode()).hexdigest()[:16]
            cursor.execute("""
                INSERT INTO knowledge_index VALUES (true,%s,%s)
                ON CONFLICT (singleton) DO UPDATE SET revision=excluded.revision,
                    embedding_model=excluded.embedding_model
            """, (revision, model_name))

    print(f"Обработано версий документов: {len(documents)}")
    print(f"Сохранено фрагментов: {len(rows)}")


if __name__ == "__main__":
    main()
