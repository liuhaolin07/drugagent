"""Portable environment diagnostics. Remote checks are opt-in: `python check_env.py --online`."""
from __future__ import annotations

import argparse
import asyncio
import sys

from drugagent import __version__
from drugagent.config import Settings
from drugagent.container import AppContainer
from drugagent.errors import MissingProviderError
from drugagent.tools.chemistry import compute_mol_props


async def _run_checks(online: bool) -> int:
    import openai
    import rdkit

    settings = Settings.from_env()
    container = AppContainer.build(settings)
    try:
        print(
            f"DrugAgent v{__version__} / Python {sys.version.split()[0]} / "
            f"OpenAI {openai.__version__} / RDKit {rdkit.__version__}"
        )
        for provider in container.llm.provider_status():
            state = "已配置" if provider["configured"] else "未配置"
            print(f"  provider {provider['name']}: {state} / {provider['model']}")

        ethanol = compute_mol_props("CCO")
        assert ethanol and abs(ethanol["MW"] - 46.07) < 0.01
        print("PASS RDKit 分子性质计算")

        search = await container.knowledge.search_local("EGFR", top=2, use_embeddings=False)
        assert search["results"], "本地知识库无可检索内容"
        print(f"PASS 本地 BM25 检索（命中 {len(search['results'])} 条）")
        print(f"网页监听：{settings.host}:{settings.port}")

        if not online:
            print("在线模型与数据源未检查；使用 --online 显式验证。")
            return 0

        if not container.llm.available():
            raise MissingProviderError()

        smi = await container.chemistry.fetch_smiles_from_pubchem("gefitinib")
        assert compute_mol_props(smi)
        print("PASS PubChem + RDKit")

        pubmed = await container.knowledge.search_pubmed("EGFR inhibitors", retmax=1)
        assert pubmed["results"]
        print("PASS PubMed")

        reply = await container.llm.chat([{"role": "user", "content": "请回复：连接正常"}])
        assert reply
        print("PASS 模型响应")
        return 0
    except Exception as error:
        print(f"环境检查失败：{type(error).__name__}；请检查凭证、网络和服务日志。")
        return 1
    finally:
        await container.aclose()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="DrugAgent 环境自检")
    parser.add_argument(
        "--online",
        action="store_true",
        help="额外验证模型、PubMed 和 PubChem（会调用模型 API）",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_run_checks(args.online))


if __name__ == "__main__":
    raise SystemExit(main())
