import json
import os
import queue
import re
import subprocess
import threading
from contextlib import contextmanager


SUPPORTED = {"2025-11-25", "2025-06-18", "2025-03-26"}
SAFE_ENV = ("PATH", "SystemRoot", "WINDIR", "PATHEXT", "SYSTEMDRIVE", "TMP", "TEMP", "TMPDIR")
PREFIX = re.compile(r"[A-Za-z0-9_-]{1,24}")


class StdioMCP:
    def __init__(self, name, config):
        if not PREFIX.fullmatch(name):
            raise ValueError("Имя MCP-сервера должно состоять из букв ASCII, цифр, _ или -")
        self.name = name
        self.command = [config["command"], *config.get("args", [])]
        self.env = {key: os.environ[key] for key in (*SAFE_ENV, *config.get("pass_env", [])) if key in os.environ}
        self.env.update(config.get("env", {}))
        self.cwd = config.get("cwd")

    @contextmanager
    def session(self):
        with subprocess.Popen(
            self.command, cwd=self.cwd, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                rpc = MCPConnection(process, self.name)
                result = rpc.call("initialize", {
                    "protocolVersion": "2025-11-25", "capabilities": {},
                    "clientInfo": {"name": "study-assistant", "version": "0.1.0"},
                })
                if result.get("protocolVersion") not in SUPPORTED:
                    raise ValueError(f"MCP {self.name}: несовместимая версия протокола")
                if "tools" not in result.get("capabilities", {}):
                    raise ValueError(f"MCP {self.name}: сервер не объявил инструменты")
                rpc.send({"method": "notifications/initialized"})
                yield rpc
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()

    def list_tools(self):
        with self.session() as rpc:
            params = {}
            tools = []
            cursors = set()
            while True:
                result = rpc.call("tools/list", params)
                tools.extend(result["tools"])
                cursor = result.get("nextCursor")
                if not cursor:
                    return tools[:50]
                if cursor in cursors or len(cursors) >= 10:
                    raise ValueError(f"MCP {self.name}: некорректная пагинация")
                cursors.add(cursor)
                params = {"cursor": cursor}

    def invoke(self, name, arguments):
        with self.session() as rpc:
            return rpc.call("tools/call", {"name": name, "arguments": arguments})


class MCPConnection:
    def __init__(self, process, server):
        self.process = process
        self.server = server
        self.next_id = 0
        self.responses = queue.Queue(maxsize=32)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            while line := self.process.stdout.readline(262145):
                self.responses.put(line, timeout=1)
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            try:
                self.responses.put_nowait(None)
            except queue.Full:
                pass

    def send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        self.process.stdin.flush()

    def call(self, method, params):
        self.next_id += 1
        identifier = self.next_id
        self.send({"id": identifier, "method": method, "params": params})
        try:
            for _ in range(32):
                line = self.responses.get(timeout=10)
                if line is None or len(line) > 262144:
                    break
                message = json.loads(line)
                if "method" in message and "id" in message:
                    self.send({"id": message["id"], "error": {"code": -32601, "message": "Method not supported"}})
                elif message.get("id") == identifier:
                    if "error" in message:
                        raise ValueError(f"MCP {self.server}: ошибка {method}")
                    return message["result"]
        except queue.Empty:
            pass
        raise ValueError(f"MCP {self.server}: нет корректного ответа на {method}")


def load_servers(path):
    if path is None:
        return []
    config = json.loads(path.read_text(encoding="utf-8"))
    return [StdioMCP(name, item) for name, item in config["mcpServers"].items()]
