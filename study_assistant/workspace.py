import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path


BLOCKED = {".git", ".env", ".ssh", ".assistant", "node_modules", "__pycache__", "credentials.json"}
TEXT_LIMIT = 128 * 1024
SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def visible(name):
    name = name.lower()
    return (
        not name.startswith(".") and name not in BLOCKED
        and not name.endswith((".key", ".pem", ".p12", ".sqlite", ".sqlite3", ".db"))
    )


def text_file(path, limit=TEXT_LIMIT):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path.name}: ожидается обычный файл")
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name}: файл больше {limit // 1024} КБ")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path.name}: поддерживаются текстовые файлы UTF-8") from exc


class Workspace:
    def __init__(self, root):
        if not root.is_dir():
            raise ValueError(f"Учебная папка не существует: {root}")
        self.root = root

    def path(self, relative, allow_root=False):
        if "\\" in relative or "\x00" in relative:
            raise ValueError("Используйте пути внутри учебной папки с разделителем /")
        path = Path(relative)
        if path.anchor or any(not visible(part) for part in path.parts):
            raise ValueError("Путь должен быть внутри учебной папки")
        if not path.parts and not allow_root:
            raise ValueError("Укажите файл внутри учебной папки")
        target = self.root
        for part in path.parts:
            target = target / part
            if target.is_symlink():
                raise ValueError("Символьные ссылки недоступны")
        return target

    def label(self, path):
        return path.relative_to(self.root).as_posix()

    def tree(self, path=".", depth=2):
        root = self.path(path, allow_root=True)
        if not root.is_dir():
            raise ValueError("Каталог не найден")
        entries = []

        def visit(directory, remaining):
            for target in sorted(directory.iterdir(), key=lambda p: p.name.casefold()):
                if len(entries) >= 100:
                    return
                if target.is_symlink() or not visible(target.name):
                    continue
                if target.is_dir():
                    entries.append(self.label(target) + "/")
                    if remaining > 1:
                        visit(target, remaining - 1)
                elif target.is_file():
                    entries.append(self.label(target))

        visit(root, min(5, max(depth, 1)))
        return {"entries": entries, "limit_reached": len(entries) == 100}

    def instructions(self, directory):
        folders = list(directory.relative_to(self.root).parts)
        folders = [self.root.joinpath(*folders[:i]) for i in range(len(folders) + 1)]
        return [
            {"path": self.label(item), "instructions": text_file(item, 16384)}
            for folder in folders
            if (item := folder / "AGENTS.md").is_file() and not item.is_symlink()
        ]

    def read(self, path, start=1, lines=120):
        target = self.path(path)
        content = text_file(target).splitlines(keepends=True)
        start = max(start, 1)
        end = start - 1 + min(max(lines, 1), 200)
        excerpt = "".join(content[start - 1:end])
        return {
            "path": self.label(target),
            "start": start,
            "content": excerpt[:10000],
            "has_more": end < len(content) or len(excerpt) > 10000,
            "agents": self.instructions(target.parent),
        }

    def replace(self, path, old, new):
        target = self.path(path)
        if target.name in ("AGENTS.md", "SKILL.md"):
            raise ValueError("Инструкции агента редактируются владельцем вручную")
        original = text_file(target)
        if not old or original.count(old) != 1:
            raise ValueError("Исходный фрагмент должен встречаться в файле ровно один раз")
        updated = original.replace(old, new, 1)
        if len(updated.encode("utf-8")) > TEXT_LIMIT:
            raise ValueError("После правки файл слишком большой")
        mode = stat.S_IMODE(target.stat().st_mode)
        name = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as file:
                name = file.name
                file.write(updated.encode("utf-8"))
            os.chmod(name, mode & 0o777)
            if text_file(target) != original:
                raise ValueError("Файл изменился с момента чтения. Прочитайте его ещё раз.")
            os.replace(name, target)
        finally:
            if name is not None:
                Path(name).unlink(missing_ok=True)
        return {"path": self.label(target), "updated": True}

    def snapshot(self, destination):
        count = size = 0
        for directory, children, files in os.walk(self.root):
            base = Path(directory)
            children[:] = [name for name in children if visible(name) and not (base / name).is_symlink()]
            for name in files:
                source = base / name
                if not visible(name) or source.is_symlink() or not source.is_file():
                    continue
                count += 1
                size += source.stat().st_size
                if count > 300 or size > 16 * 1024 * 1024:
                    raise ValueError("Для команды нужен рабочий каталог до 300 файлов и 16 МБ")
                target = destination / source.relative_to(self.root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)


def simple_frontmatter(source):
    stripped = source.strip()
    if stripped.startswith("{"):
        return json.loads(stripped)
    data = {}
    lines = source.splitlines()
    for i, line in enumerate(lines):
        match = re.match(r"^(name|description):\s*(.*?)\s*$", line)
        if not match:
            continue
        key, value = match.groups()
        if value in ("|", ">", "|-", ">-"):
            continuation = []
            for part in lines[i + 1:]:
                if part.strip() and not part[:1].isspace():
                    break
                continuation.append(part.strip())
            value = ("\n" if value[0] == "|" else " ").join(continuation).strip()
        elif value[:1] == value[-1:] == '"' and len(value) >= 2:
            value = json.loads(value)
        elif value[:1] == value[-1:] == "'" and len(value) >= 2:
            value = value[1:-1].replace("''", "'")
        else:
            value = value.split(" #", 1)[0].strip()
        data[key] = value
    return data


class Skills:
    def __init__(self, root):
        self.items = {}
        for folder in (root / ".agents" / "skills", root / "skills"):
            if not folder.is_dir() or any(parent.is_symlink() for parent in (folder, folder.parent)):
                continue
            for skill in sorted(folder.iterdir()):
                candidate = skill / "SKILL.md"
                if skill.is_symlink() or not candidate.is_file() or candidate.is_symlink():
                    continue
                try:
                    metadata, _ = self.parse(candidate)
                    name, description = metadata.get("name"), metadata.get("description")
                    if (name == skill.name and len(name) <= 64 and SKILL_NAME.fullmatch(name)
                            and isinstance(description, str) and 0 < len(description) <= 1024):
                        self.items.setdefault(name, (candidate, description))
                except (ValueError, OSError):
                    continue

    @staticmethod
    def parse(path):
        sections = re.split(r"^---[ \t]*\r?$", text_file(path, 32768), maxsplit=2, flags=re.MULTILINE)
        if len(sections) != 3 or sections[0].strip():
            raise ValueError("SKILL.md должен начинаться с YAML frontmatter")
        try:
            import yaml
        except ModuleNotFoundError:
            metadata = simple_frontmatter(sections[1])
        else:
            try:
                metadata = yaml.safe_load(sections[1])
            except yaml.YAMLError as exc:
                raise ValueError("Некорректный YAML в SKILL.md") from exc
        if not isinstance(metadata, dict):
            raise ValueError("Некорректные метаданные SKILL.md")
        return metadata, sections[2].strip()

    def catalog(self):
        return [{"name": name, "description": item[1]} for name, item in self.items.items()]

    def load(self, name):
        if name not in self.items:
            raise ValueError("Навык с таким именем не найден")
        path, _ = self.items[name]
        if path.parent.is_symlink():
            raise ValueError("Символьные ссылки недоступны")
        return {"name": name, "instructions": self.parse(path)[1]}

    def resource(self, name, path):
        if name not in self.items:
            raise ValueError("Навык с таким именем не найден")
        root = self.items[name][0].parent
        if root.is_symlink():
            raise ValueError("Символьные ссылки недоступны")
        target = Workspace(root).path(path)
        return {"name": name, "path": path, "content": text_file(target, 16384)}


class DockerSandbox:
    def __init__(self, workspace, linux_image, powershell_image):
        self.workspace = workspace
        self.images = {"sh": linux_image, "pwsh": powershell_image}

    def run(self, command, shell="sh"):
        image = self.images.get(shell)
        if not image:
            raise ValueError("Для этой оболочки не задан локальный образ Docker")
        if not shutil.which("docker"):
            raise ValueError("Клиент Docker не найден")
        if len(command) > 4096:
            raise ValueError("Команда слишком длинная")
        name = "study-" + uuid.uuid4().hex[:12]
        with tempfile.TemporaryDirectory(prefix="study-sandbox-") as directory:
            self.workspace.snapshot(Path(directory))
            args = [
                "docker", "run", "--rm", "--pull=never", "--name", name,
                "--network=none", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--pids-limit=64", "--memory=384m",
                "--cpus=1", "--user=65534:65534", "--env=HOME=/tmp",
                "--tmpfs=/tmp:rw,noexec,nosuid,size=32m,mode=1777",
                "--mount", f"type=bind,source={directory},target=/workspace,readonly",
                "--workdir=/workspace", "--entrypoint", "/bin/sh" if shell == "sh" else "pwsh",
                image,
            ]
            args += ["-c", command] if shell == "sh" else [
                "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command,
            ]
            Path(directory).chmod(0o755)
            chunks = bytearray()

            def read_output(stream):
                while chunk := stream.read(4096):
                    if len(chunks) < 12001:
                        chunks.extend(chunk[:12001 - len(chunks)])

            options = {"start_new_session": True} if os.name == "posix" else {}
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **options) as process:
                reader = threading.Thread(target=read_output, args=(process.stdout,), daemon=True)
                reader.start()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired as exc:
                    try:
                        if os.name == "posix":
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                    except ProcessLookupError:
                        pass
                    process.wait()
                    try:
                        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    raise ValueError("Команда превысила лимит 20 секунд") from exc
                finally:
                    reader.join(timeout=2)
                return {
                    "exit_code": process.returncode,
                    "output": chunks[:12000].decode("utf-8", errors="replace"),
                    "truncated": len(chunks) > 12000,
                }
