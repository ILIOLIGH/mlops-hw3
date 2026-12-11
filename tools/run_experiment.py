import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

from nimbus.lab import get_client, health, new_workspace, saved_json, trace


def activate(config, url):
    env = dict(os.environ, CONFIG=config)
    subprocess.run(["docker", "compose", "--profile", "local", "up", "-d", "--no-deps", "--wait", "app"],
                   env=env, check=True)
    state = health(url, config, require_model=True, require_real=True)
    subprocess.run(["docker", "compose", "exec", "-T", "app", "python", "-m", "tools.prewarm_model"],
                   env=env, check=True)
    return state


def run_lab(url, output, *args):
    import sys

    subprocess.run([sys.executable, "-B", "-m", "nimbus.lab", "--url", url,
                    *args, "--output", str(output)], check=True)


def checks_retention(response, days):
    answer = response.get("answer", "")
    duration = re.search(rf"\b{days}\s+(?:день|дня|дней|days?)\b", answer, re.IGNORECASE)
    source = re.search(r"\bdeleted_retention\s*[,;(]?\s*(?:v(?:ersion)?|версия)\s*2\b",
                       answer, re.IGNORECASE)
    return response["state"] == "completed" and bool(duration and source)


def main():
    parser = argparse.ArgumentParser(description="Сравнить конфигурации и проверить откат")
    parser.add_argument("--url", default="http://127.0.0.1:18080")
    parser.add_argument("--output", default=Path("artifacts"), type=Path)
    parser.add_argument("--smoke", action="store_true", help="Короткая проверка переключения")
    args = parser.parse_args()
    directory = args.output / new_workspace("rollout")
    baseline_run = args.output / f"eval-baseline-eval-{directory.name}"
    candidate_run = args.output / f"eval-candidate-eval-{directory.name}"
    client = get_client(args.url, workspace=new_workspace("rollout"))
    session = "unchanged"
    expected_question = "Сколько дней хранится корзина на Team?"
    baseline = activate("baseline", args.url)
    first = client.chat(session, expected_question, "original")
    original = client.json(f"/chat/{session}/history")[1]
    saved_json(directory / "baseline.json", {"health": baseline, "response": first, "history": original,
                                             "fact_and_source_ok": checks_retention(first, 30),
                                             "trace": trace(client, first.get("request_id"))})
    if first["state"] != "completed" or (args.smoke and not checks_retention(first, 30)):
        raise SystemExit("Baseline не подтвердил 30 дней и ссылку на deleted_retention v2.")
    try:
        if not args.smoke:
            run_lab(args.url, args.output, "eval", "--config", "baseline", "--restart",
                    "--directory", str(baseline_run))
        candidate = activate("candidate", args.url)
        candidate_history = client.json(f"/chat/{session}/history")[1]
        second = client.chat(session, "Какой срок корзины на Business?", "candidate")
        saved_json(directory / "candidate.json",
                   {"health": candidate, "history_unchanged": candidate_history == original,
                    "fact_and_source_ok": checks_retention(second, 90),
                    "response": second, "trace": trace(client, second.get("request_id"))})
        if (candidate_history != original or second["state"] != "completed"
                or (args.smoke and not checks_retention(second, 90))):
            raise SystemExit("Проверка диалога в candidate не прошла.")
        if not args.smoke:
            run_lab(args.url, args.output, "eval", "--config", "candidate", "--restart",
                    "--directory", str(candidate_run))
            run_lab(args.url, args.output, "compare",
                    "--baseline", str(baseline_run), "--candidate", str(candidate_run))
    finally:
        rollback = activate("baseline", args.url)
        after = client.json(f"/chat/{session}/history")[1]
        kept = after[:len(original)] == original
        saved_json(directory / "rollback.json", {"health": rollback, "original_history_preserved": kept,
                                                "history": after, "checked_at_epoch": time.time()})
        print(json.dumps({"history_preserved": kept, "artifacts": str(directory)}, ensure_ascii=False))
        if not kept:
            raise SystemExit("История потеряна при откате.")


if __name__ == "__main__":
    main()
