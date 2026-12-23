// Interactive molecule & analog tables, side-by-side comparison tray, and structure modal.
import { copyText, el, formatDelta, molImgUrl } from "./ui.js";

export function moleculeKey(item) {
  return item.smiles || `name:${(item.name || item.id || "").toLowerCase()}`;
}

export function renderCandidateExplorer(container, molecules, { compareMap, onToggleCompare, onInspect }) {
  container.replaceChildren();
  if (!Array.isArray(molecules) || !molecules.length) return;

  const filterState = { query: "", lipinskiOnly: false, sortBy: "default" };
  const toolbar = el("div", { className: "table-toolbar" });
  const searchInput = el("input", {
    type: "search",
    placeholder: "筛选分子名…",
    "aria-label": "筛选候选分子",
  });
  const lipinskiToggle = el("input", { type: "checkbox" });
  const sortSelect = el(
    "select",
    { "aria-label": "排序方式" },
    el("option", { value: "default", textContent: "默认顺序" }),
    el("option", { value: "qed_desc", textContent: "QED 从高到低" }),
    el("option", { value: "mw_asc", textContent: "MW 从低到高" }),
    el("option", { value: "logp_asc", textContent: "logP 从低到高" }),
    el("option", { value: "tpsa_asc", textContent: "TPSA 从低到高" }),
  );

  toolbar.append(
    searchInput,
    el("label", { className: "checkbox-inline" }, lipinskiToggle, "仅 Lipinski 通过"),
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
        el("tr", {}, el("td", { colSpan: 10, textContent: "当前筛选条件下无匹配候选分子。" })),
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
              el("td", { colSpan: 8, textContent: `获取失败：${row.error}` }),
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
        const lipBadge = el("span", {
          className: `badge ${row.lipinski_pass ? "pass" : "fail"}`,
          textContent: row.lipinski_pass ? "通过" : `违例(${row.lipinski_violations ?? 1})`,
        });
        const veberBadge = el("span", {
          className: `badge ${row.veber_pass !== false ? "pass" : "fail"}`,
          textContent: row.veber_pass !== false ? "通过" : "超限",
        });

        tbody.append(
          el(
            "tr",
            {},
            el("td", {}, checkbox),
            el("td", {}, nameBtn),
            el("td", { textContent: row.MW ?? "—" }),
            el("td", { textContent: row.logP ?? "—" }),
            el("td", { textContent: row.TPSA ?? "—" }),
            el("td", { textContent: row.HBD ?? "—" }),
            el("td", { textContent: row.HBA ?? "—" }),
            el("td", {}, el("strong", { textContent: row.QED ?? "—" })),
            el("td", {}, lipBadge),
            el("td", {}, veberBadge),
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
          el("th", { textContent: "分子" }),
          el("th", { textContent: "MW" }),
          el("th", { textContent: "logP" }),
          el("th", { textContent: "TPSA" }),
          el("th", { textContent: "HBD" }),
          el("th", { textContent: "HBA" }),
          el("th", { textContent: "QED" }),
          el("th", { textContent: "Lipinski" }),
          el("th", { textContent: "Veber" }),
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

export function renderAnalogExplorer(container, payload, { compareMap, onToggleCompare, onInspect }) {
  container.replaceChildren();
  const analogs = payload?.analogs || [];
  const stats = payload?.stats;
  if (!analogs.length && !stats) return;

  if (stats) {
    const strip = el(
      "div",
      { className: "stats-strip" },
      payload.parent
        ? el("span", { className: "stat-chip" }, "母体", el("strong", { textContent: payload.parent }))
        : null,
      el("span", { className: "stat-chip" }, "生成", el("strong", { textContent: `${stats.generated} 个` })),
      el("span", { className: "stat-chip" }, "通过初筛", el("strong", { textContent: `${stats.filtered} 个` })),
      el("span", { className: "stat-chip" }, "QED 提升", el("strong", { textContent: `${stats.improved} 个` })),
      el(
        "span",
        { className: "stat-chip" },
        "最高 ΔQED",
        el("strong", { textContent: formatDelta(stats.best_dqed, 3) }),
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
    el("option", { value: "qed_desc", textContent: "QED 从高到低" }),
    el("option", { value: "dqed_desc", textContent: "ΔQED 从高到低" }),
    el("option", { value: "sim_desc", textContent: "相似度从高到低" }),
    el("option", { value: "logp_asc", textContent: "logP 从低到高" }),
  );
  toolbar.append(
    el("label", { className: "checkbox-inline" }, improvedToggle, "仅看 QED 提升 (ΔQED > 0)"),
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
        el("tr", {}, el("td", { colSpan: 7, textContent: "当前筛选条件下无匹配类似物。" })),
      );
    } else {
      for (const a of rows) {
        const normalized = {
          ...a,
          name: `${a.id} (${a.label || a.transform || "类似物"})`,
          QED: a.QED ?? a.qed,
          kind: "优化类似物",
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

        tbody.append(
          el(
            "tr",
            {},
            el("td", {}, checkbox),
            el("td", {}, idBtn),
            el("td", { textContent: a.label || a.transform || "—" }),
            el("td", { textContent: (a.sim ?? a.similarity ?? 0).toFixed(2) }),
            el("td", { textContent: a.MW ?? "—" }),
            el(
              "td",
              { textContent: a.logP != null ? `${a.logP} (${formatDelta(a.dlogP, 2)})` : "—" },
            ),
            el(
              "td",
              {},
              el("strong", { textContent: a.QED ?? a.qed ?? "—" }),
              " ",
              el("span", { className: dqedClass, textContent: `(${formatDelta(a.dqed, 3)})` }),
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
          el("th", { textContent: "#" }),
          el("th", { textContent: "结构修饰" }),
          el("th", { textContent: "相似度" }),
          el("th", { textContent: "MW" }),
          el("th", { textContent: "logP (Δ)" }),
          el("th", { textContent: "QED (Δ)" }),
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
        { className: `metric-row ${Number(qed) === bestQed && items.length > 1 ? "best" : ""}` },
        el("span", { textContent: "QED" }),
        el("span", {
          textContent:
            item.dqed != null ? `${qed} (${formatDelta(item.dqed, 3)})` : String(qed ?? "—"),
        }),
      ),
      el(
        "div",
        { className: `metric-row ${Number(item.MW) === minMw && items.length > 1 ? "best" : ""}` },
        el("span", { textContent: "MW" }),
        el("span", { textContent: item.MW != null ? `${item.MW}` : "—" }),
      ),
      el(
        "div",
        { className: "metric-row" },
        el("span", { textContent: "logP" }),
        el("span", { textContent: item.logP != null ? `${item.logP}` : "—" }),
      ),
      el(
        "div",
        { className: "metric-row" },
        el("span", { textContent: "TPSA" }),
        el("span", { textContent: item.TPSA != null ? `${item.TPSA}` : "—" }),
      ),
      el(
        "div",
        { className: "metric-row" },
        el("span", { textContent: "HBD / HBA" }),
        el("span", {
          textContent:
            item.HBD != null && item.HBA != null ? `${item.HBD} / ${item.HBA}` : "—",
        }),
      ),
      el(
        "div",
        { className: "metric-row" },
        el("span", { textContent: "Lipinski" }),
        el("span", { textContent: item.lipinski_pass ? "通过" : "未通过" }),
      ),
    );

    const copyBtn = el("button", {
      type: "button",
      className: "secondary small",
      textContent: "复制 SMILES",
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

  const stats = el(
    "div",
    { className: "stats-strip", style: "margin-top:12px;" },
    item.MW != null ? el("span", { className: "stat-chip" }, "MW", el("strong", { textContent: item.MW })) : null,
    item.logP != null ? el("span", { className: "stat-chip" }, "logP", el("strong", { textContent: item.logP })) : null,
    item.TPSA != null ? el("span", { className: "stat-chip" }, "TPSA", el("strong", { textContent: item.TPSA })) : null,
    item.QED != null || item.qed != null
      ? el("span", { className: "stat-chip" }, "QED", el("strong", { textContent: item.QED ?? item.qed }))
      : null,
    item.HBD != null ? el("span", { className: "stat-chip" }, "HBD", el("strong", { textContent: item.HBD })) : null,
    item.HBA != null ? el("span", { className: "stat-chip" }, "HBA", el("strong", { textContent: item.HBA })) : null,
  );

  bodyEl.append(img, stats);
  if (item.smiles) {
    bodyEl.append(
      el("div", { className: "modal-smiles", textContent: item.smiles }),
      el("button", {
        type: "button",
        className: "secondary small",
        textContent: "复制 SMILES",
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
