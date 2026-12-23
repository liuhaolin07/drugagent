import {
  moleculeKey,
  openMoleculeModal,
  qedToScore,
  renderAnalogExplorer,
  renderCandidateExplorer,
  renderCompareTray,
  summarizeSingleMolecule,
} from "./components.js";
import {
  el,
  formatDelta,
  moleculeCard,
  readSseStream,
  renderMarkdown,
} from "./ui.js";

const $ = (id) => document.getElementById(id);
const STAGES = ["literature", "molecules", "optimization", "report"];
const SHORT = {
  literature: "lit",
  molecules: "mol",
  optimization: "opt",
  report: "rep",
};
const STAGE_LABELS = {
  literature: "查资料（文献与知识库）",
  molecules: "测药性（性质与口服体检）",
  optimization: "改结构（规则微调优化）",
  report: "写报告（综合评审）",
};

const state = {
  controller: null,
  timer: null,
  configured: false,
  running: false,
  activeStage: null,
  presets: [],
  selectedPreset: "egfr",
  compareMap: new Map(),
  streamBuffers: { literature: "", molecules: "", optimization: "", report: "" },
  latestPayloads: {},
  rafIds: {},
};

const INITIAL_EMPTY = Object.fromEntries(
  STAGES.map((stage) => [stage, $(`c-${SHORT[stage]}`).innerHTML]),
);

function setStageStatus(stage, status) {
  if (!STAGES.includes(stage)) return;
  const pill = $(`p-${SHORT[stage]}`);
  pill.className = `pill ${{ running: "run", done: "done", error: "error" }[status] || ""}`;
  pill.textContent = {
    running: "进行中",
    done: "已完成",
    error: "未完成",
    waiting: "等待",
  }[status];
  const step = document.querySelector(`[data-stage="${stage}"]`);
  if (!step) return;
  step.className = `step ${status}`;
  step.querySelector("i").textContent = {
    running: "进行中",
    done: "完成",
    error: "中断",
    waiting: "待开始",
  }[status];
}

function showToolActivity(text) {
  const badge = $("tool-activity");
  if (!text) {
    badge.hidden = true;
    badge.textContent = "";
    return;
  }
  badge.textContent = text;
  badge.hidden = false;
}

function resetStagePanels() {
  for (const stage of STAGES) {
    if (state.rafIds[stage]) {
      cancelAnimationFrame(state.rafIds[stage]);
      delete state.rafIds[stage];
    }
    setStageStatus(stage, "waiting");
    state.streamBuffers[stage] = "";
    $(`c-${SHORT[stage]}`).classList.remove("streaming");
    $(`c-${SHORT[stage]}`).innerHTML = INITIAL_EMPTY[stage];
  }
  state.latestPayloads = {};
  $("mol-interactive").replaceChildren();
  $("opt-interactive").replaceChildren();
  $("mol-grid").replaceChildren();
  $("opt-grid").replaceChildren();
  $("lit-meta").textContent = "本地知识库 / PubMed 并发检索";
  $("progress-bar").style.width = "0%";
  $("download-report").hidden = true;
  showToolActivity("");
}

function syncCompareCheckboxes() {
  for (const box of document.querySelectorAll("input[data-compare-key]")) {
    box.checked = state.compareMap.has(box.dataset.compareKey);
  }
}

function syncCompareUI() {
  const count = state.compareMap.size;
  const trigger = $("open-compare-btn");
  $("compare-count").textContent = String(count);
  trigger.hidden = count === 0;
  const panel = $("compare-panel");
  if (count === 0) {
    panel.hidden = true;
    $("compare-content").replaceChildren();
  } else {
    renderCompareTray($("compare-content"), state.compareMap, {
      onRemove: (key) => {
        state.compareMap.delete(key);
        syncCompareUI();
        syncCompareCheckboxes();
      },
    });
  }
}

function toggleCompare(item) {
  const key = moleculeKey(item);
  if (state.compareMap.has(key)) {
    state.compareMap.delete(key);
  } else {
    if (state.compareMap.size >= 4) {
      const oldest = state.compareMap.keys().next().value;
      state.compareMap.delete(oldest);
    }
    state.compareMap.set(key, item);
    $("compare-panel").hidden = false;
  }
  syncCompareUI();
  syncCompareCheckboxes();
}

function inspectItem(item) {
  openMoleculeModal($("mol-modal"), $("modal-title"), $("modal-body"), item);
}

function scheduleStreamRender(stage) {
  if (state.rafIds[stage] || state.latestPayloads[stage]) return;
  state.rafIds[stage] = requestAnimationFrame(() => {
    delete state.rafIds[stage];
    if (state.latestPayloads[stage]) return;
    const container = $(`c-${SHORT[stage]}`);
    if (!container) return;
    container.classList.add("streaming");
    container.replaceChildren(renderMarkdown(state.streamBuffers[stage]));
  });
}

function renderCompletedStage(stage, data) {
  if (state.rafIds[stage]) {
    cancelAnimationFrame(state.rafIds[stage]);
    delete state.rafIds[stage];
  }
  setStageStatus(stage, "done");
  state.latestPayloads[stage] = data;
  const container = $(`c-${SHORT[stage]}`);
  container.classList.remove("streaming");

  if (stage === "literature") {
    const modeLabel = data.retrieval_mode === "semantic" ? "语义检索" : "BM25 关键词检索";
    const queryLabel = data.search_query ? ` · PubMed: ${data.search_query}` : "";
    $("lit-meta").textContent = `本地知识库（${modeLabel}）${queryLabel}`;
  }

  // Molecules and optimization already render interactive tables; show commentary cleanly below.
  const markdownParts = [];
  if (stage === "molecules") {
    if (data.text) markdownParts.push(data.text);
  } else if (stage === "optimization") {
    if (data.text) markdownParts.push(data.text);
  } else {
    if (data.text) markdownParts.push(data.text);
    if (data.table_md) markdownParts.push(data.table_md);
    if (data.refs) markdownParts.push(data.refs);
  }

  container.replaceChildren(renderMarkdown(markdownParts.join("\n\n")));
  for (const warning of data.warnings || []) {
    container.prepend(el("p", { className: "notice", textContent: warning }));
  }

  const idx = STAGES.indexOf(stage);
  $("progress-bar").style.width = `${(idx + 1) * 25}%`;

  if (stage === "molecules") {
    const molecules = data.molecules || [];
    renderCandidateExplorer($("mol-interactive"), molecules, {
      compareMap: state.compareMap,
      onToggleCompare: toggleCompare,
      onInspect: inspectItem,
    });
    $("mol-grid").replaceChildren(
      ...molecules
        .filter((m) => !m.error && m.smiles)
        .map((m) =>
          moleculeCard(m, {
            caption: `${m.name} · 像药分 ${qedToScore(m.QED) ?? "—"} 分 · ${m.lipinski_pass ? "适合口服" : "口服偏难"}`,
            onSelect: inspectItem,
          }),
        ),
    );
  }

  if (stage === "optimization") {
    renderAnalogExplorer($("opt-interactive"), data, {
      compareMap: state.compareMap,
      onToggleCompare: toggleCompare,
      onInspect: inspectItem,
    });
    $("opt-grid").replaceChildren(
      ...(data.analogs || []).map((a) =>
        moleculeCard(
          { ...a, name: `${a.id} · ${a.label || a.transform || ""}` },
          {
            caption: `${a.id} · ${a.label || a.transform || ""} / ${qedToScore(a.qed ?? a.QED) ?? "—"}分 (${a.dqed > 0 ? "+" : ""}${((a.dqed ?? 0) * 100).toFixed(1)}) · 保留 ${Math.round((a.sim ?? a.similarity ?? 0) * 100)}% 结构`,
            onSelect: (item) =>
              inspectItem({
                ...item,
                QED: a.QED ?? a.qed,
                name: `${a.id}（${a.label || a.transform || "改良方案"}）`,
              }),
          },
        ),
      ),
    );
  }
}

function finishRun(message, failed = false) {
  state.controller = null;
  clearInterval(state.timer);
  state.timer = null;
  state.running = false;
  showToolActivity("");
  $("go").disabled = !state.configured;
  $("go").innerHTML = 'AI 实时分析 <span aria-hidden="true">↗</span>';
  $("run-demo").disabled = false;
  $("stop-run").hidden = true;
  $("topic").disabled = false;
  $("status").textContent = message;
  if (failed && state.activeStage) {
    setStageStatus(state.activeStage, "error");
    $(`c-${SHORT[state.activeStage]}`)?.classList.remove("streaming");
  }
  state.activeStage = null;
}

function parseCustomCandidates(rawText) {
  const items = [];
  for (const rawLine of rawText.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const sep = line.includes(",") ? "," : line.includes("\t") ? "\t" : null;
    if (sep) {
      const [namePart, ...rest] = line.split(sep);
      const name = namePart.trim();
      const smiles = rest.join(sep).trim();
      if (name) items.push(smiles ? { name, smiles } : { name });
    } else {
      items.push({ name: line });
    }
  }
  return items;
}

function buildRunPayload(topic) {
  const topK = Math.max(1, Math.min(20, Number($("opt-top-k").value) || 6));
  const minSim = Math.max(0, Math.min(1, Number($("opt-min-sim").value) || 0.4));
  const parentName = $("opt-parent").value.trim() || null;

  let candidates = null;
  if (state.selectedPreset === "custom") {
    candidates = parseCustomCandidates($("custom-candidates-input").value);
    if (!candidates.length) {
      throw new Error("自定义模式下请至少输入一个候选药物名称或结构编码（SMILES）。");
    }
    if (candidates.length > 20) {
      throw new Error("单次分析最多支持 20 个候选分子。");
    }
  } else if (state.selectedPreset !== "egfr") {
    const preset = state.presets.find((p) => p.id === state.selectedPreset);
    if (preset?.candidates?.length) {
      candidates = preset.candidates;
    }
  }

  return {
    topic,
    candidates,
    top_k: topK,
    min_sim: minSim,
    parent_name: parentName,
  };
}

function updateComposerSummary() {
  const topK = Number($("opt-top-k").value) || 6;
  const minSimPct = Math.round((Number($("opt-min-sim").value) || 0.4) * 100);
  let label = "肺癌 EGFR 演示药组";
  let scopeTag = "默认演示药组";
  if (state.selectedPreset === "custom") {
    const count = parseCustomCandidates($("custom-candidates-input").value).length;
    label = `自定义药组 (${count} 个)`;
    scopeTag = `自定义药组 (${count} 个)`;
  } else {
    const preset = state.presets.find((p) => p.id === state.selectedPreset);
    if (preset) {
      label = `${preset.label}（${preset.candidates.length} 个药）`;
      scopeTag = preset.label;
    }
  }
  $("composer-summary").textContent = `${label} · 前 ${topK} 改良 · ≥ ${minSimPct}% 相似`;
  $("active-candidate-scope").textContent = scopeTag;
}

function renderPresetPreview() {
  const box = $("preset-preview");
  const customBox = $("custom-candidates-box");
  if (state.selectedPreset === "custom") {
    box.hidden = true;
    customBox.hidden = false;
    updateComposerSummary();
    return;
  }
  customBox.hidden = true;
  box.hidden = false;
  box.replaceChildren();
  const preset = state.presets.find((p) => p.id === state.selectedPreset);
  if (!preset) return;
  for (const cand of preset.candidates) {
    box.append(
      el(
        "span",
        { className: "cand-chip" },
        cand.name,
        cand.smiles ? el("small", { textContent: "内置结构" }) : null,
      ),
    );
  }
  updateComposerSummary();
}

async function beginAnalysis(topic) {
  if (state.running || !state.configured) return;

  let payload;
  try {
    payload = buildRunPayload(topic);
  } catch (error) {
    $("config-notice").textContent = error.message;
    $("config-notice").className = "notice error";
    $("config-notice").hidden = false;
    return;
  }

  $("config-notice").hidden = true;
  $("replay-banner").hidden = true;
  state.running = true;
  state.activeStage = null;
  resetStagePanels();

  $("go").disabled = true;
  $("go").textContent = "分析进行中…";
  $("run-demo").disabled = true;
  $("stop-run").hidden = false;
  $("topic").disabled = true;

  const startedAt = Date.now();
  $("elapsed").textContent = "00:00";
  $("status").textContent = "正在启动多智能体流程";
  state.timer = setInterval(() => {
    const seconds = Math.floor((Date.now() - startedAt) / 1000);
    $("elapsed").textContent =
      `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
  }, 500);

  state.controller = new AbortController();
  let terminalReached = false;

  try {
    const response = await fetch("/api/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(payload),
      signal: state.controller.signal,
    });
    if (!response.ok) {
      let detail = "启动分析失败，请检查输入参数。";
      try {
        const err = await response.json();
        if (err.detail) detail = typeof err.detail === "string" ? err.detail : detail;
      } catch {
        /* use default */
      }
      finishRun(detail, true);
      return;
    }

    await readSseStream(response, (event) => {
      if (event.type === "start") {
        $("status").textContent = `任务已启动（${(event.candidates || []).length} 个候选分子）`;
      } else if (event.type === "progress" && STAGES.includes(event.stage)) {
        state.activeStage = event.stage;
        setStageStatus(event.stage, "running");
        showToolActivity("");
        $("status").textContent = `正在执行：${STAGE_LABELS[event.stage]}…`;
      } else if (event.type === "tool_call") {
        showToolActivity(`调用工具：${event.tool}`);
      } else if (event.type === "delta" && STAGES.includes(event.stage)) {
        state.streamBuffers[event.stage] += event.delta || "";
        scheduleStreamRender(event.stage);
      } else if (event.type === "stage" && STAGES.includes(event.stage)) {
        showToolActivity("");
        renderCompletedStage(event.stage, event);
      } else if (event.type === "done") {
        terminalReached = true;
        finishRun(`分析完成 · 用时 ${event.elapsed}s`);
        if (event.report_path) {
          $("download-report").href = `/api/reports/${encodeURIComponent(event.report_path)}`;
          $("download-report").hidden = false;
        }
        loadRunHistory();
        loadHealth();
      } else if (event.type === "error") {
        terminalReached = true;
        finishRun(event.message || "分析未能完成，请重试。", true);
      }
    });

    if (!terminalReached && state.running) {
      finishRun("连接已中断。已收到的阶段结果保留，请重试。", true);
    }
  } catch (error) {
    if (error.name === "AbortError") {
      finishRun("分析已由用户手动停止。", true);
    } else {
      finishRun("连接分析服务失败，请检查网络或后端状态后重试。", true);
    }
  }
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    signal: AbortSignal.timeout(25000),
    ...options,
  });
  if (!response.ok) {
    let message = "服务请求失败";
    try {
      const data = await response.json();
      if (data.detail) message = typeof data.detail === "string" ? data.detail : message;
    } catch {
      /* ignore */
    }
    throw new Error(message);
  }
  return response.json();
}

async function loadHealth() {
  try {
    const health = await requestJson("/api/health");
    state.configured = Boolean(health.analysis_configured);
    if (health.version) $("version-badge").textContent = health.version;
    $("history-count-badge").textContent = String(health.history_count ?? 0);
    $("health-label").textContent = state.configured
      ? "分析服务已就绪"
      : "本地工具可用 · 模型待配置";
    $("health-dot").className = `status-dot ${state.configured ? "ready" : "warning"}`;
    const configuredModels = (health.providers || [])
      .filter((p) => p.configured)
      .map((p) => `${p.name}/${p.model}`);
    $("provider-label").textContent = configuredModels.join(" → ") || "待配置";
    if (!state.running) $("go").disabled = !state.configured;
    if (!state.configured) {
      $("config-notice").textContent =
        "还没配置 AI 模型密钥？没关系——直接点右上方的「免密钥看演示 ✦」即可体验完整 4 步流程，或使用下方免费的「单分子体检器」和「科普知识库」。";
      $("config-notice").className = "notice";
      $("config-notice").hidden = false;
    } else {
      $("config-notice").hidden = true;
    }
  } catch {
    $("health-label").textContent = "服务状态检测失败";
    $("health-dot").className = "status-dot error";
    $("config-notice").textContent = "无法读取服务状态，请确认后端服务正在运行并刷新页面。";
    $("config-notice").className = "notice error";
    $("config-notice").hidden = false;
  }
}

async function runKeylessDemo() {
  if (state.running) return;
  const demoBtn = $("run-demo");
  demoBtn.disabled = true;
  demoBtn.textContent = "正在计算示例…";
  resetStagePanels();
  $("status").textContent = "正在用 RDKit 实时计算演示分子…";
  $("elapsed").textContent = "00:00";

  try {
    const demo = await requestJson("/api/demo");
    $("replay-badge").textContent = "免密钥互动演示";
    $("replay-meta").textContent =
      "以下分子结构、像药评分与改良方案均为 RDKit 实时真算，解说为教学示例；配置模型密钥后即可对任意主题做实时 AI 分析。";
    $("replay-banner").hidden = false;
    $("topic").value = "EGFR 抑制剂";
    $("elapsed").textContent = `${demo.elapsed}s`;

    for (const stage of STAGES) {
      if (demo.stages?.[stage]) {
        renderCompletedStage(stage, demo.stages[stage]);
      }
    }
    $("status").textContent = "演示加载完成 · 可点击分子名看详解，或勾选对比多个分子";
    document.querySelector(".results-heading")?.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) {
    $("status").textContent = `演示加载失败：${error.message}`;
  } finally {
    demoBtn.disabled = false;
    demoBtn.textContent = "免密钥看演示 ✦";
  }
}

async function loadCandidatesMeta() {
  try {
    const data = await requestJson("/api/candidates");
    state.presets = data.presets || [];
    renderPresetPreview();
  } catch {
    /* keep default UI text */
  }
}

async function replayRun(runId) {
  if (state.running) return;
  try {
    const detail = await requestJson(`/api/runs/${encodeURIComponent(runId)}`);
    resetStagePanels();
    $("topic").value = detail.topic;
    $("elapsed").textContent =
      detail.elapsed != null ? `${detail.elapsed}s` : "—";
    $("status").textContent = `历史回放 · ${new Date(detail.created_at).toLocaleString("zh-CN")}`;
    $("replay-badge").textContent = "正在查看历史分析记录";
    $("replay-meta").textContent =
      `「${detail.topic}」· ${detail.candidate_count} 个候选分子${detail.provider_model ? ` · ${detail.provider_model}` : ""}`;
    $("replay-banner").hidden = false;

    for (const stage of STAGES) {
      if (detail.stages?.[stage]) {
        renderCompletedStage(stage, detail.stages[stage]);
      }
    }
    if (detail.report_path) {
      $("download-report").href = `/api/reports/${encodeURIComponent(detail.report_path)}`;
      $("download-report").hidden = false;
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch (error) {
    $("status").textContent = `加载历史记录失败：${error.message}`;
  }
}

async function loadRunHistory(query = "") {
  const list = $("run-history-list");
  try {
    const params = new URLSearchParams({ limit: "50" });
    if (query.trim()) params.set("q", query.trim());
    const [runsData, reportsData] = await Promise.all([
      requestJson(`/api/runs?${params}`),
      requestJson("/api/reports"),
    ]);

    const runs = runsData.runs || [];
    $("history-count-badge").textContent = String(runs.length);
    list.replaceChildren();

    if (!runs.length) {
      list.textContent = query.trim()
        ? "没有匹配的历史记录。"
        : "还没有历史记录。完成一次 AI 分析后会自动保存，随时可以回放查看。";
    } else {
      for (const run of runs) {
        const row = el(
          "div",
          { className: "run-row" },
          el(
            "div",
            { className: "run-info" },
            el("strong", { textContent: run.topic }),
            el(
              "div",
              { className: "run-sub" },
              el("span", { textContent: `${run.candidate_count} 个候选` }),
              run.parent_name ? el("span", { textContent: `改良底稿 ${run.parent_name}` }) : null,
              run.elapsed != null ? el("span", { textContent: `${run.elapsed}s` }) : null,
              el("time", {
                dateTime: run.created_at,
                textContent: new Date(run.created_at).toLocaleString("zh-CN"),
              }),
            ),
          ),
          el(
            "div",
            { className: "run-actions" },
            el("button", {
              type: "button",
              className: "secondary small",
              textContent: "回放",
              onClick: () => replayRun(run.run_id),
            }),
            run.report_path
              ? el("a", {
                  className: "text-link",
                  href: `/api/reports/${encodeURIComponent(run.report_path)}`,
                  textContent: "报告 ↓",
                })
              : null,
            el("button", {
              type: "button",
              className: "danger-ghost small",
              textContent: "删除",
              onClick: async () => {
                await requestJson(`/api/runs/${encodeURIComponent(run.run_id)}`, {
                  method: "DELETE",
                });
                loadRunHistory($("history-filter").value);
                loadHealth();
              },
            }),
          ),
        );
        list.append(row);
      }
    }

    const reports = reportsData.reports || [];
    const archiveDetails = $("report-archive-details");
    const reportList = $("report-list");
    $("archive-count").textContent = String(reports.length);
    archiveDetails.hidden = reports.length === 0;
    reportList.replaceChildren();
    for (const report of reports) {
      reportList.append(
        el(
          "div",
          { className: "report-row" },
          el(
            "div",
            {},
            el("strong", { textContent: report.title }),
            el("div", {
              className: "run-sub",
              textContent: new Date(report.created_at).toLocaleString("zh-CN"),
            }),
          ),
          el("a", {
            className: "text-link",
            href: `/api/reports/${encodeURIComponent(report.name)}`,
            textContent: "下载 ↓",
          }),
        ),
      );
    }
  } catch {
    list.textContent = "历史记录读取失败，请点击刷新重试。";
  }
}

async function runOfflineInspect(event) {
  event?.preventDefault();
  const name = $("inspect-name").value.trim() || "自定义分子";
  const smiles = $("inspect-smiles").value.trim();
  const includeAnalogs = $("inspect-analogs").checked;
  if (!smiles) return;

  const btn = $("inspect-btn");
  const output = $("inspect-output");
  btn.disabled = true;
  output.textContent = "正在给分子做体检并绘制二维结构…";

  try {
    const data = await requestJson("/api/molecules/inspect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, smiles, include_analogs: includeAnalogs }),
    });
    const mol = data.molecule;
    const score = qedToScore(mol.QED);
    const plainVerdict = summarizeSingleMolecule(mol, data.optimization);

    const previewCard = el(
      "div",
      { className: "inspect-preview-card" },
      moleculeCard(mol, {
        caption: `${mol.name} · 像药分 ${score} 分`,
        onSelect: inspectItem,
      }),
      el("button", {
        type: "button",
        className: "secondary small",
        style: "margin-top:8px;width:100%;",
        textContent: state.compareMap.has(moleculeKey(mol)) ? "已在对比栏" : "加入对比栏",
        onClick: () => toggleCompare({ ...mol, kind: "体检分子" }),
      }),
    );

    const detailBox = el("div");
    if (plainVerdict) {
      detailBox.append(
        el(
          "div",
          { className: "plain-summary" },
          el("strong", { textContent: "一句话体检结论" }),
          el("span", { textContent: plainVerdict }),
        ),
      );
    }

    detailBox.append(
      el(
        "div",
        { className: "stats-strip" },
        el("span", { className: "stat-chip" }, "像药评分", el("strong", { textContent: `${score} 分 (QED ${mol.QED})` })),
        el("span", { className: "stat-chip" }, "分子量 MW", el("strong", { textContent: mol.MW })),
        el("span", { className: "stat-chip" }, "油水性 logP", el("strong", { textContent: mol.logP })),
        el("span", { className: "stat-chip" }, "极性面积 TPSA", el("strong", { textContent: mol.TPSA })),
        el("span", { className: "stat-chip" }, "氢键 供/受", el("strong", { textContent: `${mol.HBD} / ${mol.HBA}` })),
        el(
          "span",
          { className: `badge ${mol.lipinski_pass ? "pass" : "fail"}` },
          mol.lipinski_pass ? "适合口服" : `口服偏难(${mol.lipinski_violations}项)`,
        ),
        el(
          "span",
          { className: `badge ${mol.veber_pass ? "pass" : "fail"}` },
          mol.veber_pass ? "肠道易吸收" : "吸收偏难",
        ),
      ),
    );

    if (data.optimization?.ok) {
      const analogHost = el("div");
      renderAnalogExplorer(
        analogHost,
        { parent: mol.name, ...data.optimization },
        {
          compareMap: state.compareMap,
          onToggleCompare: toggleCompare,
          onInspect: inspectItem,
          showPlainSummary: false,
        },
      );
      detailBox.append(analogHost);
    }

    output.replaceChildren(
      el("div", { className: "inspect-result-grid" }, previewCard, detailBox),
    );
  } catch (error) {
    output.replaceChildren(
      el("p", { className: "notice error", textContent: error.message }),
    );
  } finally {
    btn.disabled = false;
  }
}

function toggleGlossary(forceOpen = null) {
  const panel = $("glossary-panel");
  const open = forceOpen === null ? panel.hidden : Boolean(forceOpen);
  panel.hidden = !open;
  $("toggle-glossary").setAttribute("aria-expanded", String(open));
  if (open) {
    panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

// ── Event Bindings ──────────────────────────────────────────────────────────
$("analysis-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const topic = $("topic").value.trim();
  if (topic) beginAnalysis(topic);
});

$("run-demo").addEventListener("click", runKeylessDemo);
$("toggle-glossary").addEventListener("click", () => toggleGlossary());
$("open-glossary-inline").addEventListener("click", () => toggleGlossary(true));
$("close-glossary").addEventListener("click", () => toggleGlossary(false));

$("stop-run").addEventListener("click", () => {
  state.controller?.abort();
});

$("exit-replay").addEventListener("click", () => {
  $("replay-banner").hidden = true;
  resetStagePanels();
  $("status").textContent = "准备就绪 · 可点击「免密钥看演示」立即体验";
  $("elapsed").textContent = "00:00";
});

for (const btn of document.querySelectorAll("[data-topic]")) {
  btn.addEventListener("click", () => {
    if (!state.running) {
      $("topic").value = btn.dataset.topic;
      $("topic").focus();
    }
  });
}

for (const tab of document.querySelectorAll("[data-preset]")) {
  tab.addEventListener("click", () => {
    state.selectedPreset = tab.dataset.preset;
    for (const other of document.querySelectorAll("[data-preset]")) {
      other.classList.toggle("active", other === tab);
    }
    const preset = state.presets.find((p) => p.id === state.selectedPreset);
    if (preset?.topic && !state.running) {
      $("topic").value = preset.topic;
    }
    renderPresetPreview();
  });
}

for (const id of ["opt-top-k", "opt-min-sim", "custom-candidates-input"]) {
  $(id).addEventListener("input", updateComposerSummary);
}

$("open-compare-btn").addEventListener("click", () => {
  const panel = $("compare-panel");
  panel.hidden = false;
  panel.scrollIntoView({ behavior: "smooth", block: "start" });
});

$("close-compare").addEventListener("click", () => {
  $("compare-panel").hidden = true;
});

$("clear-compare").addEventListener("click", () => {
  state.compareMap.clear();
  syncCompareUI();
  syncCompareCheckboxes();
});

$("modal-close").addEventListener("click", () => {
  $("mol-modal").close?.();
  $("mol-modal").removeAttribute("open");
});

$("inspect-form").addEventListener("submit", runOfflineInspect);

for (const sampleBtn of document.querySelectorAll("[data-sample-smiles]")) {
  sampleBtn.addEventListener("click", () => {
    $("inspect-name").value = sampleBtn.dataset.sampleName;
    $("inspect-smiles").value = sampleBtn.dataset.sampleSmiles;
    runOfflineInspect();
  });
}

$("search-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const query = $("search-query").value.trim();
  if (!query) return;
  const button = $("search-button");
  const target = $("search-results");
  button.disabled = true;
  target.textContent = "检索中…";
  try {
    const data = await requestJson(
      `/api/search?${new URLSearchParams({ query })}`,
    );
    $("search-mode-tag").textContent =
      data.mode === "semantic" ? "语义向量检索" : "BM25 关键词检索";
    target.replaceChildren();
    if (!data.results.length) {
      target.textContent = "没有找到相关知识。";
    }
    for (const hit of data.results) {
      target.append(
        el(
          "article",
          { className: "search-hit" },
          el("h3", { textContent: hit.title }),
          el("p", { textContent: hit.text }),
          el("small", { textContent: hit.source }),
        ),
      );
    }
  } catch {
    target.textContent = "检索失败，请检查服务状态并重试。";
  } finally {
    button.disabled = false;
  }
});

$("refresh-history").addEventListener("click", () =>
  loadRunHistory($("history-filter").value),
);

let historyFilterTimer = null;
$("history-filter").addEventListener("input", () => {
  clearTimeout(historyFilterTimer);
  historyFilterTimer = setTimeout(
    () => loadRunHistory($("history-filter").value),
    220,
  );
});

for (const navLink of document.querySelectorAll("[data-nav]")) {
  navLink.addEventListener("click", () => {
    for (const item of document.querySelectorAll("[data-nav]")) {
      item.classList.toggle("selected", item === navLink);
    }
    const label = navLink.querySelectorAll("span")[1]?.textContent || "分析工作台";
    $("active-section-label").textContent = label;
  });
}

window.addEventListener("pagehide", () => {
  state.controller?.abort();
  clearInterval(state.timer);
});

loadHealth();
loadCandidatesMeta();
loadRunHistory();
