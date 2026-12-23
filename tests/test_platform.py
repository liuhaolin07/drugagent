"""Comprehensive regression suite for DrugAgent v0.6 using real RDKit, SQLite, and FastAPI ASGI."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi.testclient import TestClient
import httpx
from openai import BadRequestError
from pydantic import SecretStr
import pytest
from rich.console import Console

from drugagent.agents.base import AsyncAgent, ToolSpec
from drugagent.agents.workflow import DiscoveryWorkflow
from drugagent.api import create_app
from drugagent.cli import run_cli
from drugagent.config import EmbeddingConfig, ProviderConfig, Settings, load_env_file
from drugagent.container import AppContainer
from drugagent.errors import MissingProviderError, ProviderError
from drugagent.llm.client import AsyncLLMClient, parse_json_object
from drugagent.schemas import AnalysisRequest, CandidateInput, RunDetail
from drugagent.service import AnalysisService
from drugagent.storage.history import RunHistoryStore
from drugagent.storage.reports import ReportStore
from drugagent.tools.cache import save_json
from drugagent.tools.chemistry import ChemistryToolkit, compute_mol_props
from drugagent.tools.generation import analyze_generation, pick_parent
from drugagent.tools.literature import KnowledgeBase, parse_pubmed_xml
from drugagent.tools.retriever import HybridRetriever

GEFITINIB_SMILES = "COc1cc2ncnc(Nc3ccc(F)c(Cl)c3)c2cc1OCCCN1CCOCC1"
ASPIRIN_SMILES = "CC(=O)Oc1ccccc1C(=O)O"


def _make_provider(name: str = "glm", model: str = "glm-4-flash", key: str = "test-secret") -> ProviderConfig:
    return ProviderConfig(
        name=name,
        base_url="https://example.invalid/v1",
        model=model,
        api_key=SecretStr(key),
    )


def _mock_chat_response(content: str = "", tool_calls=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=tool_calls)
            )
        ]
    )


async def _async_stream(chunks: list[str]):
    for piece in chunks:
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=piece))]
        )


# ── Configuration & Provider Tests ──────────────────────────────────────────

def test_env_loader_and_settings_support_custom_openai_compatible_endpoints(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text('# comment\nexport A="one"\nB=two=three\nDRUGAGENT_PORT=9001\n', encoding="utf-8")
    assert load_env_file(env_file) == {"A": "one", "B": "two=three", "DRUGAGENT_PORT": "9001"}
    assert load_env_file(tmp_path / "missing.env") == {}

    settings = Settings.from_env(
        environ={
            "DRUGAGENT_LLM_BASE_URL": "http://127.0.0.1:11434/v1",
            "DRUGAGENT_LLM_MODEL": "qwen2.5:14b",
            "DRUGAGENT_LLM_NAME": "ollama",
            "OPENAI_API_KEY": "sk-openai-test",
            "DRUGAGENT_REPORTS_DIR": "custom-reports",
            "DRUGAGENT_CACHE_DIR": "runtime-cache",
        },
        env_file=env_file,
        base_dir=tmp_path,
    )
    assert settings.port == 9001
    assert settings.reports_dir == tmp_path / "custom-reports"
    assert settings.cache_dir == tmp_path / "runtime-cache"
    names = [p.name for p in settings.providers]
    assert names[:2] == ["ollama", "openai"]
    assert settings.providers[0].configured is True  # keyless local Ollama works
    assert settings.providers[1].configured is True
    # Public metadata never exposes secret keys
    dumped = json.dumps([p.public_metadata() for p in settings.providers])
    assert "sk-openai-test" not in dumped

    with pytest.raises(ValueError):
        Settings.from_env(environ={"DRUGAGENT_PORT": "70000"}, env_file=tmp_path / "none", base_dir=tmp_path)


def test_providers_json_override(tmp_path: Path):
    cfg = Settings.from_env(
        environ={
            "DRUGAGENT_PROVIDERS_JSON": json.dumps(
                [
                    {
                        "name": "openrouter",
                        "base_url": "https://openrouter.ai/api/v1",
                        "model": "anthropic/claude-3.5-sonnet",
                        "api_key": "or-secret",
                        "supports_tools": True,
                    }
                ]
            )
        },
        env_file=tmp_path / "none",
        base_dir=tmp_path,
    )
    assert len(cfg.providers) == 1
    assert cfg.providers[0].name == "openrouter"
    assert cfg.providers[0].configured is True


# ── AsyncLLMClient & AsyncAgent Tests ───────────────────────────────────────

async def test_llm_missing_key_and_fallback_without_secret_leak():
    empty = AsyncLLMClient([])
    for _ in range(2):
        with pytest.raises(MissingProviderError):
            await empty.chat([])
        assert await empty.embed(["EGFR"]) is None

    failed_sdk = Mock()
    failed_sdk.chat.completions.create = AsyncMock(side_effect=RuntimeError("sensitive-upstream-key"))
    ok_sdk = Mock()
    ok_sdk.chat.completions.create = AsyncMock(return_value=_mock_chat_response("fallback ok"))

    client = AsyncLLMClient(
        [_make_provider("glm"), _make_provider("deepseek", "deepseek-chat")],
        client_factory=Mock(side_effect=[failed_sdk, ok_sdk]),
    )
    assert await client.chat([{"role": "user", "content": "hi"}]) == "fallback ok"

    ok_sdk.chat.completions.create = AsyncMock(side_effect=RuntimeError("private-diagnostic"))
    with pytest.raises(ProviderError) as exc_info:
        await client.chat([{"role": "user", "content": "hi"}])
    assert "sensitive" not in str(exc_info.value)
    assert "private-diagnostic" not in str(exc_info.value)
    assert "api_key" not in client.provider_status()[0]


async def test_llm_native_tools_bad_request_fallback_and_streaming():
    req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    resp = httpx.Response(400, request=req)
    bad_req = BadRequestError("tools unsupported", response=resp, body=None)

    sdk = Mock()
    sdk.chat.completions.create = AsyncMock(
        side_effect=[
            bad_req,
            _mock_chat_response("plain chat recovered"),
            _async_stream(["你好", "，", "DrugAgent"]),
        ]
    )
    client = AsyncLLMClient([_make_provider("custom")], client_factory=Mock(return_value=sdk))

    res = await client.complete(
        [{"role": "user", "content": "test"}],
        tools=[{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}],
    )
    assert res.content == "plain chat recovered"
    assert res.used_native_tools is False

    collected = [chunk async for chunk in client.stream_text([{"role": "user", "content": "stream"}])]
    assert "".join(collected) == "你好，DrugAgent"


def test_parse_json_object_handles_fences_and_rejects_non_dicts():
    assert parse_json_object('```json\n{"action":"final","text":"ok"}\n```') == {
        "action": "final",
        "text": "ok",
    }
    assert parse_json_object("[]") is None
    assert parse_json_object(None) is None


async def test_agent_native_tool_calling_and_streaming():
    # 1) Native OpenAI tool calling loop
    tool_call_obj = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="lookup", arguments='{"q": "EGFR"}'),
    )
    sdk = Mock()
    sdk.chat.completions.create = AsyncMock(
        side_effect=[
            _mock_chat_response("", tool_calls=[tool_call_obj]),
            _mock_chat_response("基于工具结果：EGFR T790M 由三代药物覆盖。"),
        ]
    )
    llm = AsyncLLMClient([_make_provider()], client_factory=Mock(return_value=sdk))
    seen_tools: list[str] = []

    async def fake_lookup(q: str):
        return {"hits": [f"result for {q}"]}

    agent = AsyncAgent(
        "文献检索员",
        "你是检索专家",
        llm,
        tools=[
            ToolSpec(
                name="lookup",
                description="检索",
                parameters={"type": "object", "properties": {"q": {"type": "string"}}},
                handler=fake_lookup,
            )
        ],
    )
    result = await agent.run(
        "检索 EGFR",
        on_tool_call=lambda name, _args: asyncio.sleep(0, result=seen_tools.append(name)),
    )
    assert seen_tools == ["lookup"]
    assert "T790M" in result.text
    assert len(result.tool_log) == 1 and result.tool_log[0]["ok"] is True

    # 2) Tool-free streaming agent emits live chunks
    sdk_stream = Mock()
    sdk_stream.chat.completions.create = AsyncMock(return_value=_async_stream(["第一句。", "第二句。"]))
    llm_stream = AsyncLLMClient([_make_provider()], client_factory=Mock(return_value=sdk_stream))
    deltas: list[str] = []

    async def collect_delta(chunk: str):
        deltas.append(chunk)

    reviewer = AsyncAgent("综合评审员", "你是评审专家", llm_stream)
    review_res = await reviewer.run("输出结论", on_delta=collect_delta)
    assert review_res.text == "第一句。第二句。"
    assert deltas == ["第一句。", "第二句。"]


async def test_agent_rejects_empty_unknown_and_exhausted_steps():
    for bad_reply in ('{"action":"final","text":""}', '{"action":"unknown"}'):
        sdk = Mock()
        sdk.chat.completions.create = AsyncMock(return_value=_mock_chat_response(bad_reply))
        llm = AsyncLLMClient([_make_provider()], client_factory=Mock(return_value=sdk))
        # Disable streaming to test direct reply path
        llm.providers[0].supports_streaming = False
        agent = AsyncAgent("reviewer", "review", llm)
        with pytest.raises(ProviderError):
            await agent.run("EGFR")

    sdk_loop = Mock()
    sdk_loop.chat.completions.create = AsyncMock(
        return_value=_mock_chat_response('{"action":"tool","name":"missing","args":{}}')
    )
    llm_loop = AsyncLLMClient([_make_provider()], client_factory=Mock(return_value=sdk_loop))
    agent_loop = AsyncAgent(
        "reviewer",
        "review",
        llm_loop,
        tools=[ToolSpec("ping", "ping", {"type": "object"}, lambda: "pong")],
        max_steps=1,
    )
    with pytest.raises(ProviderError):
        await agent_loop.run("EGFR")


# ── Chemistry, Generation & HybridRetriever Tests ───────────────────────────

async def test_chemistry_rdkit_veber_lipinski_and_generation(tmp_path: Path):
    props = compute_mol_props(GEFITINIB_SMILES)
    assert props is not None
    assert abs(props["MW"] - 446.91) < 0.05
    assert props["lipinski_pass"] is True
    assert props["lipinski_violations"] == 0
    assert props["veber_pass"] is True
    assert props["rotatable_bonds"] >= 0

    gen = analyze_generation("gefitinib", GEFITINIB_SMILES, top_k=6, min_sim=0.4)
    assert gen["ok"] is True
    assert gen["stats"]["generated"] == 55
    assert gen["stats"]["filtered"] == 48
    assert len(gen["analogs"]) == 6
    assert all("MW" in a and "dqed" in a and "smiles" in a for a in gen["analogs"])

    # Preferred parent selection
    chosen = pick_parent(
        [
            {"name": "gefitinib", "smiles": GEFITINIB_SMILES, "QED": 0.518, "lipinski_pass": True},
            {"name": "aspirin", "smiles": ASPIRIN_SMILES, "QED": 0.550, "lipinski_pass": True},
        ],
        preferred_name="gefitinib",
    )
    assert chosen["name"] == "gefitinib"


async def test_retriever_semantic_and_bm25_fallback(tmp_path: Path):
    cache_path = tmp_path / "embed_cache.json"
    docs = [
        {"title": "aspirin", "text": "antiplatelet cyclooxygenase"},
        {"title": "EGFR kinase", "text": "EGFR inhibitors T790M resistance"},
    ]

    # BM25 fallback when embed_fn returns None
    retriever_bm25 = HybridRetriever(embed_fn=AsyncMock(return_value=None), cache_path=cache_path)
    retriever_bm25.add(docs)
    hits, mode = await retriever_bm25.search("EGFR", top=1)
    assert mode == "bm25"
    assert hits[0]["title"] == "EGFR kinase"

    # Semantic mode + persistent hash cache
    async def fake_embed(texts: list[str]):
        return [[1.0, 0.0] if "EGFR" in t else [0.0, 1.0] for t in texts]

    embed_spy = AsyncMock(side_effect=fake_embed)
    retriever_sem = HybridRetriever(embed_fn=embed_spy, cache_path=cache_path)
    retriever_sem.add(docs)
    hits_sem, mode_sem = await retriever_sem.search("EGFR", top=1)
    assert mode_sem == "semantic"
    assert hits_sem[0]["title"] == "EGFR kinase"
    calls_first = embed_spy.await_count
    # Second identical search hits disk/memory cache with zero remote calls
    await retriever_sem.search("EGFR", top=1)
    assert embed_spy.await_count == calls_first


def test_parse_pubmed_xml():
    xml = b"""<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>40996745</PMID>
    <Article><Journal><ISOAbbreviation>J Med Chem</ISOAbbreviation></Journal>
    <ArticleTitle>Novel EGFR Inhibitors</ArticleTitle>
    <Abstract><AbstractText>Potent activity against T790M.</AbstractText></Abstract>
    <JournalIssue><PubDate><Year>2025</Year></PubDate></JournalIssue>
    </Article></MedlineCitation></PubmedArticle></PubmedArticleSet>"""
    papers = parse_pubmed_xml(xml)
    assert len(papers) == 1
    assert papers[0]["pmid"] == "40996745"
    assert papers[0]["journal"] == "J Med Chem"


# ── Storage Security & SQLite Persistence Tests ─────────────────────────────

def test_concurrent_cache_and_report_store_security(tmp_path: Path):
    cache_path = tmp_path / "nested" / "cache.json"
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda v: save_json(cache_path, {"value": v, "text": "EGFR" * 50}), range(16)))
    loaded = json.loads(cache_path.read_text(encoding="utf-8"))
    assert loaded["value"] in range(16)
    assert list(cache_path.parent.glob("*.tmp")) == []

    report_dir = tmp_path / "reports"
    store = ReportStore(report_dir)
    with ThreadPoolExecutor(max_workers=4) as pool:
        names = list(
            pool.map(
                lambda _: store.save("EGFR", {"report": {"text": "review", "refs": "PMID:1"}}),
                range(10),
            )
        )
    assert len(set(names)) == 10
    assert len(store.list()) == 10
    assert list(report_dir.glob("*.tmp")) == []

    # Path traversal & symlink protection
    secret = tmp_path / "private.md"
    secret.write_text("secret", encoding="utf-8")
    (report_dir / "report_link.md").symlink_to(secret)
    for bad in ("../private.md", "/etc/passwd", "notes.md", "report_link.md"):
        with pytest.raises(FileNotFoundError):
            store.resolve(bad)


def test_sqlite_run_history_persistence_and_search(tmp_path: Path):
    db = tmp_path / "history.db"
    store = RunHistoryStore(db)
    detail = RunDetail(
        run_id="run_001",
        topic="EGFR T790M 耐药",
        status="completed",
        candidate_count=2,
        candidate_names=["gefitinib", "osimertinib"],
        parent_name="gefitinib",
        elapsed=12.4,
        report_path="report_test.md",
        provider_model="glm/glm-4-flash",
        created_at="2026-12-23T04:00:00+00:00",
        options={"top_k": 6, "min_sim": 0.4},
        stages={"literature": {"text": "摘要"}, "report": {"text": "报告"}},
    )
    store.save_run(detail)

    # Simulate process restart with brand new RunHistoryStore instance
    reopened = RunHistoryStore(db)
    assert reopened.count() == 1
    assert len(reopened.list_runs(query="T790M")) == 1
    assert len(reopened.list_runs(query="nonexistent")) == 0
    fetched = reopened.get_run("run_001")
    assert fetched is not None
    assert fetched.stages["report"]["text"] == "报告"
    assert reopened.delete_run("run_001") is True
    assert reopened.get_run("run_001") is None


# ── End-to-End Pipeline, FastAPI HTTP/SSE/POST & CLI Tests ──────────────────

def _build_test_container(tmp_path: Path, *, configured: bool = True, pubmed_fail: bool = False, pubchem_fail: bool = False):
    repo_root = Path(__file__).resolve().parents[1]
    providers = [_make_provider("glm", "test-model", "test-key")] if configured else []
    settings = Settings(
        base_dir=repo_root,
        data_dir=repo_root / "data",
        web_dir=repo_root / "web",
        reports_dir=tmp_path / "reports",
        cache_dir=tmp_path / "cache",
        history_db_path=tmp_path / "history.db",
        providers=providers,
    )

    def _fake_chat_create(**kwargs):
        if kwargs.get("stream"):
            return _async_stream(["真实数据", "解读结论"])
        return _mock_chat_response('{"query": "EGFR inhibitors"}')

    sdk = Mock()
    sdk.chat.completions.create = AsyncMock(side_effect=_fake_chat_create)
    llm = AsyncLLMClient(providers, client_factory=Mock(return_value=sdk))

    container = AppContainer.build(settings, llm=llm)
    container.chemistry.load_default_candidates = lambda: [{"name": "gefitinib"}]
    if pubchem_fail:
        container.chemistry.fetch_smiles_from_pubchem = AsyncMock(side_effect=RuntimeError("pubchem offline"))
    else:
        container.chemistry.fetch_smiles_from_pubchem = AsyncMock(return_value=GEFITINIB_SMILES)

    if pubmed_fail:
        container.knowledge.search_pubmed = AsyncMock(side_effect=RuntimeError("pubmed offline"))
    else:
        container.knowledge.search_pubmed = AsyncMock(
            return_value={
                "results": [
                    {"pmid": "123456", "title": "EGFR TKI Evidence", "journal": "JMC", "year": "2026"}
                ],
                "cached_new": 1,
            }
        )
    return container


async def test_pipeline_streams_deltas_computes_once_and_persists_sqlite_and_markdown(tmp_path: Path):
    container = _build_test_container(tmp_path)
    try:
        events = [e async for e in container.service.stream_events("EGFR 抑制剂")]
        assert events[0]["type"] == "start"
        assert events[-1]["type"] == "done"
        stages = [e for e in events if e["type"] == "stage"]
        deltas = [e for e in events if e["type"] == "delta"]
        assert [s["stage"] for s in stages] == ["literature", "molecules", "optimization", "report"]
        assert len(deltas) > 0
        container.chemistry.fetch_smiles_from_pubchem.assert_awaited_once_with("gefitinib")

        expected = compute_mol_props(GEFITINIB_SMILES)
        assert stages[1]["molecules"][0]["MW"] == expected["MW"]
        assert str(expected["MW"]) in stages[3]["text"]
        assert stages[2]["stats"]["generated"] == 55
        assert len(stages[2]["analogs"]) == 6

        # Persisted both to Markdown and SQLite
        report_file = container.reports.resolve(events[-1]["report_path"])
        assert "PMID:123456" in report_file.read_text(encoding="utf-8")
        persisted = container.history.get_run(events[-1]["run_id"])
        assert persisted is not None
        assert persisted.parent_name == "gefitinib"
        assert persisted.stages["optimization"]["stats"]["filtered"] == 48
    finally:
        await container.aclose()


async def test_custom_smiles_candidates_bypass_pubchem(tmp_path: Path):
    container = _build_test_container(tmp_path, pubchem_fail=True)
    try:
        req = AnalysisRequest(
            topic="自定义口服小分子对比",
            candidates=[
                CandidateInput(name="aspirin", smiles=ASPIRIN_SMILES),
                CandidateInput(name="gefitinib_custom", smiles=GEFITINIB_SMILES),
            ],
            top_k=4,
            min_sim=0.45,
            parent_name="gefitinib_custom",
        )
        events = [e async for e in container.service.stream_events(req)]
        assert events[-1]["type"] == "done"
        container.chemistry.fetch_smiles_from_pubchem.assert_not_called()
        opt_stage = next(e for e in events if e.get("stage") == "optimization" and e["type"] == "stage")
        assert opt_stage["parent"] == "gefitinib_custom"
        assert len(opt_stage["analogs"]) <= 4
    finally:
        await container.aclose()


async def test_failure_semantics_missing_provider_pubchem_pubmed_and_incomplete(tmp_path: Path):
    # 1) Missing provider fails before any data lookup
    c_missing = _build_test_container(tmp_path / "m", configured=False)
    try:
        events = [e async for e in c_missing.service.stream_events("EGFR")]
        assert len(events) == 1
        assert events[0]["type"] == "error" and events[0]["code"] == "missing_provider"
        c_missing.chemistry.fetch_smiles_from_pubchem.assert_not_called()
        assert c_missing.reports.list() == []
        assert c_missing.history.count() == 0
    finally:
        await c_missing.aclose()

    # 2) All candidates failing aborts without publishing report
    c_mol_fail = _build_test_container(tmp_path / "f", pubchem_fail=True)
    try:
        events = [e async for e in c_mol_fail.service.stream_events("EGFR")]
        assert events[-1]["type"] == "error"
        assert events[-1]["code"] == "data_source_unavailable"
        assert c_mol_fail.reports.list() == []
        assert c_mol_fail.history.count() == 0
    finally:
        await c_mol_fail.aclose()

    # 3) PubMed failure emits explicit warning but still completes with local evidence
    c_pub_fail = _build_test_container(tmp_path / "p", pubmed_fail=True)
    try:
        events = [e async for e in c_pub_fail.service.stream_events("EGFR")]
        assert events[-1]["type"] == "done"
        lit_stage = next(e for e in events if e.get("stage") == "literature" and e["type"] == "stage")
        assert lit_stage["warnings"]
    finally:
        await c_pub_fail.aclose()

    # 4) Out-of-order/incomplete workflow never saves report
    c_bad_seq = _build_test_container(tmp_path / "s")
    try:
        async def broken_stream(_req, _cands):
            yield {"type": "stage", "stage": "report", "status": "done", "payload": {"text": "bad"}}

        c_bad_seq.workflow.stream_stages = broken_stream
        events = [e async for e in c_bad_seq.service.stream_events("EGFR")]
        assert events[-1]["type"] == "error"
        assert events[-1]["code"] == "analysis_failed"
        assert c_bad_seq.reports.list() == []
    finally:
        await c_bad_seq.aclose()


def test_http_rest_sse_post_runs_offline_inspector_and_history(tmp_path: Path):
    container = _build_test_container(tmp_path)
    app = create_app(container=container)

    with TestClient(app) as client:
        # Static & favicon
        assert client.get("/").status_code == 200
        assert "/static/app.js" in client.get("/").text
        assert client.get("/static/components.js").status_code == 200
        assert client.get("/favicon.ico").status_code == 200

        # Health & candidates presets
        health = client.get("/api/health").json()
        assert health["analysis_configured"] is True
        assert health["capabilities"]["custom_candidates"] is True
        assert "test-key" not in json.dumps(health)

        cands = client.get("/api/candidates").json()
        assert len(cands["presets"]) >= 3

        # Local search
        search = client.get("/api/search", params={"query": "EGFR"}).json()
        assert search["mode"] == "bm25"
        assert len(search["results"]) > 0

        # Molecule PNG & offline inspector
        png = client.get("/api/molimg", params={"smiles": "CCO"})
        assert png.status_code == 200
        assert png.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert client.get("/api/molimg").status_code == 400
        assert client.get("/api/molimg", params={"smiles": "not-a-smiles"}).status_code == 404

        inspected = client.post(
            "/api/molecules/inspect",
            json={"name": "Gefitinib", "smiles": GEFITINIB_SMILES, "include_analogs": True, "top_k": 3},
        )
        assert inspected.status_code == 200
        insp_data = inspected.json()
        assert insp_data["molecule"]["lipinski_pass"] is True
        assert len(insp_data["optimization"]["analogs"]) == 3

        assert (
            client.post("/api/molecules/inspect", json={"name": "bad", "smiles": "invalid###"}).status_code
            == 422
        )

        # Legacy GET SSE run + validation
        for bad_topic in ("", "   ", "x" * 201):
            assert client.get("/api/run", params={"topic": bad_topic}).status_code == 422

        get_sse = client.get("/api/run", params={"topic": "EGFR 抑制剂"})
        assert get_sse.status_code == 200
        assert "text/event-stream" in get_sse.headers["content-type"]
        get_events = [json.loads(line[6:]) for line in get_sse.text.splitlines() if line.startswith("data: ")]
        assert get_events[-1]["type"] == "done"

        # New POST /api/runs with custom SMILES
        post_sse = client.post(
            "/api/runs",
            json={
                "topic": "阿司匹林类药性测试",
                "candidates": [{"name": "aspirin", "smiles": ASPIRIN_SMILES}],
                "top_k": 3,
                "min_sim": 0.3,
            },
        )
        assert post_sse.status_code == 200
        post_events = [json.loads(line[6:]) for line in post_sse.text.splitlines() if line.startswith("data: ")]
        assert post_events[-1]["type"] == "done"
        run_id = post_events[-1]["run_id"]

        # Persisted SQLite run history CRUD + Markdown report download
        runs = client.get("/api/runs").json()["runs"]
        assert len(runs) == 2
        detail = client.get(f"/api/runs/{run_id}").json()
        assert detail["topic"] == "阿司匹林类药性测试"
        assert detail["stages"]["molecules"]["molecules"][0]["name"] == "aspirin"

        report = client.get(post_events[-1]["report_url"])
        assert report.status_code == 200
        assert "attachment" in report.headers["content-disposition"]
        assert client.get("/api/reports/report_missing.md").status_code == 404

        assert client.delete(f"/api/runs/{run_id}").status_code == 200
        assert client.get(f"/api/runs/{run_id}").status_code == 404


def test_keyless_demo_endpoint_computes_real_rdkit_data(tmp_path: Path):
    container = _build_test_container(tmp_path, configured=False)
    app = create_app(container=container)
    with TestClient(app) as client:
        resp = client.get("/api/demo")
        assert resp.status_code == 200
        data = resp.json()
        assert data["is_demo"] is True
        assert set(data["stages"].keys()) == {"literature", "molecules", "optimization", "report"}
        assert len(data["stages"]["molecules"]["molecules"]) == 4
        assert data["stages"]["optimization"]["stats"]["generated"] > 0
        assert len(data["stages"]["optimization"]["analogs"]) > 0
        assert "一句话看懂" in data["stages"]["literature"]["text"]


async def test_cli_runs_custom_smiles_and_history(tmp_path: Path):
    container = _build_test_container(tmp_path)
    try:
        buf = StringIO()
        code = await run_cli(
            ["自定义 CLI 测试", "--smiles", f"aspirin={ASPIRIN_SMILES}", "--top-k", "3"],
            container=container,
            console=Console(file=buf, width=100),
        )
        assert code == 0
        assert "报告已保存" in buf.getvalue()

        hist_buf = StringIO()
        hist_code = await run_cli(
            ["--history"],
            container=container,
            console=Console(file=hist_buf, width=120),
        )
        assert hist_code == 0
        assert "自定义 CLI 测试" in hist_buf.getvalue()
    finally:
        await container.aclose()

    c_empty = _build_test_container(tmp_path / "empty", configured=False)
    try:
        err_code = await run_cli(["EGFR"], container=c_empty, console=Console(file=StringIO()))
        assert err_code == 1
    finally:
        await c_empty.aclose()
