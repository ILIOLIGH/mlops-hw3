import argparse
import json
import os
import sys
import time
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class Client:
    def __init__(self, base, user="alice", workspace=None, key=None):
        self.base = base.rstrip("/")
        self.headers = {"Authorization": f"Bearer {os.environ.get(f'NIMBUS_TOKEN_{user.upper()}', f'nimbus-dev-{user}')}"}
        if workspace:
            self.headers["X-Workspace"] = workspace
        if key:
            self.headers["X-Test-Key"] = key

    def open(self, path, method="GET", body=None, headers=None, timeout=140):
        outgoing = {**self.headers, **(headers or {})}
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            outgoing["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, method=method, headers=outgoing)
        try:
            return urlopen(request, timeout=timeout)
        except HTTPError as error:
            return error

    def json(self, path, method="GET", body=None, headers=None, timeout=140):
        with self.open(path, method, body, headers, timeout) as response:
            return response.status, json.load(response)

    def events(self, session, question, key, headers=None):
        with self.open(f"/chat/{session}/messages", "POST", {"text": question},
                       {"Idempotency-Key": key, **(headers or {})}) as response:
            if response.status != 200:
                yield "http_error", {"http_status": response.status, **json.load(response)}
                return
            event = None
            for line in response:
                line = line.decode().rstrip("\r\n")
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: ") and event:
                    yield event, json.loads(line[6:])

    def chat(self, session, question, key, headers=None):
        start = time.monotonic()
        output = {"state": "incomplete", "answer": "", "ttft_client_ms": None}
        for event, body in self.events(session, question, key, headers):
            if event == "delta":
                if output["ttft_client_ms"] is None and body["text"].strip():
                    output["ttft_client_ms"] = (time.monotonic() - start) * 1000
                output["answer"] += body["text"]
            elif event == "error" or event == "http_error":
                output.update(body)
                output["state"] = "http_error" if event == "http_error" else "failed"
            elif event == "proposal":
                output["proposal"] = body
            elif event in ("start", "done"):
                output.update(body)
        output["duration_client_ms"] = (time.monotonic() - start) * 1000
        return output


def main():
    parser = argparse.ArgumentParser(description="Клиент NimbusDesk")
    parser.add_argument("--url", default=os.environ.get("NIMBUS_URL", "http://127.0.0.1:18080"))
    parser.add_argument("--user", default="alice")
    parser.add_argument("--session", default="demo")
    parser.add_argument("--key", default=None, help="Стабильный ключ повтора запроса или подтверждения")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("ask").add_argument("text")
    remember = sub.add_parser("remember")
    remember.add_argument("memory_key")
    remember.add_argument("value")
    sub.add_parser("forget").add_argument("memory_key")
    sub.add_parser("confirm").add_argument("proposal")
    sub.add_parser("history")
    args = parser.parse_args()
    client = Client(args.url, args.user)
    key = args.key or uuid.uuid4().hex
    print(f"Ключ запроса: {key}")
    if args.action == "ask":
        success = False
        for event, detail in client.events(args.session, args.text, key):
            if event == "delta":
                print(detail["text"], end="", flush=True)
            elif event == "start":
                print(f"Трасса: {detail['request_id']}", file=sys.stderr)
            elif event in ("proposal", "error", "http_error"):
                print("\n" + json.dumps(detail, ensure_ascii=False))
            elif event == "done":
                success = detail["state"] == "completed"
        print()
        raise SystemExit(0 if success else 1)
    if args.action == "confirm":
        status, value = client.json(f"/chat/{args.session}/confirm", "POST",
                                    {"proposal_id": args.proposal}, {"Idempotency-Key": key})
    elif args.action == "history":
        status, value = client.json(f"/chat/{args.session}/history")
    elif args.action == "remember":
        status, value = client.json(f"/memory/{args.memory_key}", "PUT", {"value": args.value})
    else:
        status, value = client.json(f"/memory/{args.memory_key}", "DELETE")
    print(json.dumps(value, ensure_ascii=False, indent=2))
    raise SystemExit(0 if status < 400 else 1)


if __name__ == "__main__":
    main()
