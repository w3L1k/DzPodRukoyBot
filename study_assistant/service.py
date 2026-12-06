import hashlib
import html
import json
import logging
import os
import sys
import threading
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .agent import Agent
from .gateway import Gateway, MockGateway
from .integrations import configured_integrations
from .mcp import StdioMCP, load_servers
from .storage import Store
from .telegram import Telegram
from .telemetry import Trace, log
from .tools import StudyTools
from .workspace import DockerSandbox, Skills, Workspace


@contextmanager
def database_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+b") as lockfile:
        try:
            if os.name == "nt":
                import msvcrt
                if not lockfile.seek(0, 2):
                    lockfile.write(b"0")
                    lockfile.flush()
                lockfile.seek(0)
                msvcrt.locking(lockfile.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("Эта база уже используется другим экземпляром ассистента") from exc
        yield


def dashboard(stats):
    header = "<tr><th>Операция</th><th>Модель</th><th>Вход</th><th>Выход</th><th>USD</th><th>Трасса</th></tr>"
    rows = []
    for row in stats["recent"]:
        values = [row["operation"], row["model"], row["input_tokens"], row["output_tokens"],
                  f'{row["cost"]:.6f}' if row["cost"] is not None else "—", row["trace_id"]]
        rows.append("<tr>" + "".join(f"<td>{html.escape(str(item))}</td>" for item in values) + "</tr>")
    reported = stats["reported_cost_usd"]
    cost = f"${reported:.6f}" if reported is not None else "нет данных"
    return f"""<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Расход модели</title><style>
body {{font: 16px system-ui; margin: 3rem auto; padding: 0 1.25rem; max-width: 68rem; color: #20232b;}}
h1 {{font-size: 2rem;}} table {{width: 100%; border-collapse: collapse; text-align: left;}}
th, td {{padding: .6rem; border-bottom: 1px solid #dfe4ea;}} td:last-child {{font-family: monospace;}}
section {{overflow-x: auto;}}
</style><main><h1>Расход модели</h1>
<p>Вызовы {stats["calls"]} · Входные токены {stats["input_tokens"]} · Выходные токены {stats["output_tokens"]}</p>
<p>Расход по данным шлюза {cost} · Оценено вызовов {stats["calls_with_cost"]} из {stats["calls"]}</p>
<section><table>{header}{''.join(rows)}</table></section></main></html>"""


def handler_for(store, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def respond(self, status, content, mime="application/json"):
            data = (json.dumps(content, ensure_ascii=False) if mime == "application/json" else content).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                return

        def local(self):
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if self.headers.get("Host") not in hosts or self.headers.get("Origin") not in (
                None, f"http://127.0.0.1:{port}", f"http://localhost:{port}",
            ):
                self.respond(403, {"error": "Доступен только локальный интерфейс"})
                return False
            return True

        def do_GET(self):
            if not self.local():
                return
            if self.path == "/health":
                self.respond(200, {"ok": True})
            elif self.path.startswith("/jobs/"):
                job = store.job(self.path.removeprefix("/jobs/"))
                self.respond(200, job) if job else self.respond(404, {"error": "Задача не найдена"})
            elif self.path == "/reminders":
                self.respond(200, store.reminders())
            elif self.path == "/stats":
                self.respond(200, store.stats())
            elif self.path == "/":
                self.respond(200, dashboard(store.stats()), "text/html")
            else:
                self.respond(404, {"error": "Не найдено"})

        def do_POST(self):
            if not self.local():
                return
            if self.path != "/jobs":
                self.respond(404, {"error": "Не найдено"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536 or self.headers.get_content_type() != "application/json":
                    raise ValueError
                text = json.loads(self.rfile.read(size))["text"]
                if not isinstance(text, str) or not text.strip() or len(text) > 8000:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                self.respond(400, {"error": "Нужен JSON с полем text до 8000 символов"})
                return
            self.respond(202, {"id": store.enqueue(text.strip(), "cli")})

    return Handler


def work_turns(store, agent, settings, stop):
    while not stop.is_set():
        job = store.claim_turn()
        if not job:
            stop.wait(0.2)
            continue
        trace_id = hashlib.sha256(job["id"].encode()).hexdigest()[:32]
        trace = Trace(trace_id, settings.otlp_url)
        try:
            with trace.span("turn", root=True):
                reply, messages = agent.respond(job["body"], trace)
                store.finish_turn(job["id"], reply, messages)
        except Exception as exc:
            if isinstance(exc, ValueError):
                details = str(exc)
            elif hasattr(exc, "status"):
                details = str(exc)
            else:
                details = "Внутренняя ошибка. Проверьте структурированные логи."
            store.finish_turn(job["id"], details)
            log("turn_failed", trace_id=trace_id, error=type(exc).__name__)
        finally:
            trace.export()


def work_reminders(store, stop):
    while not stop.is_set():
        for job in store.release_reminders():
            log("reminder_ready", job_id=job["id"])
        stop.wait(0.25)


def serve(settings, use_mock=False):
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if use_mock:
        settings = replace(settings, telegram_chat="", telegram_token="", otlp_url="")
        servers = [StdioMCP("github", {
            "command": sys.executable, "args": ["-m", "study_assistant.github_mcp", "--fixture"],
        })]
        integrations = []
    else:
        servers = load_servers(settings.mcp_config)
        integrations = configured_integrations(settings.timezone)
    with database_lock(settings.database):
        store = Store(settings.database)
        workspace = Workspace(settings.workspace)
        gateway = MockGateway(store) if use_mock else Gateway(settings, store)
        tools = StudyTools(
            store, settings, workspace, Skills(workspace.root),
            DockerSandbox(workspace, settings.docker_image, settings.powershell_image),
            gateway, servers, integrations,
        )
        tools.discover()
        agent = Agent(store, gateway, tools, settings)
        stop = threading.Event()
        with ThreadingHTTPServer(("127.0.0.1", settings.port), handler_for(store, settings.port)) as server:
            store.recover()
            workers = [(work_turns, (store, agent, settings, stop)), (work_reminders, (store, stop))]
            if settings.telegram_token and settings.telegram_chat:
                telegram = Telegram(settings.telegram_token, settings.telegram_chat, store)
                workers.extend([(telegram.receive, (stop,)), (telegram.deliver, (stop,))])
            for target, args in workers:
                threading.Thread(target=target, args=args, daemon=True).start()
            log("started", port=settings.port, mock=use_mock, telegram=bool(
                settings.telegram_token and settings.telegram_chat), mcp_tools=len(tools.remote))
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
