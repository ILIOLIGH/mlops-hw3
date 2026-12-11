import hashlib
import http.client
import json
import os
import socket
import threading
import time
import tomllib
from concurrent.futures import Future, wait
from contextlib import contextmanager
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

from nimbus.common import APIError, ROOT


TOOL_REVISION = "2026-12-11.1"
os.environ.setdefault("OMP_NUM_THREADS", os.environ.get("NIMBUS_EMBEDDING_THREADS", "2"))
os.environ.setdefault("MKL_NUM_THREADS", os.environ["OMP_NUM_THREADS"])


def configuration(name):
    if name not in ("baseline", "candidate"):
        raise ValueError(f"Unknown configuration: {name}")
    base = (ROOT / "configs/baseline.toml").read_bytes()
    overlay = (ROOT / "configs/candidate.toml").read_bytes() if name == "candidate" else b""
    settings = tomllib.loads(base.decode())
    if overlay:
        settings.update(tomllib.loads(overlay.decode()))
    prompt = (ROOT / settings["prompt"]).read_bytes()
    files = sorted((ROOT / "nimbus").glob("*.py")) + [ROOT / "db/init.sql", ROOT / "tools/seed_knowledge.py"]
    code = hashlib.sha256()
    for path in files:
        code.update(str(path.relative_to(ROOT)).replace("\\", "/").encode() + b"\0")
        code.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return dict(settings, name=name, instructions=prompt.decode(),
                model=os.environ.get("NIMBUS_MODEL", settings["model"]),
                revision=hashlib.sha256(base + overlay).hexdigest()[:16],
                prompt_revision=hashlib.sha256(prompt).hexdigest()[:16],
                code_revision=code.hexdigest()[:16])


class Embeddings:
    def __init__(self, model):
        self.name = model
        self.loading = None
        self.load_lock = threading.Lock()
        self.inference_lock = threading.Lock()

    def load(self, result):
        try:
            from sentence_transformers import SentenceTransformer

            result.set_result(SentenceTransformer(self.name, device="cpu"))
        except Exception as error:
            result.set_exception(error)

    def encode(self, text, kind, timeout=30):
        deadline = time.monotonic() + timeout
        with self.load_lock:
            if self.loading is None:
                self.loading = Future()
                threading.Thread(target=self.load, args=(self.loading,), daemon=True).start()
            loading = self.loading
        if not wait((loading,), timeout=max(0, deadline - time.monotonic())).done:
            raise APIError(503, "Модель эмбеддингов ещё загружается.")
        try:
            model = loading.result()
        except Exception as error:
            with self.load_lock:
                if self.loading is loading:
                    self.loading = None
            raise APIError(503, "Модель эмбеддингов недоступна.") from error
        if not self.inference_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise APIError(503, "Эмбеддер занят.")
        try:
            return model.encode(f"{kind}: {text}", normalize_embeddings=True)
        finally:
            self.inference_lock.release()


def base_url():
    return os.environ.get("NIMBUS_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")


def model_health(model):
    with urlopen(f"{base_url()}/api/version", timeout=3) as response:
        identity = json.load(response)
    if not isinstance(identity.get("version"), str):
        raise ValueError("Missing model server version")
    with urlopen(f"{base_url()}/api/tags", timeout=3) as response:
        models = json.load(response)["models"]
    ready = any(item.get("name") == model or item.get("model") == model for item in models)
    return ready, ("mock" if identity.get("nimbus_mock") is True else "ollama"), identity["version"]


class Cancelled(Exception):
    pass


class BudgetExceeded(Exception):
    pass


@contextmanager
def open_chat(url, payload, timeout, remaining):
    endpoint = urlsplit(url)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
        raise ValueError("Invalid model endpoint")
    connection_type = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(endpoint.hostname, endpoint.port, timeout=timeout)
    finished = threading.Event()
    request_path = endpoint.path or "/"
    if endpoint.query:
        request_path += f"?{endpoint.query}"
    try:
        connection.connect()
        transport = connection.sock

        def watch():
            while not finished.is_set():
                try:
                    interval = min(0.05, remaining())
                except (Cancelled, BudgetExceeded):
                    try:
                        transport.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                finished.wait(interval)

        threading.Thread(target=watch, daemon=True).start()
        connection.request("POST", request_path, body=payload, headers={"Content-Type": "application/json"})
        with connection.getresponse() as response:
            if response.status >= 400:
                raise HTTPError(url, response.status, response.reason, response.headers, None)
            yield response
    finally:
        finished.set()
        connection.close()


class Run:
    def __init__(self, config, trace, disconnected):
        self.config = config
        self.trace = trace
        self.disconnected = disconnected
        self.start = time.monotonic()
        self.calls = 0
        self.tools = 0
        self.retries = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def remaining(self):
        if self.disconnected():
            raise Cancelled()
        remaining = self.config["deadline_seconds"] - (time.monotonic() - self.start)
        if remaining <= 0:
            raise BudgetExceeded("Истёк общий срок запроса.")
        return remaining

    def delay(self, duration):
        target = time.monotonic() + duration
        while (wait := target - time.monotonic()) > 0:
            time.sleep(min(0.1, self.remaining(), wait))

    def chat(self, messages, *, stream, tools=None, output_format=None):
        size = len(json.dumps(messages, ensure_ascii=False))
        if tools:
            size += len(json.dumps(tools, ensure_ascii=False))
        if size > self.config["max_input_chars"]:
            raise BudgetExceeded("Превышен бюджет входного контекста.")
        max_tokens = self.config["max_output_tokens" if stream else "planning_tokens"]
        options = {
            "temperature": 0.0, "seed": self.config["seed"],
            "num_predict": max_tokens, "num_ctx": self.config["model_context"],
            "num_thread": self.config["model_threads"],
        }
        data = {"model": self.config["model"], "messages": messages, "stream": stream, "options": options}
        if tools:
            data["tools"] = tools
        if output_format:
            data["format"] = output_format
        endpoint = f"{base_url()}/api/chat"
        payload = json.dumps(data).encode()
        for attempt in range(self.config["model_retries"] + 1):
            timeout = min(self.config["request_timeout_seconds"], self.remaining())
            if self.calls >= self.config["max_model_calls"]:
                raise BudgetExceeded("Исчерпан лимит обращений к модели.")
            self.calls += 1
            start = time.monotonic()
            ttft = None
            observed = False
            report = {}
            state = "error"
            try:
                with open_chat(endpoint, payload, timeout, self.remaining) as response:
                    for line in response:
                        self.remaining()
                        chunk = json.loads(line)
                        if chunk.get("error"):
                            raise APIError(502, "Модель сообщила об ошибке.")
                        tokens = chunk.get("message", {}).get("content", "")
                        if tokens.strip() and ttft is None and stream:
                            ttft = (time.monotonic() - start) * 1000
                        if chunk.get("done"):
                            report = chunk
                        observed = True
                        yield chunk
                        if chunk.get("done"):
                            break
                self.remaining()
                if not report:
                    raise OSError("LLM stream closed before done")
                if report.get("done_reason") == "length":
                    if stream:
                        raise BudgetExceeded("Достигнут лимит токенов ответа.")
                    raise APIError(502, "Модель обрезала результат планирования.")
                state = "ok"
                return
            except HTTPError as error:
                retryable = error.code == 429 or error.code >= 500
                state = f"http_{error.code}"
                error.close()
            except (OSError, URLError, ValueError, http.client.HTTPException):
                retryable = True
                state = "transport_error"
                try:
                    self.remaining()
                except Cancelled:
                    state = "cancelled"
                    raise
                except BudgetExceeded:
                    state = "limit"
                    raise
            except Cancelled:
                state = "cancelled"
                raise
            except BudgetExceeded:
                state = "limit"
                raise
            finally:
                self.input_tokens += report.get("prompt_eval_count", 0)
                self.output_tokens += report.get("eval_count", 0)
                self.trace(
                    "llm", model=self.config["model"], prompt_revision=self.config["prompt_revision"],
                    options=options, stream=stream, attempt=attempt + 1, state=state,
                    ttft_ms=ttft, duration_ms=(time.monotonic() - start) * 1000,
                    input_tokens=report.get("prompt_eval_count"), output_tokens=report.get("eval_count"),
                    provider_duration_ns=report.get("total_duration"), cost=None,
                    cost_reason="local_inference_electricity_not_measured",
                )
            if observed or not retryable or attempt == self.config["model_retries"]:
                raise APIError(502, "Модель временно недоступна.")
            self.retries += 1
            self.delay(0.3)
