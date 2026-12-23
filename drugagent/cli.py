"""Rich command-line interface sharing the exact same async AnalysisService as the Web UI."""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from typing import Any

from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table

from drugagent import __version__
from drugagent.config import Settings
from drugagent.container import AppContainer
from drugagent.schemas import AnalysisRequest, CandidateInput
from drugagent.storage.reports import STAGES


def _parse_candidates(
    candidate_names: Sequence[str] | None,
    smiles_specs: Sequence[str] | None,
    preset_id: str | None,
    container: AppContainer,
) -> list[CandidateInput] | None:
    parsed: list[CandidateInput] = []
    if preset_id:
        presets = {p["id"]: p for p in container.chemistry.list_presets()}
        chosen = presets.get(preset_id)
        if chosen is None:
            valid = ", ".join(presets)
            raise ValueError(f"未知预设 {preset_id}，可选：{valid}")
        for item in chosen["candidates"]:
            parsed.append(CandidateInput.model_validate(item))

    for raw in candidate_names or []:
        for name in raw.split(","):
            cleaned = name.strip()
            if cleaned:
                parsed.append(CandidateInput(name=cleaned))

    for spec in smiles_specs or []:
        if "=" in spec:
            name, smi = spec.split("=", 1)
            parsed.append(CandidateInput(name=name.strip(), smiles=smi.strip()))
        else:
            parsed.append(CandidateInput(name=f"mol_{len(parsed) + 1}", smiles=spec.strip()))

    return parsed or None


async def run_cli(
    argv: Sequence[str] | None = None,
    *,
    container: AppContainer | None = None,
    console: Console | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="drugagent",
        description=f"DrugAgent v{__version__} · 多智能体药物发现工作台",
    )
    parser.add_argument("topic", nargs="?", default="EGFR 抑制剂", help="研究主题")
    parser.add_argument(
        "--preset",
        choices=["egfr", "kinase_offline", "oral_reference"],
        help="使用内置候选分子预设集",
    )
    parser.add_argument(
        "--candidates",
        action="append",
        help="自定义候选分子名称（逗号分隔或重复传入，如 --candidates gefitinib,erlotinib）",
    )
    parser.add_argument(
        "--smiles",
        action="append",
        help="自定义 SMILES（格式 name=SMILES，可重复传入）",
    )
    parser.add_argument("--top-k", type=int, default=6, help="优化输出 Top K 类似物（默认 6）")
    parser.add_argument("--min-sim", type=float, default=0.4, help="最低 Tanimoto 相似度（默认 0.4）")
    parser.add_argument("--parent", dest="parent_name", help="指定优化母体分子名称")
    parser.add_argument("--history", action="store_true", help="列出历史运行记录并退出")
    args = parser.parse_args(argv)

    out = console or Console()
    owns_container = container is None
    app_container = container or AppContainer.build(Settings.from_env())

    try:
        if args.history:
            runs = app_container.history.list_runs(limit=20)
            if not runs:
                out.print("暂无历史分析记录。")
                return 0
            table = Table(title="DrugAgent 历史运行记录")
            table.add_column("Run ID", style="dim")
            table.add_column("主题", style="bold")
            table.add_column("候选数", justify="right")
            table.add_column("母体")
            table.add_column("耗时", justify="right")
            table.add_column("报告文件")
            for item in runs:
                table.add_row(
                    item.run_id[:8],
                    item.topic,
                    str(item.candidate_count),
                    item.parent_name or "—",
                    f"{item.elapsed:.1f}s" if item.elapsed is not None else "—",
                    item.report_path or "—",
                )
            out.print(table)
            return 0

        try:
            candidates = _parse_candidates(args.candidates, args.smiles, args.preset, app_container)
            request = AnalysisRequest(
                topic=args.topic,
                candidates=candidates,
                top_k=args.top_k,
                min_sim=args.min_sim,
                parent_name=args.parent_name,
            )
        except Exception as exc:
            out.print(str(exc), style="red", markup=False)
            return 1

        titles = dict(STAGES)
        out.print(f"DrugAgent v{__version__} · 多智能体药物发现工作台", style="bold cyan")
        out.print(request.topic, markup=False)

        async for event in app_container.service.stream_events(request):
            etype = event["type"]
            if etype == "progress":
                out.rule(titles.get(event["stage"], event["stage"]))
            elif etype == "tool_call":
                out.print(f"  · 调用工具 {event['tool']}", style="dim", markup=False)
            elif etype == "stage":
                parts: list[str] = []
                for warning in event.get("warnings") or []:
                    parts.append(f"> {warning}")
                if event["stage"] == "molecules" and event.get("table_md"):
                    parts.append(event["table_md"])
                if event.get("text"):
                    parts.append(event["text"])
                if event["stage"] != "molecules" and event.get("table_md"):
                    parts.append(event["table_md"])
                if event.get("refs"):
                    parts.append(event["refs"])
                out.print(Markdown("\n\n".join(parts)))
            elif etype == "done":
                report_full = app_container.reports.directory / event["report_path"]
                out.print(f"报告已保存：{report_full}", markup=False)
                out.print(f"运行编号：{event['run_id'][:8]} · 用时 {event['elapsed']}s")
                return 0
            elif etype == "error":
                out.print(event["message"], style="red", markup=False)
                return 1
        return 1
    finally:
        if owns_container:
            await app_container.aclose()


def main(
    argv: Sequence[str] | None = None,
    *,
    container: AppContainer | None = None,
    console: Console | None = None,
) -> int:
    return asyncio.run(run_cli(argv, container=container, console=console))


if __name__ == "__main__":
    raise SystemExit(main())
