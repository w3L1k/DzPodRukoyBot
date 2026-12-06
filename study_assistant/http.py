import json
import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class ServiceError(Exception):
    def __init__(self, service, status=None, retry_after=0):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"{service}: HTTP {status}" if status else f"{service}: связь недоступна")


def retry_after_seconds(headers):
    value = headers.get("Retry-After", "").strip() if headers else ""
    try:
        if value.isascii() and value.isdecimal():
            return int(value)
        if value:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0, math.ceil(retry_at.timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return 0


def request_json(url, *, service, body=None, headers=None, timeout=20):
    headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=data, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = response.read(2_000_001)
            if len(payload) > 2_000_000:
                raise ValueError(f"{service}: слишком большой ответ")
            return json.loads(payload) if payload else {}, response.headers
    except HTTPError as exc:
        with exc:
            retry_after = retry_after_seconds(exc.headers)
            try:
                error = json.loads(exc.read(4096))
                retry_after = max(retry_after, int(error.get("parameters", {}).get("retry_after", 0)))
            except (ValueError, AttributeError, OSError, TypeError):
                pass
        raise ServiceError(service, exc.code, retry_after) from None
    except (URLError, TimeoutError, OSError):
        raise ServiceError(service) from None
