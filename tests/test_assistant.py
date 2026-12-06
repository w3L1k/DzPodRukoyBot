import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from study_assistant.agent import Agent, Context
from study_assistant.config import Settings
from study_assistant.gateway import Gateway, MockGateway
from study_assistant.http import ServiceError, request_json
from study_assistant.integrations import configured_integrations
from study_assistant.mcp import StdioMCP
from study_assistant.storage import Store
from study_assistant.telegram import Telegram
from study_assistant.telegram_format import markdown_parser
from study_assistant.telemetry import Trace
from study_assistant.tools import StudyTools
from study_assistant.workspace import DockerSandbox, Skills, Workspace


PROJECT = Path(__file__).resolve().parents[1]
TIMEZONE = ZoneInfo("Europe/Moscow")


class AssistantTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        tmp = Path(self.temp.name)
        root = tmp / "workspace"
        shutil.copytree(PROJECT / "examples" / "workspace", root)
        self.settings = Settings(
            workspace=root, database=tmp / "db.sqlite3", timezone=TIMEZONE, port=8765,
            gateway_url="http://gateway.invalid/v1", gateway_key="test-key", model="chat",
            embedding_model="embed", context_window=16000, response_tokens=1000, max_steps=10,
            telegram_token="", telegram_chat="42", docker_image="", powershell_image="",
            mcp_config=None, otlp_url="",
        )
        self.store = Store(self.settings.database)
        self.workspace = Workspace(root)
        self.gateway = MockGateway(self.store)
        self.tools = self.make_tools(self.gateway)

    def make_tools(self, gateway):
        return StudyTools(
            self.store, self.settings, self.workspace, Skills(self.workspace.root),
            DockerSandbox(self.workspace, "", ""), gateway, [], [],
        )

    def trace(self):
        return Trace("a" * 32, "")

    def turn(self, prompt, source="cli", gateway=None):
        gateway = gateway or self.gateway
        tools = self.tools if gateway is self.gateway else self.make_tools(gateway)
        job_id = self.store.enqueue(prompt, source)
        job = self.store.claim_turn()
        self.assertEqual(job["id"], job_id)
        reply, messages = Agent(self.store, gateway, tools, self.settings).respond(prompt, self.trace())
        self.store.finish_turn(job_id, reply, messages)
        return reply, messages

    def tool(self, name, args=None, channel="cli"):
        reply, _ = self.turn(":tool " + name + " " + json.dumps(args or {}, ensure_ascii=False), channel)
        return json.loads(reply)

    def test_homework_from_telegram_continues_in_cli_and_reminder_survives_restart(self):
        item = self.tool("add_homework", {
            "subject": "Базы данных", "description": "Сделать лабу №2", "due_at": "2026-12-11T18:00",
        }, "telegram")
        reply, _ = self.turn(":history")
        self.assertIn("Базы данных", reply)
        for path in ("sql/lab2.sql", "sql/report.md"):
            self.tool("attach_file", {"homework_id": item["id"], "path": path})
        result = self.tool("check_files", {"homework_id": item["id"]})
        self.assertEqual([file["exists"] for file in result["files"]], [True, False])
        future = (datetime.now(TIMEZONE) + timedelta(seconds=3)).isoformat()
        reminder = self.tool("schedule_reminder", {"text": "Сдать лабу", "at": future, "homework_id": item["id"]})
        self.assertEqual(self.store.job(reminder["id"])["state"], "pending")
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET due_at = 0 WHERE id = ?", (reminder["id"],))
        reopened = Store(self.settings.database)
        reopened.recover()
        self.assertEqual([row["id"] for row in reopened.release_reminders()], [reminder["id"]])
        self.assertEqual(reopened.job(reminder["id"])["reply"], "Сдать лабу")
        self.assertEqual(reopened.next_delivery("42")["id"], reminder["id"])
        self.assertEqual(reopened.release_reminders(), [])

    def test_atomic_save_and_scoped_file_instructions(self):
        path = "sql/lab2.sql"
        source = self.workspace.read(path)
        self.assertEqual([item["path"] for item in source["agents"]], ["AGENTS.md", "sql/AGENTS.md"])
        self.assertIn("ORDER BY", source["content"])
        denied = self.tool("edit_file", {"path": path, "old": "DESC", "new": "ASC"})
        self.assertIn("read_file", denied["error"])
        tools = self.tools.registry(self.trace())
        tools["read_file"].run({"path": path})
        tools["edit_file"].run({"path": path, "old": "DESC", "new": "ASC"})
        self.assertIn("ASC", self.workspace.read(path)["content"])
        self.assertEqual(self.tools.skills.catalog()[0]["name"], "submission-check")
        self.assertIn("check_files", self.tools.skills.load("submission-check")["instructions"])
        for bad in ("../db.sqlite3", ".env", "/etc/passwd"):
            with self.assertRaises(ValueError):
                self.workspace.read(bad)
        link = self.workspace.root / "escape"
        link.symlink_to(self.settings.database)
        with self.assertRaises(ValueError):
            self.workspace.read("escape")

    def test_openai_protocol_and_cost_accounting(self):
        headers = Message()
        headers["x-litellm-response-cost"] = "0.001"
        responses = [
            {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "test-call", "type": "function", "function": {
                    "name": "add_homework", "arguments": '{"subject":"Математика","description":"ДЗ"}',
                }}
            ]}}], "usage": {"prompt_tokens": 25, "completion_tokens": 12}},
            {"choices": [{"message": {"role": "assistant", "content": "Готово"}}],
             "usage": {"prompt_tokens": 40, "completion_tokens": 6}},
        ]
        gateway = Gateway(self.settings, self.store)
        with patch("study_assistant.gateway.request_json", side_effect=[(item, headers) for item in responses]) as http:
            reply, messages = self.turn("Добавь ДЗ по математике", gateway=gateway)
        self.assertEqual(reply, "Готово")
        self.assertEqual(messages[2]["tool_call_id"], "test-call")
        self.assertEqual(self.store.list_homework()[0]["subject"], "Математика")
        for request in http.call_args_list:
            self.assertEqual(request.args[0], self.settings.gateway_url + "/chat/completions")
            self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer test-key")
            self.assertIn("traceparent", request.kwargs["headers"])
        self.assertIn("tools", http.call_args_list[0].kwargs["body"])
        self.assertEqual(http.call_args_list[1].kwargs["body"]["messages"][-1]["tool_call_id"], "test-call")
        self.assertEqual(self.store.stats()["reported_cost_usd"], 0.002)

    def test_gateway_retries_llm_only_after_tool_call(self):
        headers = Message()
        before_tool = {"choices": [{"message": {"role": "assistant", "tool_calls": [
            {"id": "save", "type": "function", "function": {
                "name": "add_homework", "arguments": '{"subject":"Математика","description":"ДЗ"}',
            }},
        ]}}]}
        after_tool = {"choices": [{"message": {"role": "assistant", "content": "Готово"}}]}
        gateway = Gateway(self.settings, self.store)
        responses = [(before_tool, headers), ServiceError("LLM-шлюз", 429, 3), (after_tool, headers)]
        with (
            patch("study_assistant.gateway.request_json", side_effect=responses) as http,
            patch("study_assistant.gateway.sleep") as wait,
        ):
            reply, _ = self.turn("Добавь ДЗ по математике", gateway=gateway)
        self.assertEqual(reply, "Готово")
        wait.assert_called_once_with(3)
        self.assertEqual(len(self.store.list_homework()), 1)
        self.assertEqual(http.call_args_list[1].kwargs["body"], http.call_args_list[2].kwargs["body"])

    def test_gateway_preserves_long_retry_after(self):
        headers = Message()
        headers["Retry-After"] = "60"
        error = HTTPError(self.settings.gateway_url, 429, "Too Many Requests", headers, BytesIO(b"{}"))
        with patch("study_assistant.http.urlopen", side_effect=error):
            with self.assertRaises(ServiceError) as raised:
                request_json(self.settings.gateway_url, service="LLM-шлюз")
        self.assertEqual(raised.exception.retry_after, 60)
        gateway = Gateway(self.settings, self.store)
        with (
            patch("study_assistant.gateway.request_json", side_effect=raised.exception) as http,
            patch("study_assistant.gateway.sleep") as wait,
        ):
            with self.assertRaises(ServiceError):
                gateway.chat([{"role": "user", "content": "Привет"}], [], 100, self.trace())
        http.assert_called_once()
        wait.assert_not_called()

    def test_github_results_remain_visible_when_gateway_stays_rate_limited(self):
        gateway = Gateway(self.settings, self.store)
        tools = self.make_tools(gateway)
        server = StdioMCP("github", {
            "command": sys.executable, "cwd": str(PROJECT),
            "args": ["-m", "study_assistant.github_mcp", "--fixture"],
        })
        tools.servers = [server]
        tools.discover()
        before_tool = {"choices": [{"message": {"role": "assistant", "tool_calls": [
            {"id": "issues", "type": "function", "function": {
                "name": "mcp_github_list_issues", "arguments": '{"owner":"example","repo":"study"}',
            }},
        ]}}]}
        responses = [(before_tool, Message())] + [ServiceError("LLM-шлюз", 429)] * 3
        with (
            patch("study_assistant.gateway.request_json", side_effect=responses),
            patch("study_assistant.gateway.sleep"),
            patch.object(server, "invoke", wraps=server.invoke) as invoke,
        ):
            reply, messages = Agent(self.store, gateway, tools, self.settings).respond("Покажи задачи", self.trace())
        invoke.assert_called_once_with("list_issues", {"owner": "example", "repo": "study"})
        self.assertIn("HTTP 429", reply)
        self.assertIn("[#7](https://github.com/example/study/issues/7)", reply)
        self.assertIn("Добавить отчёт", reply)
        self.assertEqual(messages[-1]["content"], reply)

    def test_stdio_mcp_discovery_and_invoke(self):
        server = StdioMCP("github", {
            "command": sys.executable, "cwd": str(PROJECT),
            "args": ["-m", "study_assistant.github_mcp", "--fixture"],
        })
        self.tools.servers = [server]
        self.tools.discover()
        result = self.tool("mcp_github_list_issues", {"owner": "example", "repo": "study"})
        self.assertTrue(json.loads(result["content"][0]["text"])[0]["fixture"])

    def test_direct_mcp_cli_works_without_assistant_server_or_gateway(self):
        args = [sys.executable, "-m", "study_assistant", "mcp"]
        env = dict(os.environ, STUDY_MCP_CONFIG=str(PROJECT / "examples" / "mcp.mock.json"),
                   STUDY_GATEWAY_URL="http://127.0.0.1:1/v1")
        catalog = subprocess.run(args, cwd=PROJECT, env=env, check=True, capture_output=True, text=True, timeout=10)
        issues = subprocess.run([*args, "example/study"], cwd=PROJECT, env=env,
                                check=True, capture_output=True, text=True, timeout=10)
        self.assertIn("mcp_github_list_issues", catalog.stdout)
        self.assertIn("https://github.com/example/study/issues/7", issues.stdout)

    def test_compaction_preserves_recent_and_source_turns(self):
        for i in range(10):
            job_id = self.store.enqueue(f"turn-{i}", "cli")
            self.store.finish_turn(job_id, "OK", [
                {"role": "user", "content": f"turn-{i} " + "русская история " * 20},
                {"role": "assistant", "content": "OK"},
            ])
        context = Context(self.store, self.gateway, 3500)
        prefix = context.prepare({"role": "system", "content": "study"}, [
            {"role": "user", "content": "current"}
        ], [], self.trace())
        summary, remaining = self.store.history()
        self.assertIn("Локальное резюме", summary)
        self.assertIn("turn-9", prefix[-2]["content"])
        self.assertLess(len(remaining), 10)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 10)

    def test_vector_storage_and_retrieval(self):
        self.tool("remember", {"text": "Проект базы данных SQLite"})
        self.tool("remember", {"text": "Геометрия треугольники"})
        matches = self.tool("recall", {"query": "SQLite базы данных"})
        self.assertEqual(matches[0]["text"], "Проект базы данных SQLite")

    def test_delivery_and_deduplication(self):
        identifier = "tg:19"
        self.store.enqueue("просмотр", "telegram", "42", identifier)
        self.store.enqueue("просмотр", "telegram", "42", identifier)
        self.assertEqual(self.store.claim_turn()["id"], identifier)
        self.assertIsNone(self.store.claim_turn())
        self.store.finish_turn(identifier, "готово", [{"role": "assistant", "content": "готово"}])
        telegram = Telegram("fixture", "42", self.store)
        stop = threading.Event()
        with patch.object(telegram, "call", side_effect=lambda *_: stop.set()) as call:
            telegram.deliver(stop)
        call.assert_called_once_with("sendMessage", {"chat_id": "42", "text": "готово"})
        self.assertIsNone(self.store.next_delivery("42"))

    @unittest.skipUnless(markdown_parser(), "Optional Markdown parser is not installed")
    def test_delivery_resumes_formatted_parts(self):
        identifier = self.store.enqueue("просмотр", "telegram", "42")
        self.store.finish_turn(identifier, "**" + "0" * 1900 + "**", [{"role": "assistant", "content": "готово"}])
        first = Telegram("fixture", "42", self.store)
        parts = first.delivery_parts(self.store.next_delivery("42"))
        self.store.delivery_progress(identifier, 1, False)

        reopened = Store(self.settings.database)
        telegram = Telegram("fixture", "42", reopened)
        stop = threading.Event()
        with patch.object(telegram, "call", side_effect=lambda *_: stop.set()) as call:
            telegram.deliver(stop)
        call.assert_called_once_with("sendMessage", {"chat_id": "42", **parts[1]})
        self.assertIn("entities", parts[1])
        self.assertEqual(reopened.get_meta(f"telegram_delivery:{identifier}"), "")

    def test_telegram_can_send_plain_text_if_entities_are_rejected(self):
        part = {"text": "готово", "entities": [{"type": "bold", "offset": 0, "length": 6}]}
        telegram = Telegram("fixture", "42", self.store)
        with patch.object(telegram, "call", side_effect=[ServiceError("Telegram", 400), None]) as call:
            telegram.send_part(part)
        self.assertEqual(call.call_args_list[0].args, ("sendMessage", {"chat_id": "42", **part}))
        self.assertEqual(call.call_args_list[1].args, ("sendMessage", {"chat_id": "42", "text": "готово"}))

    def test_telegram_accepts_only_the_owner_chat(self):
        telegram = Telegram("fixture", "42", self.store)
        stop = threading.Event()
        updates = [
            {"update_id": 1, "message": {"chat": {"id": 13, "type": "private"}, "text": "ignore"}},
            {"update_id": 2, "message": {"chat": {"id": 42, "type": "private"}, "text": "покажи ДЗ"}},
        ]

        def fake_updates(*args, **kwargs):
            stop.set()
            return updates

        with patch.object(telegram, "call", side_effect=fake_updates):
            telegram.receive(stop)
        job = self.store.claim_turn()
        self.assertEqual(job["body"], "покажи ДЗ")
        self.assertEqual(job["telegram_chat"], "42")
        self.assertEqual(self.store.get_meta("telegram_offset"), "3")
        self.assertIsNone(self.store.claim_turn())

    def test_docker_cli_has_no_host_fallback(self):
        sandbox = DockerSandbox(self.workspace, "fixture", "fixture-pwsh")
        with patch("study_assistant.workspace.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "Docker"):
                sandbox.run("ls")

    def test_calendar_recurrence(self):
        try:
            import recurring_ical_events
        except ModuleNotFoundError:
            self.skipTest("Optional calendar dependencies are not installed")
        with patch.dict("os.environ", {"STUDY_EXTERNAL_ICS": str(PROJECT / "examples" / "calendar.ics")}):
            tool = next(item for item in configured_integrations(TIMEZONE) if item.name == "external_calendar")
            dates = tool.run({"start": "2026-12-07T00:00", "end": "2026-12-22T00:00"})
        self.assertEqual(len(dates), 2)
        self.assertTrue(dates[1]["start"].startswith("2026-12-15"))


if __name__ == "__main__":
    unittest.main()
