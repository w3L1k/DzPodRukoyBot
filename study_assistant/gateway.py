import json
import math
from time import sleep
from uuid import uuid4

from .http import ServiceError, request_json


class Gateway:
    def __init__(self, settings, store):
        self.settings = settings
        self.store = store
        self.embedding_model = settings.embedding_model

    def request(self, endpoint, body, model, operation, trace):
        headers = {}
        if self.settings.gateway_key:
            headers["Authorization"] = f"Bearer {self.settings.gateway_key}"
        payload = {"model": model, **body}
        remaining_wait = 20
        for retry_delay in (2, 4, None):
            try:
                with trace.span(f"llm.{operation}") as traceparent:
                    response, response_headers = request_json(
                        self.settings.gateway_url + endpoint, service="LLM-шлюз", body=payload,
                        headers={**headers, "traceparent": traceparent}, timeout=45,
                    )
                break
            except ServiceError as exc:
                if exc.status != 429 or retry_delay is None:
                    raise
                wait = max(retry_delay, exc.retry_after)
                if wait > remaining_wait:
                    raise
                sleep(wait)
                remaining_wait -= wait
        usage = response.get("usage") or {}
        cost = response_headers.get("x-litellm-response-cost")
        try:
            cost = float(cost)
            if not math.isfinite(cost) or cost < 0:
                cost = None
        except (TypeError, ValueError):
            cost = None
        self.store.record_usage(
            trace.trace_id, operation, response.get("model") or model,
            int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0), cost,
        )
        return response

    def chat(self, messages, tools, max_tokens, trace, operation="chat"):
        body = {"messages": messages, "max_tokens": max_tokens}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        response = self.request("/chat/completions", body, self.settings.model, operation, trace)
        try:
            message = response["choices"][0]["message"]
            return {key: message[key] for key in ("role", "content", "tool_calls") if key in message}
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("Шлюз не вернул сообщение модели") from exc

    def embed(self, text, trace):
        response = self.request("/embeddings", {"input": text}, self.embedding_model, "embedding", trace)
        try:
            vector = [float(item) for item in response["data"][0]["embedding"]]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError("Шлюз не вернул эмбеддинг") from exc
        return normalize(vector)


def normalize(vector):
    length = math.hypot(*vector)
    if not math.isfinite(length) or length == 0:
        raise ValueError("Некорректный эмбеддинг")
    return [component / length for component in vector]


class MockGateway:
    """Explicit local test commands through the same native tool-call interface."""

    embedding_model = "mock-lexical"

    def __init__(self, store):
        self.store = store

    def chat(self, messages, tools, max_tokens, trace, operation="chat"):
        self.store.record_usage(trace.trace_id, operation, "mock", 0, 0, 0.0)
        if operation == "compact":
            text = messages[-1]["content"]
            return {"role": "assistant", "content": "Локальное резюме: " + text[-600:]}
        last = messages[-1]
        if last["role"] == "tool":
            return {"role": "assistant", "content": last["content"]}
        command, _, rest = last["content"].strip().partition(" ")
        if command == ":tool":
            name, _, data = rest.partition(" ")
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": uuid4().hex, "type": "function",
                "function": {"name": name, "arguments": data or "{}"},
            }]}
        if command == ":history":
            previous = next((msg["content"] for msg in reversed(messages[:-1])
                             if msg["role"] == "assistant" and msg.get("content")), "")
            return {"role": "assistant", "content": previous or "История пока пуста."}
        if command == ":tools":
            return {"role": "assistant", "content": json.dumps(
                [tool["function"]["name"] for tool in tools], ensure_ascii=False)}
        return {"role": "assistant", "content": "Тестовый режим. Доступны :tools, :history и :tool ИМЯ {JSON}."}

    def embed(self, text, trace):
        import hashlib
        import re

        self.store.record_usage(trace.trace_id, "embedding", self.embedding_model, 0, 0, 0.0)
        vector = [0.0] * 64
        for word in re.findall(r"\w+", text.casefold()):
            vector[hashlib.sha256(word.encode()).digest()[0] % len(vector)] += 1
        return normalize(vector)
