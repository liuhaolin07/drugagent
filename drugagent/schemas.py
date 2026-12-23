"""Typed Pydantic domain schemas shared across workflow, service, storage, and HTTP API."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


StageName = Literal["literature", "molecules", "optimization", "report"]


class CandidateInput(BaseModel):
    """Candidate molecule specified by PubChem name and/or explicit SMILES."""

    name: str = Field(min_length=1, max_length=120)
    smiles: str | None = Field(default=None, max_length=4000)
    drug_class: str = Field(default="", alias="class", max_length=120)
    note: str = Field(default="", max_length=500)

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("候选分子名称不能为空")
        return cleaned

    @field_validator("smiles")
    @classmethod
    def _clean_smiles(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def to_record(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name}
        if self.smiles:
            out["smiles"] = self.smiles
        if self.drug_class:
            out["class"] = self.drug_class
        if self.note:
            out["note"] = self.note
        return out


class AnalysisRequest(BaseModel):
    """Input payload for running a discovery analysis workflow."""

    topic: str = Field(default="EGFR 抑制剂", min_length=1, max_length=200)
    candidates: list[CandidateInput] | None = Field(default=None, max_length=20)
    top_k: int = Field(default=6, ge=1, le=20)
    min_sim: float = Field(default=0.4, ge=0.0, le=1.0)
    parent_name: str | None = Field(default=None, max_length=120)

    @field_validator("topic")
    @classmethod
    def _clean_topic(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("研究主题不能为空")
        return cleaned

    @field_validator("parent_name")
    @classmethod
    def _clean_parent(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class MoleculeInspectRequest(BaseModel):
    """Offline molecule inspection request (RDKit descriptors + optional analogs)."""

    name: str = Field(default="自定义分子", max_length=120)
    smiles: str = Field(min_length=1, max_length=4000)
    include_analogs: bool = False
    top_k: int = Field(default=6, ge=1, le=20)
    min_sim: float = Field(default=0.4, ge=0.0, le=1.0)

    @field_validator("smiles")
    @classmethod
    def _clean_smiles(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("SMILES 不能为空")
        return cleaned


class MoleculeMetrics(BaseModel):
    """Deterministic RDKit physicochemical properties for a single molecule."""

    name: str = ""
    smiles: str = ""
    MW: float = 0.0
    logP: float = 0.0
    TPSA: float = 0.0
    HBD: int = 0
    HBA: int = 0
    rotatable_bonds: int = 0
    QED: float = 0.0
    lipinski_violations: int = 0
    lipinski_pass: bool = False
    veber_pass: bool = False
    source: str = "rdkit"
    error: str | None = None


class AnalogItem(BaseModel):
    """Single rule-generated analog with deltas vs parent."""

    id: str
    label: str
    transform: str
    smiles: str
    MW: float
    logP: float
    TPSA: float
    HBD: int
    HBA: int
    QED: float
    qed: float
    dqed: float
    dlogP: float
    sim: float
    similarity: float
    lipinski_pass: bool = True


class RunSummary(BaseModel):
    """Summary entry persisted in SQLite for the history list."""

    run_id: str
    topic: str
    status: Literal["completed", "failed"]
    candidate_count: int
    candidate_names: list[str]
    parent_name: str | None = None
    elapsed: float | None = None
    report_path: str | None = None
    provider_model: str | None = None
    created_at: str
    error_message: str | None = None


class RunDetail(RunSummary):
    """Full persisted run record including structured stage outputs for interactive replay."""

    stages: dict[str, dict[str, Any]] = Field(default_factory=dict)
    options: dict[str, Any] = Field(default_factory=dict)
