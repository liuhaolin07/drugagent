"""Atomic Markdown report storage for the isolated pilot.

Reconstructed from the documented ReportStore interface and existing tests.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4


STAGES = (
    ("literature", "文献检索"),
    ("molecules", "分子分析"),
    ("optimization", "分子优化"),
    ("report", "综合评审"),
)
_NAME = re.compile(r"report_[A-Za-z0-9_-]+\.md\Z")


def _markdown_value(value):
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, indent=2)


class ReportStore:
    def __init__(self, directory: Path):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)

    def resolve(self, name: str) -> Path:
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise FileNotFoundError(name)
        file = self.directory / name
        if file.is_symlink() or not file.is_file() or file.resolve().parent != self.directory:
            raise FileNotFoundError(name)
        return file

    def save(self, topic: str, stages: dict) -> str:
        now = datetime.now(timezone.utc)
        title = " ".join(str(topic).splitlines()).strip() or "研究报告"
        name = f"report_{now.strftime('%Y%m%dT%H%M%S')}_{uuid4().hex}.md"
        destination = self.directory / name
        lines = [f"# {title}", "", f"生成时间：{now.isoformat()}", "",
                 "仅供学习与科研探索；计算结果未经实验验证，不构成医疗建议。", ""]
        for key, label in STAGES:
            stage = stages.get(key)
            if not isinstance(stage, dict):
                continue
            lines.extend([f"## {label}", ""])
            for field in ("text", "table_md", "refs", "warnings"):
                if stage.get(field):
                    lines.extend([_markdown_value(stage[field]), ""])
        temp = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory,
                prefix=".report_", suffix=".tmp", delete=False,
            ) as handle:
                temp = Path(handle.name)
                handle.write("\n".join(lines) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, destination)
        finally:
            if temp is not None and temp.exists():
                temp.unlink()
        return name

    def list(self) -> list[dict]:
        items = []
        for candidate in self.directory.glob("report_*.md"):
            try:
                file = self.resolve(candidate.name)
                stat = file.stat()
                with file.open(encoding="utf-8") as handle:
                    title = handle.readline().lstrip("# ").strip() or file.stem
                items.append({
                    "name": file.name, "title": title,
                    "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                    "size": stat.st_size,
                })
            except (FileNotFoundError, OSError, UnicodeError):
                continue
        return sorted(items, key=lambda item: (item["created_at"], item["name"]), reverse=True)
