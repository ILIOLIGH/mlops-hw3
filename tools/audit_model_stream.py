import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from nimbus.lab import saved_json
from nimbus.model import BudgetExceeded, Cancelled, Run, configuration


class PausedModel(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        time.sleep(0.12)
        self.wfile.write(b'{"message":{"content":"partial"},"done":false}\n')
        self.wfile.flush()
        time.sleep(0.60)


def probe(deadline, disconnect_after=None):
    disconnected = threading.Event()
    timer = threading.Timer(disconnect_after, disconnected.set) if disconnect_after else None
    traces = []
    with ThreadingHTTPServer(("127.0.0.1", 0), PausedModel) as server:
        os.environ["NIMBUS_OLLAMA_URL"] = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        config = configuration("baseline") | {"deadline_seconds": deadline, "request_timeout_seconds": 1}
        run = Run(config, lambda event, **details: traces.append(dict(details, event=event)), disconnected.is_set)
        chunks = 0
        if timer:
            timer.start()
        try:
            for _ in run.chat([], stream=True):
                chunks += 1
        except (BudgetExceeded, Cancelled) as error:
            return {"status": type(error).__name__, "elapsed_ms": round((time.monotonic() - run.start) * 1000, 1),
                    "deadline_ms": deadline * 1000, "chunks": chunks, "trace": traces}
        finally:
            if timer:
                timer.cancel()
            server.shutdown()
    raise RuntimeError("The mock stream must terminate before the provider closes it.")


def main():
    deadline = probe(0.25)
    cancellation = probe(1.0, disconnect_after=0.25)
    result = {"deadline": deadline, "cancellation": cancellation}
    saved_json(Path("artifacts/audit-deadline-fixed.json"), result)
    print(result)
    if (deadline["status"] != "BudgetExceeded" or cancellation["status"] != "Cancelled"
            or any(row["chunks"] != 1 or row["elapsed_ms"] >= 400 for row in result.values())):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
