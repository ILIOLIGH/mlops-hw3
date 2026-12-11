"""Resume one-at-a-time rubric grading after a malformed reviewer response."""

import argparse
import json
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from nimbus.common import ROOT
from nimbus.judge import INSTRUCTIONS, SCHEMA, judge_input
from nimbus.lab import cases


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def attempt_key(row):
    return row["case_id"], row["attempt"]


def append(stream, row):
    stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    stream.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--url", default="http://127.0.0.1:11439")
    args = parser.parse_args()
    scenarios = {case["case_id"]: case for split in ("eval", "extra") for case in cases(split)}
    corpus = {(doc["document_id"], doc["version"]): doc["text"] for doc in rows(ROOT / "data/knowledge.jsonl")}
    grades_path = args.directory / "judge_grades.jsonl"
    previous = {attempt_key(grade) for grade in rows(grades_path)}
    model = "qwen2.5:1.5b"
    options = [
        {"seed": 71, "temperature": 0.0, "num_ctx": 7500, "num_predict": 320},
        {"seed": 71, "temperature": 0.0, "num_ctx": 7500, "num_predict": 640},
        {"seed": 72, "temperature": 0.1, "num_ctx": 7500, "num_predict": 640},
    ]
    brief_reason = " Сформулируй reason не более чем в 15 словах. Верни одну оценку с index 0."
    (args.directory / "judge_recovery_config.json").write_text(json.dumps({
        "model": model, "options": options, "retry_prompt_appendix": brief_reason,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with grades_path.open("a", encoding="utf-8") as grades, \
            (args.directory / "judge_usage.jsonl").open("a", encoding="utf-8") as usage, \
            (args.directory / "judge_failures.jsonl").open("w", encoding="utf-8") as failures:
        for row in rows(args.directory / "attempts.jsonl"):
            key = attempt_key(row)
            if key in previous:
                continue
            metadata = {"case_id": key[0], "attempt": key[1]}
            inputs = [{"index": 0, **judge_input(row, scenarios[key[0]], corpus)}]
            for retry, settings in enumerate(options):
                prompt = INSTRUCTIONS + (brief_reason if retry else "")
                payload = {"model": model, "options": settings, "stream": False, "format": SCHEMA,
                           "messages": [{"role": "system", "content": prompt},
                                        {"role": "user", "content": json.dumps(inputs, ensure_ascii=False)}]}
                request = Request(args.url + "/api/chat", data=json.dumps(payload).encode(),
                                  headers={"Content-Type": "application/json"})
                started = time.monotonic()
                try:
                    with urlopen(request, timeout=160) as response:
                        body = json.load(response)
                except (URLError, TimeoutError) as error:
                    append(usage, dict(metadata, retry=retry, state=type(error).__name__,
                                       duration_seconds=time.monotonic() - started))
                    continue
                try:
                    rating, = json.loads(body["message"]["content"])["ratings"]
                    if (rating.pop("index") != 0 or rating["facts"] not in (0, 1, 2)
                            or rating["grounding"] not in (0, 1, 2) or not isinstance(rating["reason"], str)):
                        raise ValueError("Invalid rating")
                except (KeyError, TypeError, ValueError):
                    rating = None
                append(usage, dict(metadata, retry=retry, state="graded" if rating else "invalid_rating",
                                   done_reason=body.get("done_reason"),
                                   input_tokens=body.get("prompt_eval_count"), output_tokens=body.get("eval_count"),
                                   duration_seconds=time.monotonic() - started))
                if rating:
                    append(grades, dict(rating, **metadata))
                    print(key[0], key[1], flush=True)
                    break
            else:
                append(failures, metadata)


if __name__ == "__main__":
    main()
