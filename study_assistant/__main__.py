import argparse
import json
import sys
import time

from .config import Settings
from .github_mcp import format_issue_result
from .http import ServiceError, request_json
from .mcp import load_servers
from .service import serve
from .storage import format_date


def parse_args():
    parser = argparse.ArgumentParser(description="Ассистент для домашних заданий и учебных файлов")
    parser.add_argument("--port", type=int)
    parser.add_argument("--workspace")
    parser.add_argument("--database")
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve", help="Запустить сервис, очередь и подключённые каналы")
    server.add_argument("--mock", action="store_true", help="Локальный тест без LLM")
    chat = commands.add_parser("chat", help="Отправить запрос, либо открыть интерактивный чат")
    chat.add_argument("message", nargs="*")
    commands.add_parser("reminders", help="Посмотреть напоминания и их состояния")
    commands.add_parser("stats", help="Посмотреть статистику LLM")
    mcp = commands.add_parser("mcp", help="Проверить MCP напрямую")
    mcp.add_argument("repository", nargs="?", metavar="OWNER/REPO",
                     help="Показать открытые задачи репозитория GitHub")
    return parser.parse_args()


def client(base, path, body=None):
    return request_json(base + path, service="Локальный сервис", body=body, timeout=5)[0]


def ask(base, text):
    job = client(base, "/jobs", {"text": text})
    print(f"Задача {job['id'][:8]} в очереди", file=sys.stderr)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        reply = client(base, "/jobs/" + job["id"])
        if reply["state"] in ("done", "failed"):
            print(reply["reply"])
            return reply["state"] == "done"
        time.sleep(0.25)
    print("Сервис продолжает работу. ID задачи: " + job["id"], file=sys.stderr)
    return False


def show_mcp(config, repository):
    servers = load_servers(config)
    if not servers:
        raise ValueError("MCP-серверы не настроены")
    if repository is None:
        for server in servers:
            for tool in server.list_tools():
                print(f"mcp_{server.name}_{tool['name']}")
        return 0
    owner, separator, repo = repository.partition("/")
    if not separator or not owner or not repo or "/" in repo:
        raise ValueError("Укажите репозиторий в формате OWNER/REPO")
    github = next((server for server in servers if server.name == "github"), None)
    if github is None:
        raise ValueError("MCP-сервер github не настроен")
    result = github.invoke("list_issues", {"owner": owner, "repo": repo})
    formatted = format_issue_result(result, markdown=False)
    if formatted:
        print(f"https://github.com/{owner}/{repo}\n\n{formatted}")
        return 0
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1


def main():
    args = parse_args()
    try:
        settings = Settings.load(args)
        base = f"http://127.0.0.1:{settings.port}"
        if args.command == "mcp":
            return show_mcp(settings.mcp_config, args.repository)
        if args.command == "serve":
            serve(settings, args.mock)
        elif args.command == "chat":
            if args.message:
                return 0 if ask(base, " ".join(args.message)) else 1
            while True:
                prompt = input("Вы › ").strip()
                if prompt in ("/exit", "/quit"):
                    break
                if prompt:
                    ask(base, prompt)
        else:
            result = client(base, "/" + args.command)
            if args.command == "reminders":
                for row in result:
                    row["due_at"] = format_date(row["due_at"], settings.timezone)
            print(json.dumps(result, indent=2, ensure_ascii=False))
    except (KeyboardInterrupt, EOFError):
        return 0
    except (ValueError, OSError, ServiceError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
