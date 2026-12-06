import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen


PROJECT = Path(__file__).resolve().parents[1]


def local_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class HTTPServiceTest(unittest.TestCase):
    def setUp(self):
        try:
            self.port = local_port()
        except PermissionError:
            self.skipTest("Sandbox prohibits loopback sockets")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def cli(self, *args):
        return [sys.executable, "-m", "study_assistant", "--port", str(self.port),
                "--database", str(Path(self.tmp.name) / "test.sqlite3"), *args]

    def start(self, *args, env=None):
        process = subprocess.Popen(
            self.cli("serve", *args), cwd=PROJECT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.stderr.close)
        self.addCleanup(self.stop, process)
        for _ in range(80):
            if process.poll() is not None:
                self.fail(process.stderr.read())
            try:
                self.get("/health")
                return
            except OSError:
                time.sleep(0.05)
        self.fail("Assistant didn't start")

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)

    def get(self, path):
        with urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=3) as response:
            return response.read().decode()

    def chat(self, prompt):
        return subprocess.run(self.cli("chat", prompt), cwd=PROJECT, capture_output=True, text=True, timeout=15)

    def test_mock_cli_server_and_dashboard(self):
        self.start("--mock")
        reply = self.chat(':tool mcp_github_list_issues {"owner":"student","repo":"demo"}')
        self.assertEqual(reply.returncode, 0, reply.stderr)
        self.assertTrue(json.loads(json.loads(reply.stdout)["content"][0]["text"])[0]["fixture"])
        self.assertIn("Расход модели", self.get("/"))
        self.assertEqual(json.loads(self.get("/stats"))["calls"], 2)

    def test_live_gateway_adapter_with_local_http_double(self):
        requests = []

        class FakeGateway(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, payload, self.headers.get("Authorization")))
                source = payload["messages"][-1]
                message = {"role": "assistant", "content": "ДЗ сохранено. ID: 1"}
                if source["role"] == "user":
                    message = {"role": "assistant", "content": None, "tool_calls": [{
                        "id": "test-call", "type": "function", "function": {
                            "name": "add_homework", "arguments": '{"subject":"Алгебра","description":"№7"}',
                        },
                    }]}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("x-litellm-response-cost", "0.001")
                self.end_headers()
                self.wfile.write(json.dumps({
                    "choices": [{"message": message}], "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }).encode())

        gateway = ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway)
        thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        env = {
            **os.environ,
            "STUDY_GATEWAY_URL": f"http://127.0.0.1:{gateway.server_port}/v1",
            "STUDY_GATEWAY_KEY": "fixture",
            "STUDY_TELEGRAM_TOKEN": "", "STUDY_TELEGRAM_CHAT_ID": "",
            "STUDY_MCP_CONFIG": "", "STUDY_OTLP_TRACES_URL": "",
        }
        self.start(env=env)
        reply = self.chat("Добавь задание по алгебре")
        self.assertEqual(reply.returncode, 0, reply.stderr)
        self.assertIn("ID: 1", reply.stdout)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0][0], "/v1/chat/completions")
        self.assertEqual(requests[0][2], "Bearer fixture")
        self.assertEqual(requests[1][1]["messages"][-1]["tool_call_id"], "test-call")
        self.assertEqual(json.loads(self.get("/stats"))["calls_with_cost"], 2)
