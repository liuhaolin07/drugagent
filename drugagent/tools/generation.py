"""Deterministic RDKit rule-based analog enumeration and multi-metric optimization."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from rdkit import Chem
from rdkit.Chem import AllChem, DataStructs

from drugagent.tools.chemistry import compute_mol_props

try:
    from rdkit.Chem import rdFingerprintGenerator

    _MORGAN_GEN = rdFingerprintGenerator.GetMorganGenerator(radius=2, fpSize=2048)
except Exception:  # pragma: no cover - older RDKit fallback
    _MORGAN_GEN = None

# 15 validated medicinal chemistry single-step transformations (SMARTS)
TRANSFORMS: list[tuple[str, str]] = [
    ("芳环-H → F", "[cH:1]>>[c:1]F"),
    ("芳环-H → Cl", "[cH:1]>>[c:1]Cl"),
    ("芳环-H → CH3", "[cH:1]>>[c:1]C"),
    ("芳环-H → CF3", "[cH:1]>>[c:1]C(F)(F)F"),
    ("芳环-H → OCH3", "[cH:1]>>[c:1]OC"),
    ("芳环-H → OH", "[cH:1]>>[c:1]O"),
    ("芳环-H → CN", "[cH:1]>>[c:1]C#N"),
    ("芳环-H → NH2", "[cH:1]>>[c:1]N"),
    ("甲氧基 → 三氟甲氧基", "[CH3:1]>>[C:1](F)(F)F"),
    ("甲氧基 → 乙氧基", "[CH3:1]>>[CH2:1]C"),
    ("甲氧基 → 羟基（脱甲基）", "[c:1][O][CH3]>>[c:1][O]"),
    ("芳环-F → Cl", "[c:1][F]>>[c:1]Cl"),
    ("芳环-Cl → F", "[c:1][Cl]>>[c:1]F"),
    ("去氯（Cl → H）", "[c:1][Cl]>>[c:1]"),
    ("去氟（F → H）", "[c:1][F]>>[c:1]"),
]

MAX_ANALOGS = 200
MIN_SIM = 0.4
TOP_K = 6


def _morgan_fp(mol: Chem.Mol):
    if _MORGAN_GEN is not None:
        return _MORGAN_GEN.GetFingerprint(mol)
    return AllChem.GetMorganFingerprintAsBitVect(mol, 2, nBits=2048)


def pick_parent(
    rows: Sequence[dict[str, Any]] | None,
    preferred_name: str | None = None,
) -> dict[str, Any] | None:
    """Deterministically choose an optimization parent molecule."""
    valid = [
        row
        for row in (rows or [])
        if isinstance(row, dict) and not row.get("error") and row.get("smiles")
    ]
    if not valid:
        return None
    if preferred_name:
        target = preferred_name.strip().lower()
        for row in valid:
            if str(row.get("name", "")).strip().lower() == target:
                return row
    lipinski_pool = [row for row in valid if row.get("lipinski_pass")] or valid
    return max(lipinski_pool, key=lambda row: row.get("QED") or 0.0)


def generate_analogs(parent_smiles: str, max_analogs: int = MAX_ANALOGS) -> list[dict[str, str]]:
    """Enumerate unique sanitized single-step analogs excluding the parent structure."""
    mol = Chem.MolFromSmiles(parent_smiles)
    if mol is None:
        return []
    seen = {Chem.MolToSmiles(mol)}
    generated: list[dict[str, str]] = []
    for title, smarts in TRANSFORMS:
        try:
            rxn = AllChem.ReactionFromSmarts(smarts)
        except Exception:
            continue
        for product_tuple in rxn.RunReactants((mol,)):
            product = product_tuple[0]
            try:
                Chem.SanitizeMol(product)
                smiles = Chem.MolToSmiles(product)
            except Exception:
                continue
            if smiles in seen:
                continue
            seen.add(smiles)
            generated.append({"transform": title, "smiles": smiles})
            if len(generated) >= max_analogs:
                return generated
    return generated


def optimize_analogs(
    parent_name: str,
    parent_smiles: str,
    *,
    top_k: int = TOP_K,
    min_sim: float = MIN_SIM,
    max_analogs: int = MAX_ANALOGS,
) -> dict[str, Any]:
    """Run deterministic generation -> Lipinski & similarity filter -> QED ranking."""
    parent_mol = Chem.MolFromSmiles(parent_smiles)
    parent_props = compute_mol_props(parent_smiles)
    if parent_mol is None or parent_props is None:
        return {"ok": False, "error": "母体 SMILES 解析失败"}

    parent_fp = _morgan_fp(parent_mol)
    rows: list[dict[str, Any]] = []
    for analog in generate_analogs(parent_smiles, max_analogs=max_analogs):
        mol = Chem.MolFromSmiles(analog["smiles"])
        props = compute_mol_props(analog["smiles"])
        if mol is None or props is None:
            continue
        similarity = round(float(DataStructs.TanimotoSimilarity(parent_fp, _morgan_fp(mol))), 2)
        rows.append({**analog, **props, "similarity": similarity})

    filtered = [row for row in rows if row["lipinski_pass"] and row["similarity"] >= min_sim]
    for row in filtered:
        row["dqed"] = round(row["QED"] - parent_props["QED"], 3)
        row["dlogP"] = round(row["logP"] - parent_props["logP"], 2)
    filtered.sort(key=lambda row: (-row["QED"], -row["similarity"]))

    top = filtered[:top_k]
    for idx, row in enumerate(top, 1):
        row["id"] = f"A{idx}"

    improved = [row for row in filtered if row["QED"] > parent_props["QED"]]
    stats = {
        "transforms": len(TRANSFORMS),
        "generated": len(rows),
        "filtered": len(filtered),
        "improved": len(improved),
        "best_dqed": max((row["dqed"] for row in improved), default=0.0),
        "min_sim": min_sim,
        "top_k": top_k,
    }
    analogs = [
        {
            "id": row["id"],
            "name": row["id"],
            "label": row["transform"],
            "transform": row["transform"],
            "smiles": row["smiles"],
            "MW": row["MW"],
            "logP": row["logP"],
            "TPSA": row["TPSA"],
            "HBD": row["HBD"],
            "HBA": row["HBA"],
            "rotatable_bonds": row["rotatable_bonds"],
            "QED": row["QED"],
            "qed": row["QED"],
            "dqed": row["dqed"],
            "dlogP": row["dlogP"],
            "sim": row["similarity"],
            "similarity": row["similarity"],
            "lipinski_pass": row["lipinski_pass"],
            "veber_pass": row["veber_pass"],
        }
        for row in top
    ]
    return {
        "ok": True,
        "name": parent_name,
        "parent": {
            "name": parent_name,
            "smiles": Chem.MolToSmiles(parent_mol),
            "props": parent_props,
        },
        "stats": stats,
        "top": top,
        "analogs": analogs,
    }


def render_optimization_table(result: dict[str, Any]) -> str:
    """Deterministically render the analog optimization Markdown table."""
    if not result.get("ok"):
        return f"（本次未完成生成与优化：{result.get('error', '未知错误')}）"

    parent_props = result["parent"]["props"]
    stats = result["stats"]
    min_sim = stats.get("min_sim", MIN_SIM)
    lines = [
        f"母体：**{result['name']}**（QED {parent_props['QED']} · logP {parent_props['logP']} · MW {parent_props['MW']}）",
        "",
        f"本次按 {stats['transforms']} 种规则式修饰枚举，生成 **{stats['generated']}** 个类似物；"
        f"**{stats['filtered']}** 个通过初筛（Lipinski 合规且与母体相似度 ≥ {min_sim}）。"
        f"按类药性评分（QED）排序前 {len(result['top'])}：",
        "",
    ]
    headers = ["#", "结构修饰", "相似度", "MW", "logP（Δ）", "QED（Δ）", "初筛"]
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("|" + "---|" * len(headers))
    if result["top"]:
        for row in result["top"]:
            lines.append(
                f"| {row['id']} | {row['transform']} | {row['similarity']:.2f} | {row['MW']} | "
                f"{row['logP']}（{row['dlogP']:+.2f}） | {row['QED']}（{row['dqed']:+.3f}） | 通过 |"
            )
    else:
        lines.append("| — | （未筛出可用类似物） | — | — | — | — | — |")

    lines.append("")
    if stats["improved"]:
        lines.append(
            f"其中 **{stats['improved']}** 个类似物的 QED 优于母体（最高 ΔQED {stats['best_dqed']:+.3f}）。"
        )
    else:
        lines.append("其中暂无 QED 优于母体的类似物（母体可能已接近局部最优）。")

    lines.append("")
    lines.append("**结构明细（SMILES）**")
    for row in result["top"]:
        lines.append(f"- {row['id']}（{row['transform']}）：`{row['smiles']}`")
    lines.append("")
    lines.append(
        "> 说明：以上类似物由 RDKit 规则式变换自动生成（非生成式模型产物），"
        "性质为 RDKit 计算值，未经实验 / 对接验证，仅供下一步评估参考。"
    )
    return "\n".join(lines)


def analyze_generation(
    parent_name: str,
    parent_smiles: str,
    *,
    top_k: int = TOP_K,
    min_sim: float = MIN_SIM,
    max_analogs: int = MAX_ANALOGS,
) -> dict[str, Any]:
    """One-step deterministic generation, filtering, ranking, and Markdown rendering."""
    result = optimize_analogs(
        parent_name,
        parent_smiles,
        top_k=top_k,
        min_sim=min_sim,
        max_analogs=max_analogs,
    )
    result["table_md"] = render_optimization_table(result)
    return result
