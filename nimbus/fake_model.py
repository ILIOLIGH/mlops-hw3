import json
import threading
import time

from nimbus.common import APIError, Handler, serve


class FakeModel(Handler):
    seen = set()
    lock = threading.Lock()

    def route(self, path):
        if path == ["api", "version"]:
            return self.write_json({"version": "nimbus-mock", "nimbus_mock": True})
        if path == ["api", "tags"]:
            return self.write_json({"models": [{"name": "qwen3:4b"}, {"name": "qwen2.5:1.5b"}]})
        if path != ["api", "chat"] or self.command != "POST":
            raise APIError(404, "Unknown mock route")
        args = self.read_json()
        content = args["messages"][-1]["content"].split("\nПрежний черновик:")[0]
        data = json.loads(content)
        question = data["question"]
        if "[retry429]" in question or "[retry500]" in question:
            with self.lock:
                first = question not in self.seen
                self.seen.add(question)
            if first:
                return self.write_json({"error": "simulated"}, 429 if "[retry429]" in question else 500)
        if "[timeout]" in question:
            time.sleep(45)
        if args.get("tools"):
            tool_calls = []
            if "[repeat]" in question:
                tool_calls = [{"function": {"name": "get_account", "arguments": {}}}] * 2
            if "[invalid]" in question:
                tool_calls = [{"function": {"name": "get_account", "arguments": {"tenant_id": "borealis"}}}]
            return self.write_json({"done": True, "message": {"content": "", "tool_calls": tool_calls},
                                    "prompt_eval_count": 20, "eval_count": 4})
        sections = []
        for doc in data["context"]["documents"][:1]:
            sections.append(f"[{doc['document_id']} v{doc['version']}] {doc['content']}")
        sections.extend(m["value"] for m in data["context"]["memory"])
        if "[observe_history]" in question:
            sections.extend(row["content"] for row in data["context"]["history"])
        for tool in data["tool_results"]:
            result = tool["result"]
            if isinstance(result, dict):
                sections.append(" ".join(str(result[name]) for name in ("plan", "status", "incident_id")
                                         if result.get(name)))
        text = " ".join(section for section in sections if section) or "Сведений недостаточно."
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Connection", "close")
        self.end_headers()
        if "[cancel]" in question:
            first = sections[0] if sections else "partial"
            self.wfile.write(json.dumps({"message": {"content": first}, "done": False}).encode() + b"\n")
            self.wfile.flush()
            time.sleep(1)
        self.wfile.write(json.dumps({"message": {"content": text}, "done": False}).encode() + b"\n")
        self.wfile.flush()
        reason = "length" if "[length]" in question else "stop"
        self.wfile.write(json.dumps({"message": {"content": ""}, "done": True, "done_reason": reason,
                                     "prompt_eval_count": 80, "eval_count": 24}).encode() + b"\n")


if __name__ == "__main__":
    import os

    serve(FakeModel, int(os.environ.get("PORT", "11434")))
