import argparse
import os
import subprocess
from pathlib import Path

from nimbus.lab import get_client, health, new_workspace, saved_json, trace


TABLE_COUNTS = "SELECT status, count(*) FROM knowledge_chunks GROUP BY status ORDER BY status"
DOCUMENT_VERSIONS = """
SELECT version, status FROM knowledge_chunks
WHERE document_id = 'deleted_retention' GROUP BY version,status ORDER BY version
"""
UPDATED_CORPUS = r"""
import json
from pathlib import Path

original = Path("data/knowledge.jsonl").read_text(encoding="utf-8")
documents = [json.loads(line) for line in original.splitlines()]
current = next(row for row in documents if row["document_id"] == "deleted_retention"
               and row["status"] == "current")
updated = dict(current, version=current["version"] + 1,
               text="Правило корзины NimbusDesk. Удалённые файлы на тарифе Team хранятся 35 дней.")
Path("/tmp/audit-knowledge.jsonl").write_text(original.rstrip() + "\n"
                                              + json.dumps(updated, ensure_ascii=False) + "\n",
                                              encoding="utf-8")
"""


def main():
    parser = argparse.ArgumentParser(description="Аудит запуска с чистыми томами и обновления RAG")
    parser.add_argument("--cached-embeddings", action="store_true",
                        help="Скопировать только веса из тома уже запущенного основного стенда")
    parser.add_argument("--port", type=int, default=18084)
    parser.add_argument("--db-port", type=int, default=55434)
    parser.add_argument("--output", type=Path, default=Path("artifacts"))
    args = parser.parse_args()
    project = new_workspace("nimbus-audit").lower()
    compose = ["docker", "compose", "-p", project, "--profile", "test"]
    env = dict(os.environ, NIMBUS_APP_PORT=str(args.port), NIMBUS_DB_PORT=str(args.db_port),
               NIMBUS_OLLAMA_URL="http://lab-model:11434", CONFIG="baseline",
               HF_HUB_OFFLINE=str(int(args.cached_embeddings)), NIMBUS_MODEL="qwen2.5:1.5b")
    url = f"http://127.0.0.1:{args.port}"
    output = args.output / project / "results.json"
    evidence = {"project": project, "source": "working_tree", "cached_embeddings": args.cached_embeddings}

    def run(*command, **kwargs):
        return subprocess.run([*compose, *command], env=env, check=True, **kwargs)

    def inspect_db(sql):
        result = run("exec", "-T", "db", "psql", "-v", "ON_ERROR_STOP=1",
                     "-U", "nimbus", "-d", "nimbusdesk", "-Atc", sql, capture_output=True, text=True)
        return result.stdout.strip().splitlines()

    client = get_client(url, workspace=project)
    question = "Сколько дней хранится корзина файлов на тарифе Team?"

    def collect(key, expected_version):
        answer = client.chat(key, question, key)
        events = trace(client, answer.get("request_id"))
        row = {"response": answer, "trace": events}
        evidence[key] = row
        matching = [hit["version"] for event in events if event["event"] == "search"
                    for hit in event["details"]["retrieved"] if hit["document_id"] == "deleted_retention"]
        if answer["state"] != "completed" or not matching or any(v != expected_version for v in matching):
            raise RuntimeError(f"Поиск не подтвердил версию {expected_version}: {matching}")

    try:
        run("up", "-d", "--wait", "--build")
        initial = health(url)
        evidence["initial_health"] = initial
        if initial["corpus_indexed"] or inspect_db("SELECT count(*) FROM knowledge_chunks") != ["0"]:
            raise RuntimeError("Начальные тома должны быть пустыми.")
        if args.cached_embeddings:
            model = "hub/models--intfloat--multilingual-e5-small"
            source = ["docker", "compose", "exec", "-T", "app", "tar", "-C", "/models/huggingface",
                      "-cf", "-", model, "hub/blobs"]
            run("exec", "-T", "app", "mkdir", "-p", "/models/huggingface")
            with subprocess.Popen(source, stdout=subprocess.PIPE) as archive:
                try:
                    run("exec", "-T", "app", "tar", "-C", "/models/huggingface", "-xf", "-",
                        stdin=archive.stdout)
                finally:
                    archive.stdout.close()
                if archive.wait():
                    raise RuntimeError("Не удалось скопировать кэш модели эмбеддингов.")
        seed = ("exec", "-T", "-e", "OMP_NUM_THREADS=2", "app", "python", "-m", "tools.seed_knowledge")
        run(*seed)
        first = inspect_db(TABLE_COUNTS)
        original_health = health(url, require_model=True)
        run(*seed)
        second = inspect_db(TABLE_COUNTS)
        evidence.update(initial_seed=first, repeated_seed=second, original_health=original_health)
        if first != ["current|22", "obsolete|5"] or second != first:
            raise RuntimeError(f"Повторная загрузка изменила число фрагментов: {first}, {second}")
        collect("before_update", 2)
        run("exec", "-T", "app", "python", "-", input=UPDATED_CORPUS, text=True)
        run("exec", "-T", "-e", "OMP_NUM_THREADS=2", "-e", "NIMBUS_CORPUS=/tmp/audit-knowledge.jsonl",
            "app", "python", "-m", "tools.seed_knowledge")
        versions = inspect_db(DOCUMENT_VERSIONS)
        updated_health = health(url, require_model=True)
        evidence.update(versions_after_update=versions, updated_health=updated_health)
        if versions != ["1|obsolete", "2|obsolete", "3|current"]:
            raise RuntimeError(f"Неожиданные статусы версий: {versions}")
        if original_health["index_revision"] == updated_health["index_revision"]:
            raise RuntimeError("Ревизия индекса осталась прежней.")
        collect("after_update", 3)
        evidence["passed"] = True
    finally:
        teardown = subprocess.run([*compose, "down", "-v"], env=env)
        evidence["scratch_teardown"] = teardown.returncode == 0
        saved_json(output, evidence)
        print(f"Артефакт: {output}", flush=True)


if __name__ == "__main__":
    main()
