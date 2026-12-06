"""A small read-only GitHub MCP server with an optional offline fixture."""

import argparse
import json
import os
import re
import sys
from urllib.parse import urlencode

from .http import request_json


ISSUES = {
    "name": "list_issues",
    "description": "Список открытых задач публичного GitHub-репозитория, без pull request. Например owner=python, repo=cpython.",
    "inputSchema": {
        "type": "object",
        "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}},
        "required": ["owner", "repo"],
        "additionalProperties": False,
    },
}


def format_issue_result(result, *, markdown=True):
    """Make a successful GitHub MCP result readable without another LLM call."""
    if not isinstance(result, dict) or result.get("isError") or result.get("error"):
        return ""
    try:
        issues = json.loads(result["content"][0]["text"])
    except (ValueError, TypeError, KeyError, IndexError):
        return ""
    if not isinstance(issues, list):
        return ""
    if not issues:
        return "GitHub вернул пустой список открытых задач."
    lines = []
    for issue in issues[:10]:
        if not isinstance(issue, dict):
            continue
        number, title, url = issue.get("number"), issue.get("title"), issue.get("html_url")
        if type(number) is not int or not isinstance(title, str) or not isinstance(url, str):
            continue
        if not re.fullmatch(r"https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/issues/[0-9]+", url):
            continue
        title = " ".join(title.split())[:240]
        if markdown:
            title = re.sub(r"([\\\[\]`*_~])", r"\\\1", title)
            lines.append(f"- [#{number}]({url}) — {title}")
        else:
            lines.append(f"#{number}  {title}\n  {url}")
    return "\n".join(lines)


def list_issues(arguments, fixture):
    owner = arguments["owner"]
    repo = arguments["repo"]
    if not all(re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", value) and value not in (".", "..") for value in (owner, repo)):
        raise ValueError("Ожидаются имя владельца и имя репозитория")
    if fixture:
        return [{
            "number": 7, "title": "Добавить отчёт к лабораторной", "fixture": True,
            "html_url": f"https://github.com/{owner}/{repo}/issues/7",
        }]
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "study-assistant"}
    token = os.environ.get("STUDY_GITHUB_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    query = urlencode({"state": "open", "per_page": 30})
    items, _ = request_json(
        f"https://api.github.com/repos/{owner}/{repo}/issues?{query}", headers=headers, service="GitHub",
    )
    return [{key: item[key] for key in ("number", "title", "html_url")}
            for item in items if "pull_request" not in item][:10]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", action="store_true")
    args = parser.parse_args()
    initialized = False
    for line in sys.stdin:
        identifier = None
        try:
            request = json.loads(line)
            method = request["method"]
            identifier = request.get("id")
            params = request.get("params", {})
            if method == "notifications/initialized":
                initialized = True
                continue
            if identifier is None:
                continue
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "study-github", "version": "0.1.0"},
                }
            elif initialized and method == "tools/list":
                result = {"tools": [ISSUES]}
            elif initialized and method == "tools/call" and params.get("name") == ISSUES["name"]:
                try:
                    items = list_issues(params["arguments"], args.fixture)
                    result = {"content": [{"type": "text", "text": json.dumps(items, ensure_ascii=False)}]}
                except Exception as exc:
                    result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            else:
                print(json.dumps({"jsonrpc": "2.0", "id": identifier,
                                  "error": {"code": -32601, "message": "Method not found"}}), flush=True)
                continue
            response = {"jsonrpc": "2.0", "id": identifier, "result": result}
        except (ValueError, KeyError, TypeError) as exc:
            response = {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32600, "message": str(exc)}}
        print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
