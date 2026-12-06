import json
import logging
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from .http import ServiceError, request_json


logger = logging.getLogger("study_assistant")


def log(event, **details):
    logger.info(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "event": event, **details},
                           ensure_ascii=False))


class Trace:
    def __init__(self, trace_id, endpoint):
        self.trace_id = trace_id
        self.endpoint = endpoint
        self.root_id = secrets.token_hex(8)
        self.spans = []

    @contextmanager
    def span(self, name, *, root=False):
        span_id = self.root_id if root else secrets.token_hex(8)
        started = time.time_ns()
        status = 1
        try:
            yield f"00-{self.trace_id}-{span_id}-01"
        except Exception:
            status = 2
            raise
        finally:
            ended = time.time_ns()
            span = {
                "traceId": self.trace_id, "spanId": span_id, "name": name, "kind": 1,
                "startTimeUnixNano": str(started), "endTimeUnixNano": str(ended),
                "status": {"code": status},
            }
            if not root:
                span["parentSpanId"] = self.root_id
            self.spans.append(span)
            log("span", trace_id=self.trace_id, span=name,
                duration_ms=round((ended - started) / 1e6, 2), ok=status == 1)

    def export(self):
        if not self.endpoint:
            return
        body = {"resourceSpans": [{
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "study-assistant"}}]},
            "scopeSpans": [{"scope": {"name": "study-assistant"}, "spans": self.spans}],
        }]}
        try:
            request_json(self.endpoint, body=body, service="OTLP", timeout=3)
        except (ValueError, ServiceError) as exc:
            log("trace_export_failed", trace_id=self.trace_id, error=type(exc).__name__)
