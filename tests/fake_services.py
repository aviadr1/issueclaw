"""Slack and GitHub stand-ins that speak real HTTP on a local port.

They are deliberately unhelpful in the ways the real services are: Slack can
accept a post and lose the reply, or accept a file and never show it.
"""

import json
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


@contextmanager
def serving(service):
    """Run `service.handle(request)` behind a real HTTP server and set its `url`."""

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            service.handle(self, body)

        do_GET = do_POST = answer

        def reply(self, data, status=200, headers=None):
            payload = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    service.url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield service
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def rate_limited(request, act):
    request.reply({"ok": False, "error": "ratelimited"}, 429, {"Retry-After": "7"})


def refused(request, act):
    """A server error returned before anything happened."""
    request.reply(b"upstream connect error", 503)


def reply_lost(request, act):
    """Slack acts on the request, but the caller only sees a server error."""
    act()
    request.reply(b"upstream timed out", 504)


def connection_dropped(request, act):
    act()
    request.close_connection = True


def truncated(request, act):
    """The reply stops halfway through its JSON."""
    request.reply(json.dumps(act()).encode()[:-5])


def error(code):
    def fault(request, act):
        request.reply({"ok": False, "error": code})

    return fault


class FakeSlack:
    """Channels, messages and files, with one-shot `faults` queued per method."""

    TOKEN = "xoxb-secret-token"

    def __init__(self):
        self.url = ""
        self.messages = defaultdict(list)
        self.files = {}
        self.calls = []
        self.faults = defaultdict(deque)
        self.always = {}  # method -> fault that never goes away
        self.page_size = 2
        self.honors_client_msg_id = False
        # Which routes really put a Canvas on a message. None do by default:
        # Slack still answers ok, exactly as it does in production.
        self.cards = set()
        self.shows_uploaded_files = True
        self.lock = threading.Lock()

    @property
    def everything(self):
        return [m for channel in self.messages.values() for m in channel]

    def called(self, method):
        return [payload for name, payload in self.calls if name == method]

    def handle(self, request, body):
        url = urlsplit(request.path)
        method = url.path.rsplit("/", 1)[-1]
        if request.headers.get("Content-Type", "").startswith("application/json"):
            payload = json.loads(body)
        else:
            query = body.decode() if request.command == "POST" else url.query
            payload = {k: v[0] for k, v in parse_qs(query).items()}
        with self.lock:
            self.calls.append((method, payload))
            queue = self.faults[method]
            fault = queue.popleft() if queue else self.always.get(method)

        def act():
            with self.lock:
                return getattr(self, method.replace(".", "_"))(payload)

        if method != "upload" and (
            request.headers.get("Authorization") != f"Bearer {self.TOKEN}"
        ):
            request.reply({"ok": False, "error": "invalid_auth"})
        elif fault:
            fault(request, act)
        else:
            request.reply(act())

    def new_message(self, channel, **fields):
        message = {"ts": f"{time.time():.6f}", "channel": channel, **fields}
        while any(m["ts"] == message["ts"] for m in self.messages[channel]):
            message["ts"] = f"{float(message['ts']) + 0.000001:.6f}"
        self.messages[channel].insert(0, message)
        return message

    def show(self, message, file):
        message.setdefault("files", []).append({"id": file})
        self.files[file]["shares"].append((message["channel"], message["ts"]))

    def find(self, channel, ts):
        return next((m for m in self.messages[channel] if m["ts"] == ts), None)

    def chat_postMessage(self, payload):
        channel, client_id = payload["channel"], payload.get("client_msg_id")
        for message in self.messages[channel]:
            if (
                self.honors_client_msg_id
                and client_id
                and message.get("client_msg_id") == client_id
            ):
                return {"ok": True, "ts": message["ts"]}
        text = payload.get("text") or payload.get("markdown_text")
        message = self.new_message(
            channel,
            text=text,
            metadata=payload.get("metadata"),
            client_msg_id=client_id,
        )
        route = "unfurl_text" if "text" in payload else "unfurl_markdown"
        for file, info in list(self.files.items()):
            if info["permalink"] not in text or not payload.get("unfurl_links"):
                continue
            if route in self.cards:
                self.show(message, file)
            elif "attachment" in self.cards:
                message["attachments"] = [{"from_url": info["permalink"]}]
        return {"ok": True, "ts": message["ts"]}

    def chat_update(self, payload):
        message = self.find(payload["channel"], payload["ts"])
        if not message:
            return {"ok": False, "error": "message_not_found"}
        for file in payload.get("file_ids", []):
            canvas = self.files[file]["canvas"]
            if ("chat_update" in self.cards) if canvas else self.shows_uploaded_files:
                self.show(message, file)
        return {"ok": True, "ts": message["ts"]}

    def chat_delete(self, payload):
        message = self.find(payload["channel"], payload["ts"])
        if not message:
            return {"ok": False, "error": "message_not_found"}
        self.messages[payload["channel"]].remove(message)
        return {"ok": True}

    def conversations_history(self, payload):
        # Real Slack, tried on 2026-12-22: more than six decimals finds nothing.
        if len(str(payload.get("oldest", "")).partition(".")[2]) > 6:
            return {"ok": True, "messages": [], "response_metadata": {}}

        def included(ts):
            low, high = (
                float(payload.get("oldest", 0)),
                float(payload.get("latest", 9e12)),
            )
            return low <= ts <= high if payload.get("inclusive") else low < ts < high

        found = [
            {
                key: value
                for key, value in message.items()
                if value is not None
                and (key != "metadata" or payload.get("include_all_metadata"))
            }
            for message in self.messages[payload["channel"]]
            if included(float(message["ts"]))
        ]
        start = int(payload.get("cursor") or 0)
        end = start + self.page_size
        return {
            "ok": True,
            "messages": found[start:end],
            "response_metadata": {"next_cursor": str(end) if end < len(found) else ""},
        }

    def new_file(self, canvas):
        file = f"F{len(self.files) + 1:04}"
        self.files[file] = {
            "canvas": canvas,
            "permalink": f"https://workspace.example/docs/{file}",
            "shares": [],
        }
        return file

    def canvases_create(self, payload):
        return {"ok": True, "canvas_id": self.new_file(canvas=True)}

    def canvases_delete(self, payload):
        del self.files[payload["canvas_id"]]
        return {"ok": True}

    def files_delete(self, payload):
        del self.files[payload["file"]]
        return {"ok": True}

    def files_info(self, payload):
        info = self.files[payload["file"]]
        shares = defaultdict(list)
        for channel, ts in info["shares"]:
            shares[channel].append({"ts": ts})
        return {
            "ok": True,
            "file": {"permalink": info["permalink"], "shares": {"public": shares}},
        }

    def files_getUploadURLExternal(self, payload):
        return {
            "ok": True,
            "upload_url": self.url + "/upload",
            "file_id": self.new_file(canvas=False),
        }

    def upload(self, payload):
        return {}

    def files_completeUploadExternal(self, payload):
        for item in json.loads(payload["files"]):
            if self.files[item["id"]]["canvas"] and "share" not in self.cards:
                return {"ok": False, "error": "file_not_found"}
            if "channel_id" in payload:
                message = self.new_message(
                    payload["channel_id"], text=payload.get("initial_comment")
                )
                self.show(message, item["id"])
        return {"ok": True, "files": []}


class FakeGitHub:
    """Branch files plus workflow runs and jobs, served in small pages."""

    REPOSITORY = "example/consumer"
    TOKEN = "ghs-secret-token"

    def __init__(self):
        self.url = ""
        self.files = {}  # (branch, path) -> text
        self.runs = defaultdict(list)  # workflow file -> runs
        self.jobs = defaultdict(list)  # run id -> jobs
        self.faults = defaultdict(deque)  # first path segment -> faults
        self.page_size = 2
        self.overstated_total = 0

    def add_run(self, workflow, created, jobs, *, status="completed", **fields):
        number = 100 + sum(len(runs) for runs in self.runs.values())
        run = {
            "id": number,
            "created_at": created,
            "status": status,
            "conclusion": None if status != "completed" else "failure",
            "run_attempt": 1,
            "html_url": f"https://github.example/runs/{number}",
            **fields,
        }
        self.runs[workflow].append(run)
        for name, outcome, *attempt in jobs:
            # "queued" waits for a runner; "no runner" failed without getting one.
            result = {"queued": None, "no runner": "failure"}.get(outcome, outcome)
            waiting = outcome in {"queued", "no runner", "skipped"}
            running = "queued" if outcome == "queued" else "in_progress"
            self.jobs[number].append(
                {
                    "name": name,
                    "status": "completed" if result else running,
                    "conclusion": result,
                    "run_attempt": attempt[0] if attempt else 1,
                    "steps": [] if waiting else [{"name": "Set up job"}],
                    "created_at": created,
                    "started_at": created,
                    "completed_at": created if result else None,
                }
            )
        return run

    def handle(self, request, body):
        url = urlsplit(request.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        prefix = f"/repos/{self.REPOSITORY}/"
        if (
            not url.path.startswith(prefix)
            or request.headers.get("Authorization") != f"Bearer {self.TOKEN}"
        ):
            return request.reply({"message": "Not Found"}, 404)
        kind, _, rest = url.path.removeprefix(prefix).partition("/")
        if self.faults[kind]:
            return self.faults[kind].popleft()(request, lambda: {"message": "ok"})
        if kind == "contents":
            text = self.files.get((query["ref"], rest))
            if text is None:
                return request.reply({"message": "Not Found"}, 404)
            return request.reply(text.encode())
        _, name, what = rest.split("/")
        if what == "runs":
            if name not in self.runs:
                return request.reply({"message": "Not Found"}, 404)
            low, high = query["created"].split("..")
            items = [r for r in self.runs[name] if low <= r["created_at"] <= high]
        else:
            what = "jobs"
            latest = max((j["run_attempt"] for j in self.jobs[int(name)]), default=1)
            items = [
                j
                for j in self.jobs[int(name)]
                if query.get("filter") == "all" or j["run_attempt"] == latest
            ]
        size = min(self.page_size, int(query["per_page"]))
        start = (int(query["page"]) - 1) * size
        request.reply(
            {
                "total_count": len(items) + self.overstated_total,
                "workflow_runs" if what == "runs" else "jobs": items[
                    start : start + size
                ],
            }
        )
