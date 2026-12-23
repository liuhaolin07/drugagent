"""Async PubChem resolution, deterministic RDKit descriptor calculation, and candidate presets."""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
import csv
import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from rdkit import Chem
from rdkit.Chem import Crippen, Descriptors, QED, rdMolDescriptors

from drugagent.schemas import CandidateInput
from drugagent.tools.cache import load_json, save_json

logger = logging.getLogger(__name__)

# Built-in curated presets so researchers can explore beyond the EGFR demo immediately.
CANDIDATE_PRESETS: dict[str, dict[str, Any]] = {
    "egfr": {
        "id": "egfr",
        "label": "EGFR 抑制剂（默认演示集）",
        "scope": "内置 EGFR-TKI 一至三代代表药物",
        "topic": "EGFR 抑制剂",
        "use_csv": True,
    },
    "kinase_offline": {
        "id": "kinase_offline",
        "label": "多靶点激酶抑制剂（含 SMILES）",
        "scope": "内置 SMILES，无需访问 PubChem 即可直接计算",
        "topic": "酪氨酸激酶抑制剂成药性对比",
        "candidates": [
            {
                "name": "gefitinib",
                "class": "EGFR-TKI 一代",
                "smiles": "COc1cc2ncnc(Nc3ccc(F)c(Cl)c3)c2cc1OCCCN1CCOCC1",
                "note": "一代可逆 EGFR 抑制剂",
            },
            {
                "name": "erlotinib",
                "class": "EGFR-TKI 一代",
                "smiles": "COCCOc1cc2ncnc(Nc3cccc(C#C)c3)c2cc1OCCOC",
                "note": "一代可逆 EGFR 抑制剂",
            },
            {
                "name": "osimertinib",
                "class": "EGFR-TKI 三代",
                "smiles": "COc1cc(N(C)CCN(C)C)c(NC(=O)C=C)cc1Nc1nccc(-c2cn(C)c3ccccc23)n1",
                "note": "三代不可逆抑制剂，覆盖 T790M",
            },
            {
                "name": "imatinib",
                "class": "BCR-ABL / KIT",
                "smiles": "Cc1ccc(NC(=O)c2ccc(CN3CCN(C)CC3)cc2)cc1Nc1nccc(-c2cccnc2)n1",
                "note": "经典靶向激酶抑制剂对照",
            },
            {
                "name": "ibrutinib",
                "class": "BTK 共价抑制剂",
                "smiles": "C=CC(=O)N1CCC[C@@H](n2nc(-c3ccc(Oc4ccccc4)cc3)c3c(N)ncnc32)C1",
                "note": "共价 BTK 抑制剂对照",
            },
        ],
    },
    "oral_reference": {
        "id": "oral_reference",
        "label": "经典口服小分子对照（含 SMILES）",
        "scope": "口服类药性基准对照集，适合快速验证规则优化流程",
        "topic": "口服小分子类药性与结构优化",
        "candidates": [
            {
                "name": "ibuprofen",
                "class": "NSAID",
                "smiles": "CC(C)Cc1ccc(C(C)C(=O)O)cc1",
                "note": "高口服生物利用度参考分子",
            },
            {
                "name": "celecoxib",
                "class": "COX-2 抑制剂",
                "smiles": "Cc1ccc(-c2cc(C(F)(F)F)nn2-c2ccc(S(N)(=O)=O)cc2)cc1",
                "note": "含磺酰胺与三氟甲基基团",
            },
            {
                "name": "sunitinib",
                "class": "多靶点 RTK",
                "smiles": "CCN(CC)CCNC(=O)c1c(C)[nH]c(/C=C2\\C(=O)Nc3ccc(F)cc32)c1C",
                "note": "多靶点抗血管生成激酶抑制剂",
            },
            {
                "name": "sorafenib",
                "class": "RAF / VEGFR",
                "smiles": "CNC(=O)c1cc(Oc2ccc(NC(=O)Nc3ccc(Cl)c(C(F)(F)F)c3)cc2)ccn1",
                "note": "二芳基脲类激酶抑制剂",
            },
        ],
    },
}


def lipinski_violations(props: dict[str, Any]) -> int:
    """Count Lipinski Rule of Five violations across the 4 standard criteria."""
    violations = 0
    if props["MW"] > 500:
        violations += 1
    if props["logP"] > 5:
        violations += 1
    if props["HBD"] > 5:
        violations += 1
    if props["HBA"] > 10:
        violations += 1
    return violations


def lipinski_pass(props: dict[str, Any]) -> bool:
    """Strict 4-criterion Lipinski check (zero violations)."""
    return lipinski_violations(props) == 0


def veber_pass(props: dict[str, Any]) -> bool:
    """Veber oral bioavailability criteria: Rotatable Bonds <= 10 and TPSA <= 140."""
    return props["rotatable_bonds"] <= 10 and props["TPSA"] <= 140


def compute_mol_props(smiles: str) -> dict[str, Any] | None:
    """Compute deterministic physicochemical & drug-likeness descriptors via RDKit."""
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    canonical = Chem.MolToSmiles(mol)
    props: dict[str, Any] = {
        "smiles": canonical,
        "MW": round(float(Descriptors.MolWt(mol)), 2),
        "logP": round(float(Crippen.MolLogP(mol)), 2),
        "TPSA": round(float(rdMolDescriptors.CalcTPSA(mol)), 2),
        "HBD": int(rdMolDescriptors.CalcNumHBD(mol)),
        "HBA": int(rdMolDescriptors.CalcNumHBA(mol)),
        "rotatable_bonds": int(rdMolDescriptors.CalcNumRotatableBonds(mol)),
        "QED": round(float(QED.qed(mol)), 3),
    }
    props["lipinski_violations"] = lipinski_violations(props)
    props["lipinski_pass"] = props["lipinski_violations"] == 0
    props["veber_pass"] = veber_pass(props)
    return props


def load_candidates_csv(csv_path: Path) -> list[dict[str, Any]]:
    """Load the built-in EGFR candidate CSV table."""
    rows: list[dict[str, Any]] = []
    with open(csv_path, encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            rows.append(dict(row))
    return rows


def render_molecule_table(rows: Sequence[dict[str, Any]]) -> str:
    """Deterministically render candidate properties as Markdown (never rewritten by LLM)."""
    if not rows:
        return "（暂无分子数据）"
    headers = ["分子", "MW", "logP", "TPSA", "HBD", "HBA", "QED", "Lipinski", "Veber"]
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    for row in rows:
        if row.get("error"):
            lines.append(f"| {row.get('name', '?')} | — | — | — | — | — | — | 数据获取失败 | — |")
            continue
        lip = "通过" if row.get("lipinski_pass") else f"未通过({row.get('lipinski_violations', 1)}项)"
        veb = "通过" if row.get("veber_pass", True) else "未通过"
        lines.append(
            f"| {row['name']} | {row['MW']} | {row['logP']} | {row['TPSA']} | "
            f"{row['HBD']} | {row['HBA']} | {row['QED']} | {lip} | {veb} |"
        )
    return "\n".join(lines)


class ChemistryToolkit:
    """Async PubChem lookup with bounded concurrency + atomic disk cache + RDKit computation."""

    def __init__(
        self,
        *,
        candidates_csv: Path,
        smiles_cache_path: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
        concurrency: int = 4,
        timeout: float = 25.0,
    ):
        self.candidates_csv = candidates_csv
        self.smiles_cache_path = smiles_cache_path
        self._external_http = http_client is not None
        self._http = http_client
        self._semaphore = asyncio.Semaphore(max(1, concurrency))
        self._timeout = timeout
        self._cache_lock = asyncio.Lock()
        raw_cache = load_json(smiles_cache_path, {}) if smiles_cache_path else {}
        self._smiles_cache: dict[str, str] = raw_cache if isinstance(raw_cache, dict) else {}

    def load_default_candidates(self) -> list[dict[str, Any]]:
        return load_candidates_csv(self.candidates_csv)

    def list_presets(self) -> list[dict[str, Any]]:
        presets: list[dict[str, Any]] = []
        for preset in CANDIDATE_PRESETS.values():
            if preset.get("use_csv"):
                items = self.load_default_candidates()
            else:
                items = list(preset.get("candidates", []))
            presets.append(
                {
                    "id": preset["id"],
                    "label": preset["label"],
                    "scope": preset["scope"],
                    "topic": preset["topic"],
                    "candidates": items,
                }
            )
        return presets

    async def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self._timeout, follow_redirects=True)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._external_http:
            await self._http.aclose()
            self._http = None

    async def fetch_smiles_from_pubchem(self, name: str) -> str:
        """Fetch canonical SMILES from PubChem asynchronously with cache and concurrency cap."""
        key = name.strip().lower()
        if not key:
            raise ValueError("分子名称不能为空")
        cached = self._smiles_cache.get(key)
        if cached:
            return cached

        url = (
            "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/"
            f"{quote(name.strip())}/property/CanonicalSMILES/JSON"
        )
        client = await self._get_http()
        async with self._semaphore:
            response = await client.get(url, timeout=self._timeout)
            response.raise_for_status()
            payload = response.json()

        props = payload["PropertyTable"]["Properties"][0]
        smiles = None
        for field_name, field_value in props.items():
            if field_name.upper().endswith("SMILES") and field_value:
                smiles = str(field_value)
                break
        if not smiles:
            raise ValueError(f"PubChem 未返回 SMILES 字段: {list(props)}")

        async with self._cache_lock:
            self._smiles_cache[key] = smiles
            if self.smiles_cache_path is not None:
                try:
                    await asyncio.to_thread(save_json, self.smiles_cache_path, dict(self._smiles_cache))
                except Exception:
                    logger.debug("Unable to persist smiles cache", exc_info=True)
        return smiles

    async def analyze_single(self, candidate: CandidateInput | dict[str, Any]) -> dict[str, Any]:
        """Resolve SMILES (inline or via PubChem) and compute RDKit properties."""
        if isinstance(candidate, CandidateInput):
            name = candidate.name
            provided_smiles = candidate.smiles
            drug_class = candidate.drug_class
            note = candidate.note
        else:
            name = str(candidate.get("name", "")).strip()
            provided_smiles = (candidate.get("smiles") or "").strip() or None
            drug_class = str(candidate.get("class") or candidate.get("drug_class") or "").strip()
            note = str(candidate.get("note") or "").strip()

        source = "input" if provided_smiles else "pubchem"
        try:
            smiles = provided_smiles or await self.fetch_smiles_from_pubchem(name)
            props = await asyncio.to_thread(compute_mol_props, smiles)
            if props is None:
                return {"name": name, "error": "SMILES 解析失败"}
            props["name"] = name
            props["source"] = source
            if drug_class:
                props["class"] = drug_class
            if note:
                props["note"] = note
            return props
        except Exception as exc:
            return {"name": name, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}

    async def analyze_candidates(
        self, candidates: Sequence[CandidateInput | dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Analyze all candidates concurrently while preserving original order."""
        tasks = [self.analyze_single(item) for item in candidates]
        return list(await asyncio.gather(*tasks))
