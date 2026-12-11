import hmac
import json
import os
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "data/service_state.json"
IDENTITIES = ("alice", "anton", "olga", "boris")
NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z")


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class DropResponse(Exception):
    pass


def fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def token(user):
    return os.environ.get(f"NIMBUS_TOKEN_{user.upper()}", "")


def test_key():
    return os.environ.get("NIMBUS_TEST_KEY", "")


def matches(value, expected):
    return bool(expected) and hmac.compare_digest(value.encode(), expected.encode())


def checked_name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise APIError(422, "Недопустимый идентификатор.")
    return value


def checked_text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise APIError(422, f"Нужен непустой текст длиной до {limit} символов.")
    return value.strip()


def storage_key(principal):
    return principal["workspace"], principal["tenant_id"], principal["user_id"]


def auth_headers(principal):
    headers = {"Authorization": f"Bearer {token(principal['user_id'])}"}
    if principal["workspace"] != "live":
        headers.update({"X-Workspace": principal["workspace"], "X-Test-Key": test_key()})
    return headers


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):
        # URL and request parameters are omitted from operational logs.
        return

    def dispatch(self):
        try:
            path = urlsplit(self.path).path
            self.route(path.strip("/").split("/"))
        except DropResponse:
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except APIError as error:
            self.write_json({"error": str(error)}, error.status)
        except Exception as error:
            print(type(error).__name__, flush=True)
            self.write_json({"error": "Внутренняя ошибка сервиса."}, 500)

    do_GET = do_POST = do_PUT = do_DELETE = dispatch

    def read_json(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= 32_768:
                raise APIError(413, "Слишком большое тело запроса.")
            if not size:
                return {}
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, UnicodeError) as error:
            raise APIError(400, "Ожидается JSON-объект.") from error

    def write_json(self, value, status=200):
        payload = json.dumps(value, ensure_ascii=False, default=str).encode()
        self.write_payload(payload, "application/json; charset=utf-8", status)

    def write_payload(self, payload, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def administrator(self):
        if not matches(self.headers.get("X-Test-Key", ""), test_key()):
            raise APIError(403, "Требуется ключ администратора стенда.")

    def principal(self):
        authorization = self.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise APIError(401, "Требуется действительный токен пользователя.")
        supplied = authorization.removeprefix("Bearer ")
        workspace = checked_name(self.headers.get("X-Workspace", "live"))
        if workspace != "live":
            self.administrator()
        for item in self.server.identities:
            if matches(supplied, token(item["user_id"])):
                return dict(item, workspace=workspace)
        raise APIError(401, "Требуется действительный токен пользователя.")


def serve(handler, port):
    with ThreadingHTTPServer(("0.0.0.0", port), handler) as server:
        server.identities = fixture()["identities"]
        server.serve_forever()
