// Interactive molecule & analog tables, plain-language auto-summaries, side-by-side comparison tray, and detail modal.
import { copyText, el, formatDelta, molImgUrl } from "./ui.js";

export const METRIC_TIPS = {
  MW: "分子量（MW）：分子的“体重”，常见口服药通常不超过 500。",
  logP: "油水性（logP）：衡量分子偏油还是偏水，0~5 之间通常更容易吸收。",
  TPSA: "极性表面积（TPSA）：分子表面亲水区域大小，≤ 140 通常更易穿过细胞膜。",
  HBD: "氢键供体（HBD）：分子可给出氢键的位点数，口服药通常 ≤ 5。",
  HBA: "氢键受体（HBA）：分子可接受氢键的位点数，口服药通常 ≤ 10。",
  QED: "像药评分（QED）：0~100 分（原值 0~1），越高越接近历史上成功上市的成熟药物。",
  Lipinski: "口服体检（Lipinski 五规则）：国际通用的口服小分子初筛标准（体重、油水性、氢键均达标）。",
  Veber: "肠道吸收（Veber 规则）：从分子柔韧度与极性面积评估是否容易经肠道吸收。",
  sim: "结构相似度（Tanimoto）：与原药保留了多少相同化学骨架，越高越可能维持原有药效。",
};

export function moleculeKey(item) {
  return item.smiles || `name:${(item.name || item.id || "").toLowerCase()}`;
}

export function qedToScore(qed) {
  if (typeof qed !== "number" || Number.isNaN(qed)) return null;
  return Math.round(qed * 100);
}

export function qedRating(qed) {
  if (typeof qed !== "number" || Number.isNaN(qed)) return { label: "未知", cls: "" };
  if (qed >= 0.7) return { label: "优秀", cls: "pass" };
  if (qed >= 0.5) return { label: "良好", cls: "pass" };
  if (qed >= 0.35) return { label: "中等", cls: "warn" };
  return { label: "偏低", cls: "fail" };
}

export function summarizeSingleMolecule(mol, optimization = null) {
  if (!mol || mol.error) return "";
  const score = qedToScore(mol.QED);
  const rating = qedRating(mol.QED);
  const oralText = mol.lipinski_pass ? "符合常规口服药条件" : `超出常规口服阈值（${mol.lipinski_violations} 项）`;
  const mwHint = mol.MW <= 500 ? "分子大小适中" : "分子偏大";
  const logpHint =
    mol.logP < 0 ? "偏亲水" : mol.logP <= 5 ? "油水均衡" : "偏亲油";
  let text = `${mol.name || "该分子"}${oralText}，像药评分 ${score} 分（${rating.label}）：${mwHint}（MW ${mol.MW}）、${logpHint}（logP ${mol.logP}）、${mol.veber_pass !== false ? "预计肠道吸收良好" : "透膜吸收可能偏难"}。`;
  if (optimization?.ok && optimization.stats) {
    const s = optimization.stats;
    if (s.improved > 0) {
      text += ` 系统尝试微调产出 ${s.generated} 个新结构，其中 ${s.improved} 个评分更高（最高提升 +${(s.best_dqed * 100).toFixed(1)} 分）。`;
    } else {
      text += ` 系统枚举了 ${s.generated} 个微调结构，但未发现评分更高的新方案（原结构已较接近局部最优）。`;
    }
  }
  return text;
}

export function summarizeCandidatesPlain(molecules) {
  const valid = (molecules || []).filter((m) => m && !m.error);
  if (!valid.length) return "";
  const passed = valid.filter((m) => m.lipinski_pass).length;
  const best = valid.reduce((top, cur) => ((cur.QED ?? -1) > (top.QED ?? -1) ? cur : top), valid[0]);
  const bestScore = qedToScore(best.QED);
  return `共为 ${valid.length} 个候选分子完成“成药体检”：${passed} 个适合常规口服，综合像药评分最高的是 ${best.name}（${bestScore} 分 / QED ${best.QED}）。点击分子名称可看详细解释，勾选左侧框可并排对比。`;
}

export function summarizeOptimizationPlain(payload) {
  const stats = payload?.stats;
  if (!stats) return "";
  const parent = payload.parent || "母体分子";
  const best = (payload.analogs || [])[0];
  let summary = `以「${parent}」为底稿，程序自动尝试了 ${stats.transforms} 种化学小改动，生成 ${stats.generated} 个新分子，其中 ${stats.filtered} 个符合基础口服条件。`;
  if (best && stats.improved > 0) {
    const pct = Math.round((best.sim ?? best.similarity ?? 0) * 100);
    summary += ` 表现最好的 ${best.id}（${best.label || best.transform}）把像药评分提高了 +${(best.dqed * 100).toFixed(1)} 分，同时保留了 ${pct}% 的原结构特征。`;
  } else {
    summary += " 本轮微调中未出现像药评分高于原药的新方案，原药结构已较成熟。";
  }
  return summary;
}

function thWithTip(label, sub, tipKey) {
  return el(
    "th",
    { title: METRIC_TIPS[tipKey] || "", className: tipKey ? "has-tip" : "" },
    el("span", { textContent: label }),
    sub ? el("small", { className: "th-sub", textContent: sub }) : null,
  );
}

export function renderCandidateExplorer(container, molecules, { compareMap, onToggleCompare, onInspect }) {
  container.replaceChildren();
  if (!Array.isArray(molecules) || !molecules.length) return;

  const plainSummary = summarizeCandidatesPlain(molecules);
  if (plainSummary) {
    container.append(
      el(
        "div",
        { className: "plain-summary" },
        el("strong", { textContent: "一句话看懂" }),
        el("span", { textContent: plainSummary }),
      ),
    );
  }

  const filterState = { query: "", lipinskiOnly: false, sortBy: "default" };
  const toolbar = el("div", { className: "table-toolbar" });
  const searchInput = el("input", {
    type: "search",
    placeholder: "搜索分子名…",
    "aria-label": "筛选候选分子",
  });
  const lipinskiToggle = el("input", { type: "checkbox" });
  const sortSelect = el(
    "select",
    { "aria-label": "排序方式" },
    el("option", { value: "default", textContent: "默认顺序" }),
    el("option", { value: "qed_desc", textContent: "像药评分（QED）从高到低" }),
    el("option", { value: "mw_asc", textContent: "分子量（MW）从轻到重" }),
    el("option", { value: "logp_asc", textContent: "油水性（logP）从低到高" }),
    el("option", { value: "tpsa_asc", textContent: "极性面积（TPSA）从低到高" }),
  );

  toolbar.append(
    searchInput,
    el("label", { className: "checkbox-inline" }, lipinskiToggle, "仅看适合口服"),
    sortSelect,
  );

  const tableHost = el("div", { className: "table-scroll" });
  container.append(toolbar, tableHost);

  function draw() {
    let rows = molecules.slice();
    if (filterState.query) {
      const q = filterState.query.toLowerCase();
      rows = rows.filter((m) => String(m.name || "").toLowerCase().includes(q));
    }
    if (filterState.lipinskiOnly) {
      rows = rows.filter((m) => !m.error && m.lipinski_pass);
    }
    if (filterState.sortBy === "qed_desc") {
      rows.sort((a, b) => (b.QED ?? -1) - (a.QED ?? -1));
    } else if (filterState.sortBy === "mw_asc") {
      rows.sort((a, b) => (a.MW ?? 99999) - (b.MW ?? 99999));
    } else if (filterState.sortBy === "logp_asc") {
      rows.sort((a, b) => (a.logP ?? 999) - (b.logP ?? 999));
    } else if (filterState.sortBy === "tpsa_asc") {
      rows.sort((a, b) => (a.TPSA ?? 9999) - (b.TPSA ?? 9999));
    }

    const tbody = el("tbody");
    if (!rows.length) {
      tbody.append(
        el("tr", {}, el("td", { colSpan: 9, textContent: "当前筛选条件下无匹配候选分子。" })),
      );
    } else {
      for (const row of rows) {
        if (row.error) {
          tbody.append(
            el(
              "tr",
              {},
              el("td", {}, "—"),
              el("td", { textContent: row.name || "?" }),
              el("td", { colSpan: 7, textContent: `获取失败：${row.error}` }),
            ),
          );
          continue;
        }
        const key = moleculeKey(row);
        const checkbox = el("input", {
          type: "checkbox",
          checked: compareMap.has(key),
          dataset: { compareKey: key },
          "aria-label": `对比 ${row.name}`,
          onChange: () => onToggleCompare({ ...row, kind: "候选分子" }),
        });
        const nameBtn = el("button", {
          type: "button",
          className: "row-link-btn",
          textContent: row.name,
          onClick: () => onInspect(row),
        });
        const score = qedToScore(row.QED);
        const rating = qedRating(row.QED);
        const qedCell = el(
          "td",
          { title: `QED 原始分 ${row.QED}（满分 1.0）` },
          el("strong", { textContent: score != null ? `${score}分` : "—" }),
          " ",
          el("span", { className: `badge ${rating.cls}`, textContent: rating.label }),
        );
        const lipBadge = el("span", {
          className: `badge ${row.lipinski_pass ? "pass" : "fail"}`,
          title: METRIC_TIPS.Lipinski,
          textContent: row.lipinski_pass ? "适合口服" : `偏难(${row.lipinski_violations ?? 1}项)`,
        });
        const veberBadge = el("span", {
          className: `badge ${row.veber_pass !== false ? "pass" : "fail"}`,
          title: METRIC_TIPS.Veber,
          textContent: row.veber_pass !== false ? "易吸收" : "偏难",
        });

        tbody.append(
          el(
            "tr",
            {},
            el("td", {}, checkbox),
            el("td", {}, nameBtn),
            qedCell,
            el("td", {}, lipBadge),
            el("td", {}, veberBadge),
            el("td", { textContent: row.MW ?? "—" }),
            el("td", { textContent: row.logP ?? "—" }),
            el("td", { textContent: row.TPSA ?? "—" }),
            el("td", { textContent: `${row.HBD ?? "—"} / ${row.HBA ?? "—"}` }),
          ),
        );
      }
    }

    const table = el(
      "table",
      { className: "data-table" },
      el(
        "thead",
        {},
        el(
          "tr",
          {},
          el("th", { textContent: "对比" }),
          el("th", { textContent: "候选分子" }),
          thWithTip("像药评分", "QED", "QED"),
          thWithTip("口服体检", "Lipinski", "Lipinski"),
          thWithTip("吸收评估", "Veber", "Veber"),
          thWithTip("分子量", "MW", "MW"),
          thWithTip("油水性", "logP", "logP"),
          thWithTip("极性面积", "TPSA", "TPSA"),
          thWithTip("氢键", "供/受", "HBD"),
        ),
      ),
      tbody,
    );
    tableHost.replaceChildren(table);
  }

  searchInput.addEventListener("input", () => {
    filterState.query = searchInput.value.trim();
    draw();
  });
  lipinskiToggle.addEventListener("change", () => {
    filterState.lipinskiOnly = lipinskiToggle.checked;
    draw();
  });
  sortSelect.addEventListener("change", () => {
    filterState.sortBy = sortSelect.value;
    draw();
  });
  draw();
}

export function renderAnalogExplorer(
  container,
  payload,
  { compareMap, onToggleCompare, onInspect, showPlainSummary = true },
) {
  container.replaceChildren();
  const analogs = payload?.analogs || [];
  const stats = payload?.stats;
  if (!analogs.length && !stats) return;

  const plainSummary = showPlainSummary ? summarizeOptimizationPlain(payload) : "";
  if (plainSummary) {
    container.append(
      el(
        "div",
        { className: "plain-summary" },
        el("strong", { textContent: "一句话看懂" }),
        el("span", { textContent: plainSummary }),
      ),
    );
  }

  if (stats) {
    const strip = el(
      "div",
      { className: "stats-strip" },
      payload.parent
        ? el("span", { className: "stat-chip" }, "改良底稿", el("strong", { textContent: payload.parent }))
        : null,
      el("span", { className: "stat-chip" }, "尝试新方案", el("strong", { textContent: `${stats.generated} 个` })),
      el("span", { className: "stat-chip" }, "通过口服体检", el("strong", { textContent: `${stats.filtered} 个` })),
      el("span", { className: "stat-chip" }, "评分超越原药", el("strong", { textContent: `${stats.improved} 个` })),
      el(
        "span",
        { className: "stat-chip" },
        "最高提分",
        el("strong", {
          textContent: stats.best_dqed > 0 ? `+${(stats.best_dqed * 100).toFixed(1)} 分` : "无提升",
        }),
      ),
    );
    container.append(strip);
  }

  if (!analogs.length) return;

  const filterState = { improvedOnly: false, sortBy: "qed_desc" };
  const toolbar = el("div", { className: "table-toolbar" });
  const improvedToggle = el("input", { type: "checkbox" });
  const sortSelect = el(
    "select",
    { "aria-label": "类似物排序" },
    el("option", { value: "qed_desc", textContent: "像药评分从高到低" }),
    el("option", { value: "dqed_desc", textContent: "提分幅度从高到低" }),
    el("option", { value: "sim_desc", textContent: "与原药相似度从高到低" }),
    el("option", { value: "logp_asc", textContent: "油水性（logP）从低到高" }),
  );
  toolbar.append(
    el("label", { className: "checkbox-inline" }, improvedToggle, "只看比原药更好的方案"),
    sortSelect,
  );

  const tableHost = el("div", { className: "table-scroll" });
  container.append(toolbar, tableHost);

  function draw() {
    let rows = analogs.slice();
    if (filterState.improvedOnly) {
      rows = rows.filter((a) => (a.dqed ?? 0) > 0);
    }
    if (filterState.sortBy === "qed_desc") {
      rows.sort((a, b) => (b.QED ?? b.qed ?? 0) - (a.QED ?? a.qed ?? 0));
    } else if (filterState.sortBy === "dqed_desc") {
      rows.sort((a, b) => (b.dqed ?? -9) - (a.dqed ?? -9));
    } else if (filterState.sortBy === "sim_desc") {
      rows.sort((a, b) => (b.sim ?? b.similarity ?? 0) - (a.sim ?? a.similarity ?? 0));
    } else if (filterState.sortBy === "logp_asc") {
      rows.sort((a, b) => (a.logP ?? 999) - (b.logP ?? 999));
    }

    const tbody = el("tbody");
    if (!rows.length) {
      tbody.append(
        el("tr", {}, el("td", { colSpan: 7, textContent: "当前筛选条件下无匹配改良方案。" })),
      );
    } else {
      for (const a of rows) {
        const qedVal = a.QED ?? a.qed;
        const normalized = {
          ...a,
          name: `${a.id}（${a.label || a.transform || "改良方案"}）`,
          QED: qedVal,
          kind: "改良类似物",
        };
        const key = moleculeKey(normalized);
        const checkbox = el("input", {
          type: "checkbox",
          checked: compareMap.has(key),
          dataset: { compareKey: key },
          "aria-label": `对比 ${a.id}`,
          onChange: () => onToggleCompare(normalized),
        });
        const idBtn = el("button", {
          type: "button",
          className: "row-link-btn",
          textContent: a.id,
          onClick: () => onInspect(normalized),
        });
        const dqedClass = (a.dqed ?? 0) > 0 ? "delta-pos" : (a.dqed ?? 0) < 0 ? "delta-neg" : "";
        const score = qedToScore(qedVal);
        const simPct = `${Math.round((a.sim ?? a.similarity ?? 0) * 100)}%`;

        tbody.append(
          el(
            "tr",
            {},
            el("td", {}, checkbox),
            el("td", {}, idBtn),
            el("td", { textContent: a.label || a.transform || "—" }),
            el(
              "td",
              { title: `QED ${qedVal}（变化 ${formatDelta(a.dqed, 3)}）` },
              el("strong", { textContent: score != null ? `${score}分` : "—" }),
              " ",
              el("span", {
                className: dqedClass,
                textContent: a.dqed != null ? `(${a.dqed > 0 ? "+" : ""}${(a.dqed * 100).toFixed(1)})` : "",
              }),
            ),
            el("td", { textContent: simPct, title: `Tanimoto 相似度 ${(a.sim ?? a.similarity ?? 0).toFixed(2)}` }),
            el("td", { textContent: a.MW ?? "—" }),
            el(
              "td",
              { textContent: a.logP != null ? `${a.logP} (${formatDelta(a.dlogP, 2)})` : "—" },
            ),
          ),
        );
      }
    }

    const table = el(
      "table",
      { className: "data-table" },
      el(
        "thead",
        {},
        el(
          "tr",
          {},
          el("th", { textContent: "对比" }),
          el("th", { textContent: "编号" }),
          el("th", { textContent: "做了什么改动" }),
          thWithTip("像药评分 (变化)", "QED", "QED"),
          thWithTip("保留原结构", "相似度", "sim"),
          thWithTip("分子量", "MW", "MW"),
          thWithTip("油水性 (变化)", "logP", "logP"),
        ),
      ),
      tbody,
    );
    tableHost.replaceChildren(table);
  }

  improvedToggle.addEventListener("change", () => {
    filterState.improvedOnly = improvedToggle.checked;
    draw();
  });
  sortSelect.addEventListener("change", () => {
    filterState.sortBy = sortSelect.value;
    draw();
  });
  draw();
}

export function renderCompareTray(container, compareMap, { onRemove }) {
  container.replaceChildren();
  const items = Array.from(compareMap.values());
  if (!items.length) return;

  const bestQed = Math.max(...items.map((i) => Number(i.QED ?? i.qed ?? -1)));
  const minMw = Math.min(...items.map((i) => Number(i.MW ?? 999999)));

  const grid = el("div", { className: "compare-grid" });
  for (const item of items) {
    const key = moleculeKey(item);
    const qed = item.QED ?? item.qed;
    const score = qedToScore(qed);
    const img = el("img", {
      src: molImgUrl(item),
      alt: `${item.name} 二维结构`,
      loading: "lazy",
    });
    const metrics = el(
      "div",
      { className: "metric-list" },
      el(
        "div",
        { className: `metric-row ${Number(qed) === bestQed && items.length > 1 ? "best" : ""}`, title: METRIC_TIPS.QED },
        el("span", { textContent: "像药评分 (QED)" }),
        el("span", {
          textContent:
            score != null
              ? item.dqed != null
                ? `${score}分 (${item.dqed > 0 ? "+" : ""}${(item.dqed * 100).toFixed(1)})`
                : `${score}分 (${qed})`
              : "—",
        }),
      ),
      el(
        "div",
        { className: `metric-row ${Number(item.MW) === minMw && items.length > 1 ? "best" : ""}`, title: METRIC_TIPS.MW },
        el("span", { textContent: "分子量 (MW)" }),
        el("span", { textContent: item.MW != null ? `${item.MW}` : "—" }),
      ),
      el(
        "div",
        { className: "metric-row", title: METRIC_TIPS.logP },
        el("span", { textContent: "油水性 (logP)" }),
        el("span", { textContent: item.logP != null ? `${item.logP}` : "—" }),
      ),
      el(
        "div",
        { className: "metric-row", title: METRIC_TIPS.TPSA },
        el("span", { textContent: "极性面积 (TPSA)" }),
        el("span", { textContent: item.TPSA != null ? `${item.TPSA}` : "—" }),
      ),
      el(
        "div",
        { className: "metric-row", title: METRIC_TIPS.HBD },
        el("span", { textContent: "氢键（供/受）" }),
        el("span", {
          textContent:
            item.HBD != null && item.HBA != null ? `${item.HBD} / ${item.HBA}` : "—",
        }),
      ),
      el(
        "div",
        { className: "metric-row", title: METRIC_TIPS.Lipinski },
        el("span", { textContent: "适合口服" }),
        el("span", { textContent: item.lipinski_pass ? "通过" : "偏难" }),
      ),
    );

    const copyBtn = el("button", {
      type: "button",
      className: "secondary small",
      textContent: "复制结构编码",
      onClick: (event) => copyText(item.smiles || "", event.currentTarget),
    });

    const card = el(
      "div",
      { className: "compare-card" },
      el(
        "div",
        { className: "compare-card-top" },
        el("strong", { textContent: item.name }),
        el("button", {
          type: "button",
          className: "danger-ghost small",
          textContent: "移除",
          onClick: () => onRemove(key),
        }),
      ),
      img,
      metrics,
      item.smiles ? copyBtn : null,
    );
    grid.append(card);
  }
  container.append(grid);
}

export function openMoleculeModal(dialog, titleEl, bodyEl, item) {
  titleEl.textContent = item.name || item.id || "分子详情";
  bodyEl.replaceChildren();

  const img = el("img", {
    src: molImgUrl(item),
    alt: `${item.name || "分子"} 二维结构`,
    style: "width:100%;max-height:220px;object-fit:contain;background:#fff;border:1px solid var(--line);border-radius:8px;",
  });

  const qedVal = item.QED ?? item.qed;
  const normalized = { ...item, QED: qedVal };
  const plainText = summarizeSingleMolecule(normalized);

  const stats = el(
    "div",
    { className: "stats-strip", style: "margin-top:12px;" },
    qedVal != null
      ? el("span", { className: "stat-chip", title: METRIC_TIPS.QED }, "像药评分", el("strong", { textContent: `${qedToScore(qedVal)} 分 (QED ${qedVal})` }))
      : null,
    item.MW != null
      ? el("span", { className: "stat-chip", title: METRIC_TIPS.MW }, "分子量 MW", el("strong", { textContent: `${item.MW}${item.MW <= 500 ? " · 合规" : " · 偏大"}` }))
      : null,
    item.logP != null
      ? el("span", { className: "stat-chip", title: METRIC_TIPS.logP }, "油水性 logP", el("strong", { textContent: item.logP }))
      : null,
    item.TPSA != null
      ? el("span", { className: "stat-chip", title: METRIC_TIPS.TPSA }, "极性面积 TPSA", el("strong", { textContent: item.TPSA }))
      : null,
    item.HBD != null && item.HBA != null
      ? el("span", { className: "stat-chip", title: METRIC_TIPS.HBD }, "氢键 供/受", el("strong", { textContent: `${item.HBD} / ${item.HBA}` }))
      : null,
  );

  bodyEl.append(img);
  if (plainText) {
    bodyEl.append(
      el(
        "div",
        { className: "plain-summary", style: "margin-top:12px;margin-bottom:0;" },
        el("strong", { textContent: "通俗解读" }),
        el("span", { textContent: plainText }),
      ),
    );
  }
  bodyEl.append(stats);
  if (item.smiles) {
    bodyEl.append(
      el("div", { className: "modal-label", textContent: "分子结构编码（SMILES，用于科研软件识别）" }),
      el("div", { className: "modal-smiles", textContent: item.smiles }),
      el("button", {
        type: "button",
        className: "secondary small",
        textContent: "复制结构编码",
        onClick: (event) => copyText(item.smiles, event.currentTarget),
      }),
    );
  }

  if (typeof dialog.showModal === "function") {
    dialog.showModal();
  } else {
    dialog.setAttribute("open", "");
  }
}
