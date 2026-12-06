import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo


def load_env(path):
    if not path.is_file():
        return
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not key or not key.replace("_", "").isalnum():
            raise ValueError(f"{path.name}, строка {number}: ожидается KEY=value")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Settings:
    workspace: Path
    database: Path
    timezone: ZoneInfo
    port: int
    gateway_url: str
    gateway_key: str
    model: str
    embedding_model: str
    context_window: int
    response_tokens: int
    max_steps: int
    telegram_token: str
    telegram_chat: str
    docker_image: str
    powershell_image: str
    mcp_config: Path | None
    otlp_url: str

    @classmethod
    def load(cls, args):
        load_env(Path(".env"))
        config = os.environ.get
        settings = cls(
            workspace=Path(args.workspace or config("STUDY_WORKSPACE", "examples/workspace")).resolve(),
            database=Path(args.database or config("STUDY_DATABASE", ".assistant/study.sqlite3")).resolve(),
            timezone=ZoneInfo(config("STUDY_TIMEZONE", "Europe/Moscow")),
            port=args.port or int(config("STUDY_PORT", "8765")),
            gateway_url=config("STUDY_GATEWAY_URL", "http://127.0.0.1:4000/v1").rstrip("/"),
            gateway_key=config("STUDY_GATEWAY_KEY", ""),
            model=config("STUDY_MODEL", "study-chat"),
            embedding_model=config("STUDY_EMBEDDING_MODEL", ""),
            context_window=int(config("STUDY_CONTEXT_WINDOW", "16000")),
            response_tokens=int(config("STUDY_RESPONSE_TOKENS", "1000")),
            max_steps=int(config("STUDY_MAX_STEPS", "10")),
            telegram_token=config("STUDY_TELEGRAM_TOKEN", ""),
            telegram_chat=config("STUDY_TELEGRAM_CHAT_ID", ""),
            docker_image=config("STUDY_DOCKER_IMAGE", ""),
            powershell_image=config("STUDY_POWERSHELL_IMAGE", ""),
            mcp_config=Path(config("STUDY_MCP_CONFIG")).resolve() if config("STUDY_MCP_CONFIG") else None,
            otlp_url=config("STUDY_OTLP_TRACES_URL", ""),
        )
        if settings.database.is_relative_to(settings.workspace):
            raise ValueError("База должна находиться вне учебной папки")
        if settings.telegram_chat and not settings.telegram_chat.isdecimal():
            raise ValueError("STUDY_TELEGRAM_CHAT_ID должен быть ID личного чата")
        if not 1024 <= settings.context_window or not 1 <= settings.response_tokens < settings.context_window:
            raise ValueError("Некорректный бюджет контекста")
        if not 1 <= settings.max_steps <= 32 or not 1 <= settings.port <= 65535:
            raise ValueError("Проверьте порт и STUDY_MAX_STEPS (1–32)")
        return settings
