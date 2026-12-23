/* End-to-end real-browser regression for DrugAgent v0.6: node tests/browser_smoke.cjs */
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const base = process.env.DRUGAGENT_WEB || "http://127.0.0.1:8077";
const artifacts = process.env.DRUGAGENT_SCREENSHOTS;

const sseEvents = [
  { type: "start", run_id: "smoke_run_01", topic: "EGFR 抑制剂", candidates: ["gefitinib", "erlotinib"] },
  { type: "progress", stage: "literature", status: "running" },
  { type: "tool_call", stage: "literature", tool: "search_pubmed", args: { query: "EGFR inhibitors" } },
  { type: "delta", stage: "literature", delta: "## 证据综述\n正在汇总 " },
  {
    type: "stage",
    stage: "literature",
    status: "done",
    text: "## 证据综述\nEGFR 相关知识 [PMID:123](https://pubmed.ncbi.nlm.nih.gov/123/)",
    search_query: "EGFR inhibitors",
    retrieval_mode: "bm25",
  },
  { type: "progress", stage: "molecules", status: "running" },
  {
    type: "stage",
    stage: "molecules",
    status: "done",
    text: "gefitinib 与 erlotinib 均通过 Lipinski 五规则与 Veber 初筛。",
    molecules: [
      {
        name: "gefitinib",
        smiles: "COc1cc2ncnc(Nc3ccc(F)c(Cl)c3)c2cc1OCCCN1CCOCC1",
        MW: 446.91,
        logP: 4.28,
        TPSA: 68.74,
        HBD: 1,
        HBA: 7,
        QED: 0.518,
        lipinski_violations: 0,
        lipinski_pass: true,
        veber_pass: true,
      },
      {
        name: "erlotinib",
        smiles: "COCCOc1cc2ncnc(Nc3cccc(C#C)c3)c2cc1OCCOC",
        MW: 393.44,
        logP: 3.41,
        TPSA: 74.73,
        HBD: 1,
        HBA: 7,
        QED: 0.493,
        lipinski_violations: 0,
        lipinski_pass: true,
        veber_pass: true,
      },
    ],
  },
  { type: "progress", stage: "optimization", status: "running" },
  {
    type: "stage",
    stage: "optimization",
    status: "done",
    text: "规则式优化共生成 55 个类似物，48 个通过初筛。",
    parent: "gefitinib",
    stats: { transforms: 15, generated: 55, filtered: 48, improved: 12, best_dqed: 0.082 },
    analogs: [
      {
        id: "A1",
        label: "芳环-H → F",
        transform: "芳环-H → F",
        smiles: "CCO",
        MW: 464.9,
        logP: 4.42,
        dlogP: 0.14,
        TPSA: 68.74,
        HBD: 1,
        HBA: 7,
        QED: 0.6,
        qed: 0.6,
        dqed: 0.082,
        sim: 0.82,
        similarity: 0.82,
        lipinski_pass: true,
      },
    ],
  },
  { type: "progress", stage: "report", status: "running" },
  {
    type: "stage",
    stage: "report",
    status: "done",
    text: "## 综合评审\n计算结果需进一步对接与活性验证。",
    refs: "## 参考文献\n1. [PMID:123] EGFR study",
  },
  { type: "done", run_id: "smoke_run_01", elapsed: 1.4, report_path: "report_browser.md" },
];

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE || undefined,
    headless: true,
    args: ["--no-sandbox"],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1050 } });
    const errors = [];
    page.on("pageerror", (e) => errors.push(e.message));

    await page.goto(base, { waitUntil: "networkidle" });
    await page.waitForFunction(() =>
      document.querySelector("#health-label").textContent.includes("模型待配置"),
    );
    assert.equal(await page.locator("#go").isDisabled(), true);

    // Open 30-second plain-language glossary
    await page.locator("#toggle-glossary").click();
    assert.equal(await page.locator("#glossary-panel").isVisible(), true);
    await page.locator("#close-glossary").click();
    assert.equal(await page.locator("#glossary-panel").isVisible(), false);

    // One-click keyless interactive demo walkthrough (real RDKit)
    await page.locator("#run-demo").click();
    await page.waitForFunction(() =>
      document.querySelector("#status").textContent.includes("演示加载完成"),
    );
    assert.equal(await page.locator(".pill.done").count(), 4);
    assert.ok((await page.locator(".plain-summary").count()) >= 2);
    await page.locator("#exit-replay").click();

    // Offline local knowledge search
    await page.locator("#search-button").click();
    await page.waitForSelector(".search-hit");
    assert.ok((await page.locator(".search-hit").count()) > 0);

    // Offline molecule inspector (RDKit + analogs without API key)
    await page.locator("#inspect-btn").click();
    await page.waitForSelector(".inspect-result-grid");
    assert.ok((await page.locator(".inspect-result-grid .data-table tbody tr").count()) > 0);

    // Desktop no horizontal overflow
    assert.equal(
      await page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
      false,
    );
    await page.evaluate(() => window.scrollTo(0, 0));
    if (artifacts) {
      await page.screenshot({ path: `${artifacts}/workspace-desktop.png`, fullPage: true });
    }

    // Mobile no horizontal overflow
    await page.setViewportSize({ width: 390, height: 844 });
    assert.equal(
      await page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
      false,
    );
    assert.ok(await page.locator("#go").isVisible());
    if (artifacts) {
      await page.screenshot({ path: `${artifacts}/workspace-mobile.png`, fullPage: true });
    }
    await page.setViewportSize({ width: 1440, height: 1050 });

    // Mock configured provider & streaming POST /api/runs SSE
    await page.route("**/api/health", (route) =>
      route.fulfill({
        json: {
          status: "ok",
          version: "0.6.0",
          analysis_configured: true,
          history_count: 1,
          providers: [{ name: "glm", model: "test-provider", configured: true }],
        },
      }),
    );
    await page.route("**/api/runs", (route) => {
      if (route.request().method() === "POST") {
        return route.fulfill({
          contentType: "text/event-stream",
          body: sseEvents.map((e) => "data: " + JSON.stringify(e) + "\n\n").join(""),
        });
      }
      return route.continue();
    });

    await page.reload({ waitUntil: "networkidle" });
    await page.waitForFunction(() => !document.querySelector("#go").disabled);
    await page.locator("#go").click();
    await page.waitForFunction(() =>
      document.querySelector("#status").textContent.includes("分析完成"),
    );

    assert.equal(await page.locator(".pill.done").count(), 4);
    assert.equal(
      await page.locator("#download-report").getAttribute("href"),
      "/api/reports/report_browser.md",
    );
    assert.equal(await page.locator("#mol-grid img").count(), 2);
    assert.equal(await page.locator("#opt-grid img").count(), 1);

    // Interactive side-by-side comparison tray
    await page.locator("#mol-interactive tbody input[type='checkbox']").first().check();
    await page.locator("#opt-interactive tbody input[type='checkbox']").first().check();
    assert.equal(await page.locator("#compare-panel").isVisible(), true);
    assert.equal(await page.locator(".compare-card").count(), 2);

    // Verify real RDKit PNG decoding
    await page.waitForFunction(() =>
      [...document.querySelectorAll(".molecule-grid img")].every(
        (img) => img.complete && img.naturalWidth > 0,
      ),
    );

    // Verify Markdown XSS sanitization
    const sanitized = await page.evaluate(async () => {
      const { renderMarkdown } = await import("/static/ui.js");
      const root = renderMarkdown(
        '<script>window.__unsafe=1</script><img src=x onerror="window.__unsafe=1"><a href="javascript:alert(1)" onclick="alert(1)">bad</a><svg onload="alert(1)"></svg>\n\n**safe text**',
      );
      document.body.append(root);
      return {
        script: root.querySelectorAll("script,img,svg,[onclick]").length,
        badLink: root.querySelector("a")?.getAttribute("href"),
        bold: root.querySelector("strong")?.textContent,
        executed: Boolean(window.__unsafe),
      };
    });
    assert.equal(sanitized.script, 0);
    assert.equal(sanitized.badLink, null);
    assert.equal(sanitized.bold, "safe text");
    assert.equal(sanitized.executed, false);

    // Verify error recovery
    await page.unroute("**/api/runs");
    await page.route("**/api/runs", (route) => {
      if (route.request().method() === "POST") {
        return route.fulfill({
          contentType: "text/event-stream",
          body: 'data: {"type":"progress","stage":"literature"}\n\ndata: {"type":"error","message":"测试：服务暂不可用"}\n\n',
        });
      }
      return route.continue();
    });
    await page.locator("#go").click();
    await page.waitForFunction(() =>
      document.querySelector("#status").textContent.includes("测试：服务暂不可用"),
    );
    assert.equal(await page.locator("#p-lit").textContent(), "未完成");
    assert.equal(await page.locator("#go").isDisabled(), false);
    assert.equal(await page.locator("#download-report").isVisible(), false);
    assert.deepEqual(errors, []);

    console.log(
      "PASS browser v0.6: offline search & inspector, desktop/mobile responsive, streaming SSE, interactive compare tray, images, sanitization, error recovery",
    );
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
