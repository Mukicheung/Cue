/* Cue 本地定制扩展（完全独立模块）：批量导入磁力 + 夸克分享检索与转存。
 * 不修改 Cue 原生 app.js 的任何函数/状态，使用原生 CSS 类渲染自有面板。
 * 由设置中的两个总开关控制，默认开启。
 */
(() => {
  if (window.__cueExtFeaturesLoaded) return;
  window.__cueExtFeaturesLoaded = true;

  const S = {
    cfg: {
      batch_import_enabled: true,
      quark_enabled: true,
      quark: { has_cookie: false, save_root: "/Cue影音", auto_save: false, bg_match: true },
    },
    draftRoot: null,
    batchShowResult: null,
    qcTab: "search",
    qcKw: "",
    qcResults: null,
    qcLoading: false,
    qcShowInvalid: false,
    qcError: "",
    qcMagsOpen: false,
    watch: { items: [], loading: false, loaded: false, save_root: "/Cue影音" },
    drawerQuarkOpen: false,
    nativeDrawerHtml: "",
    drawerQuery: "",
    drawerData: null,
    drawerLoading: false,
    drawerError: "",
    drawerShowInvalid: false,
    savedUrls: new Set(),
  };

  function esc(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  let csrfToken = "";
  async function fetchCsrfToken() {
    try {
      const r = await fetch("/api/cue/state", { headers: { Accept: "application/json" }, credentials: "same-origin" });
      if (r.ok) {
        const d = await r.json();
        if (d && d.csrf_token) csrfToken = String(d.csrf_token);
      }
    } catch {}
    return csrfToken;
  }

  async function apiFetch(path, body, retried = false) {
    const isMutating = body !== undefined;
    const init = {
      method: isMutating ? "POST" : "GET",
      headers: { Accept: "application/json", "X-Cue-Request": "1" },
      credentials: "same-origin",
    };
    if (isMutating && csrfToken) init.headers["X-Cue-Csrf"] = csrfToken;
    if (isMutating) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    const res = await fetch(path, init);
    if (isMutating && res.status === 403 && !retried) {
      await fetchCsrfToken();
      if (csrfToken) return apiFetch(path, body, true);
    }
    const text = await res.text();
    let obj = null;
    try { obj = text ? JSON.parse(text) : null; } catch { obj = null; }
    if (!res.ok) {
      const msg = (obj && (obj.detail || obj.message || obj.error)) || `请求失败（HTTP ${res.status}）`;
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return obj;
  }

  let toastTimer = null;
  let toastFadeTimer = null;
  function toast(msg) {
    let clean = String(msg || "").replace(/https?:\/\/[^\s]+/g, "").replace(/\s+/g, " ").trim();
    if (clean.length > 110) clean = clean.slice(0, 110).trimEnd() + "…";
    if (!clean) clean = "操作已完成";

    // 挂载到当前最上层打开的模态 <dialog> 内部，确保在浏览器 top layer 不被弹窗遮挡
    const openDialogs = Array.from(document.querySelectorAll("dialog[open]")).filter((d) => !d.hasAttribute("popover"));
    const host = openDialogs.length ? openDialogs[openDialogs.length - 1] : document.body;

    let t = document.getElementById("cue-ext-toast");
    if (!t) {
      t = document.createElement("div");
      t.id = "cue-ext-toast";
    }
    host.appendChild(t);

    const isErr = /失败|错误|超时|未登录|未授权|无效|请先|尚未/.test(clean);
    t.style.cssText =
      "position:fixed;left:50%;bottom:32px;transform:translateX(-50%);z-index:2147483647;" +
      "max-width:86vw;padding:12px 18px;border-radius:12px;color:#fff;font-size:14px;line-height:1.5;" +
      "box-shadow:0 12px 36px rgba(0,0,0,.45);pointer-events:none;font-weight:600;transition:opacity .3s;" +
      (isErr
        ? "background:rgba(92,26,26,.97);border:1px solid rgba(255,110,110,.6);"
        : "background:rgba(18,58,38,.97);border:1px solid rgba(80,220,150,.6);");
    t.textContent = clean;
    t.hidden = false;
    t.style.opacity = "0";
    void t.offsetWidth;
    t.style.opacity = "1";
    if (toastTimer) clearTimeout(toastTimer);
    if (toastFadeTimer) clearTimeout(toastFadeTimer);
    toastTimer = setTimeout(() => {
      if (!t || !t.isConnected) return;
      t.style.opacity = "0";
      toastFadeTimer = setTimeout(() => { if (t) t.hidden = true; }, 320);
    }, 6000);
  }

  async function copyText(text) {
    if (!text) return false;
    if (navigator.clipboard?.writeText) {
      try { await navigator.clipboard.writeText(text); return true; } catch {}
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch {}
    ta.remove();
    return ok;
  }

  function shareUrlWithPwd(url, pwd) {
    if (!url) return "";
    return pwd && !url.includes("pwd=") ? `${url}?pwd=${encodeURIComponent(pwd)}` : url;
  }

  function renderShareCards(containerEl, items, opts) {
    const showInvalid = !!opts.showInvalid;
    const totalInvalid = items.filter((x) => x.validity === "invalid").length;
    const list = showInvalid ? items : items.filter((x) => x.validity !== "invalid");
    const scopeAttr = `data-scope="${esc(opts.scope)}"`;
    const toolbar = `
      <div class="btn-row" style="justify-content:space-between;flex-wrap:wrap;margin-bottom:10px;">
        <span class="help">${opts.hasCookie ? "账号已连接，可直接一键转存" : "未连接账号：可点「打开链接」保存，或去设置一键授权后转存"}</span>
        <div class="btn-row">
          <button type="button" class="ghost btn-sm" data-ext-action="quark-toggle-invalid" ${scopeAttr}>${showInvalid ? "隐藏已失效" : `显示已失效${totalInvalid ? ` (${totalInvalid})` : ""}`}</button>
          <button type="button" class="ghost btn-sm" data-ext-action="open-settings">授权 / 转存设置</button>
        </div>
      </div>`;
    if (!list.length) {
      containerEl.innerHTML = `${toolbar}<div class="empty-row"><span>没有可用夸克分享${totalInvalid ? `（${totalInvalid} 条已失效已折叠）` : ""}，换个短词或英文原名试试。</span></div>`;
      return;
    }
    const rows = list.map((it) => {
      const tags = (it.tags || []).slice(0, 6).map((t) => {
        const gold = ["4K", "8K", "原盘", "REMUX"].includes(t);
        return `<span class="badge ${gold ? "gold" : "blue"}">${esc(t)}</span>`;
      });
      const vBadge = it.validity === "valid"
        ? `<span class="badge ok">有效</span>`
        : `<span class="badge">未确认</span>`;
      const pwdBadge = it.password ? `<span class="badge">提取码 ${esc(it.password)}</span>` : "";
      const isSaved = S.savedUrls.has(it.url);
      return `
        <li class="row-item">
          <div class="row-main">
            <div class="row-title">${esc(it.title)}</div>
            <div class="row-sub">${isSaved ? `<span class="badge ok">已转存</span>` : ""}${vBadge}${tags.join("")}${pwdBadge}${it.datetime ? `<span class="num">${esc(String(it.datetime).slice(0, 10))}</span>` : ""}</div>
          </div>
          <div class="row-actions">
            <button type="button" class="primary btn-sm" data-ext-action="quark-save" data-url="${esc(it.url)}" data-pwd="${esc(it.password || "")}">${isSaved ? "再次转存" : "一键转存"}</button>
            <button type="button" class="text-link" data-ext-action="quark-open" data-url="${esc(it.url)}" data-pwd="${esc(it.password || "")}">打开链接 ›</button>
          </div>
        </li>`;
    }).join("");
    containerEl.innerHTML = `${toolbar}<div class="help" style="margin-bottom:8px;">可用 ${list.length} 条${totalInvalid && !showInvalid ? `（已折叠 ${totalInvalid} 条失效）` : ""} · 默认转存目录：${esc(opts.saveRoot || "/Cue影音")}</div><ul class="row-list">${rows}</ul>`;
  }

  /* ---------------- 自有弹窗容器（独立于 Cue #dialog） ---------------- */
  function createOwnDialog(id, title) {
    const d = document.createElement("dialog");
    d.id = id;
    d.setAttribute("aria-labelledby", `${id}-title`);
    d.innerHTML = `
      <div class="dialog-head">
        <h2 class="dialog-title" id="${id}-title">${esc(title)}</h2>
        <button type="button" class="icon-close" data-ext-action="close-own-dialog" data-target="${esc(id)}" aria-label="关闭">×</button>
      </div>
      <div class="dialog-body" id="${id}-body"></div>`;
    d.addEventListener("click", (e) => {
      if (e.target === d) d.close();
    });
    document.body.appendChild(d);
    return d;
  }

  const batchDialog = createOwnDialog("cue-ext-batch-dialog", "批量导入磁力");
  const quarkDialog = createOwnDialog("cue-ext-quark-dialog", "夸克分享与转存");

  function openOwnDialog(d) {
    if (!d.open) d.showModal();
  }

  /* ---------------- 批量导入面板 ---------------- */
  function renderBatchBody() {
    const el = document.getElementById("cue-ext-batch-dialog-body");
    el.innerHTML = `
      <section class="setting-group" style="padding-top:4px;">
        <p class="help">独立扩展功能 · 直接粘贴磁力文本（自动识别、按哈希去重，单次最多 500 条）。<br />自定义片名可逐行写 <code>片名 | magnet:?xt=...</code></p>
        <div class="stack">
          <input id="ext-batch-title" class="input" type="text" maxlength="200" placeholder="可选：给本批磁力统一指定片名（留空自动从链接提取）" />
          <textarea id="ext-batch-text" class="input" rows="8" style="width:100%;resize:vertical;line-height:1.5;font-family:monospace;" placeholder="magnet:?xt=urn:btih:...&#10;magnet:?xt=urn:btih:..."></textarea>
          <div class="btn-row">
            <button type="button" class="primary btn-sm" data-ext-action="run-batch">开始批量导入</button>
            <button type="button" class="ghost btn-sm" data-ext-action="batch-paste">读取剪贴板</button>
          </div>
        </div>
        <div id="ext-batch-result" style="margin-top:12px;"></div>
      </section>`;
    if (S.batchShowResult) {
      document.getElementById("ext-batch-result").innerHTML = S.batchShowResult;
    }
  }

  async function runBatchImport() {
    const text = (document.getElementById("ext-batch-text")?.value || "").trim();
    const title = (document.getElementById("ext-batch-title")?.value || "").trim();
    if (!text) { toast("请先粘贴磁力链接"); return; }
    const box = document.getElementById("ext-batch-result");
    if (box) box.innerHTML = `<div class="help">正在批量导入…</div>`;
    try {
      const res = await apiFetch("/api/import/batch", { text, title });
      const oks = (res.results || []).filter((r) => r.ok);
      const fails = (res.results || []).filter((r) => !r.ok);
      const html = `
        <div class="sub-block">
          <p class="help" style="font-weight:600;">识别 ${res.total} 条：成功 ${res.success}，失败 ${res.failed}。</p>
          ${oks.slice(0, 8).map((r) => `<div class="help">✓ ${esc(r.parsed_title || r.title)}</div>`).join("")}
          ${oks.length > 8 ? `<div class="help">…其余 ${oks.length - 8} 条也已导入</div>` : ""}
          ${fails.length ? `<p class="help error">失败明细：</p>` + fails.map((f) => `<div class="help error">✗ ${esc(f.title)} — ${esc(f.message)}</div>`).join("") : ""}
        </div>`;
      S.batchShowResult = html;
      if (box) box.innerHTML = html;
      if (res.failed === 0) {
        const ta = document.getElementById("ext-batch-text");
        if (ta) ta.value = "";
      }
      toast(`批量导入完成：成功 ${res.success} 条`);
    } catch (err) {
      if (box) box.innerHTML = `<div class="help error">${esc(err.message)}</div>`;
      toast(err.message);
    }
  }

  /* ---------------- 夸克中心面板（搜片 + 片单匹配） ---------------- */
  async function loadQcSearch(kw) {
    const q = (kw || S.qcKw || "").trim();
    if (!q) { toast("请输入片名"); return; }
    S.qcKw = q;
    S.qcLoading = true;
    S.qcResults = null;
    S.qcError = "";
    renderQcBody();
    try {
      const res = await apiFetch(`/api/quark/search?q=${encodeURIComponent(q)}`);
      if (S.qcKw !== q) return;
      S.qcLoading = false;
      S.qcResults = res;
      if (res && res.ok === false) S.qcError = res.error || "检索失败";
      renderQcBody();
    } catch (err) {
      S.qcLoading = false;
      S.qcError = err.message;
      renderQcBody();
    }
  }

  function renderMagnetsExtra(magnets) {
    if (!magnets || !magnets.length) return "";
    const inner = S.qcMagsOpen
      ? `<ul class="row-list" style="margin-top:8px;">${magnets.slice(0, 40).map((m) => `
          <li class="row-item">
            <div class="row-main">
              <div class="row-title">${esc(m.title)}</div>
            </div>
            <div class="row-actions">
              <button type="button" class="ghost btn-sm" data-ext-action="copy-magnet-ext" data-magnet="${esc(m.magnet)}">复制磁力</button>
            </div>
          </li>`).join("")}</ul>`
      : "";
    return `
      <div class="sub-block" style="margin-top:14px;">
        <button type="button" class="text-link" data-ext-action="toggle-qc-mags">${S.qcMagsOpen ? "收起" : "展开"}顺带聚合到的 ${magnets.length} 条额外磁力（独立存放，未混入原生磁力结果）</button>
        ${inner}
      </div>`;
  }

  function renderQcBody() {
    const body = document.getElementById("cue-ext-quark-dialog-body");
    if (!body) return;
    const tabs = `
      <div class="btn-row" style="margin-bottom:12px;">
        <div class="segmented compact">
          <button type="button" class="${S.qcTab === "search" ? "active" : ""}" data-ext-action="qc-tab" data-tab="search">夸克搜片</button>
          <button type="button" class="${S.qcTab === "watch" ? "active" : ""}" data-ext-action="qc-tab" data-tab="watch">片单夸克匹配</button>
        </div>
      </div>`;

    if (S.qcTab === "search") {
      body.innerHTML = `${tabs}
        <section class="setting-group" style="padding-top:0;">
          <div class="input-row" style="display:flex;gap:8px;margin-bottom:12px;">
            <input id="ext-qc-kw" class="input" type="text" maxlength="100" placeholder="输入片名，直接搜索全网夸克分享…" value="${esc(S.qcKw)}" style="flex:1;" />
            <button type="button" class="primary btn-sm" data-ext-action="qc-run-search">搜索夸克</button>
          </div>
          <div id="ext-qc-results"></div>
          <div id="ext-qc-mags"></div>
        </section>`;
      const kwInp = document.getElementById("ext-qc-kw");
      if (kwInp) {
        kwInp.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            loadQcSearch(kwInp.value);
          }
        });
      }
      const box = document.getElementById("ext-qc-results");
      if (S.qcLoading) {
        box.innerHTML = `<div class="empty-row">正在聚合检索夸克分享并检测有效性（约 5~10 秒）…</div>`;
      } else if (S.qcError) {
        box.innerHTML = `<div class="empty-row"><span class="error">${esc(S.qcError)}</span><button type="button" class="ghost btn-sm" data-ext-action="qc-run-search">重试</button></div>`;
      } else if (S.qcResults) {
        renderShareCards(box, S.qcResults.items || [], {
          scope: "qc",
          showInvalid: S.qcShowInvalid,
          hasCookie: S.qcResults.has_cookie,
          saveRoot: S.qcResults.save_root,
        });
        document.getElementById("ext-qc-mags").innerHTML = renderMagnetsExtra(S.qcResults.magnets);
      } else {
        box.innerHTML = `<div class="empty-row">输入片名搜索夸克网盘公开分享，与上方原生磁力检索互不影响。</div>`;
      }
      return;
    }

    // watch tab
    body.innerHTML = `${tabs}
      <section class="setting-group" style="padding-top:0;">
        <div class="btn-row" style="justify-content:space-between;flex-wrap:wrap;margin-bottom:10px;">
          <span class="help">这里只展示片单的夸克匹配视图，原生片单状态保持原样。匹配后点「转存」即存入你的夸克。</span>
          <div class="btn-row">
            <button type="button" class="ghost btn-sm" data-ext-action="refresh-watch">刷新</button>
            <button type="button" class="primary btn-sm" data-ext-action="match-now-watch">立即匹配片单</button>
          </div>
        </div>
        <div id="ext-qc-watch-list"></div>
      </section>`;
    renderWatchList();
  }

  function renderWatchList() {
    const box = document.getElementById("ext-qc-watch-list");
    if (!box) return;
    const w = S.watch;
    if (w.loading) {
      box.innerHTML = `<div class="empty-row">正在读取片单与匹配结果…</div>`;
      return;
    }
    if (!w.items.length) {
      box.innerHTML = `<div class="empty-row">片单暂无条目。</div>`;
      return;
    }
    const nativeLabel = (st) => st === "ready_magnet" ? "原生磁力已出" : st === "waiting" ? "自动追更中" : st;
    box.innerHTML = `<ul class="row-list">${w.items.map((it) => {
      const bBadges = it.saved_at
        ? `<span class="badge ok">已转存到夸克</span>`
        : it.url
          ? `<span class="badge ok">已匹配夸克</span>`
          : `<span class="badge blue">未匹配到夸克</span>`;
      const subInfo = `<span class="num">原状态：${esc(nativeLabel(it.status))}</span>`;
      const actions = it.url
        ? `<button type="button" class="primary btn-sm" data-ext-action="quark-save" data-url="${esc(it.url)}" data-pwd="${esc(it.password || "")}" data-wid="${esc(it.wid)}">${it.saved_at ? "再次转存" : "转存到夸克"}</button>
           <button type="button" class="text-link" data-ext-action="quark-open" data-url="${esc(it.url)}" data-pwd="${esc(it.password || "")}">打开链接 ›</button>
           <button type="button" class="text-link muted" data-ext-action="qc-search-title" data-title="${esc(it.title)}">换源</button>`
        : `<button type="button" class="ghost btn-sm" data-ext-action="qc-search-title" data-title="${esc(it.title)}">手动搜夸克</button>`;
      return `
        <li class="row-item">
          <div class="row-main">
            <div class="row-title">${esc(it.title)}</div>
            <div class="row-sub">${bBadges}${subInfo}${it.year ? `<span class="num">${esc(it.year)}</span>` : ""}</div>
            ${it.share_title ? `<div class="help" style="margin-top:4px;">夸克：${esc(it.share_title)}</div>` : ""}
          </div>
          <div class="row-actions">${actions}</div>
        </li>`;
    }).join("")}</ul>`;
  }

  async function loadWatchList() {
    S.watch.loading = true;
    if (S.qcTab === "watch") renderWatchList();
    try {
      const res = await apiFetch("/api/quark/watch-matches");
      S.watch = { items: res.items || [], loading: false, loaded: true, save_root: res.save_root || "/Cue影音" };
    } catch (err) {
      S.watch.loading = false;
      toast(err.message);
    }
    if (S.qcTab === "watch") renderWatchList();
  }

  async function saveQuarkShare(btn) {
    const url = btn.dataset.url || "";
    const password = btn.getAttribute("data-pwd") || "";
    const wid = btn.dataset.wid || "";
    btn.disabled = true;
    btn.textContent = "转存中…";
    let doneOk = false;
    try {
      const res = await apiFetch("/api/quark/save", { url, password, wid });
      doneOk = true;
      S.savedUrls.add(url);
      const msg = res.message || `已转存到你的夸克「${res.folder || "默认目录"}」`;
      toast(msg);
      if (wid) {
        const row = S.watch.items.find((x) => x.wid === wid);
        if (row) row.saved_at = Date.now() / 1000;
        renderWatchList();
      } else {
        // 原地给当前卡片加「已转存」标记，不打断滚动位置
        const li = btn.closest("li.row-item");
        const sub = li ? li.querySelector(".row-sub") : null;
        if (sub && !sub.querySelector('[data-ext-saved-badge="1"]')) {
          const b = document.createElement("span");
          b.className = "badge ok";
          b.setAttribute("data-ext-saved-badge", "1");
          b.textContent = "已转存";
          sub.appendChild(b);
        }
      }
    } catch (err) {
      toast(err.message);
    } finally {
      if (btn.isConnected) {
        btn.disabled = false;
        btn.textContent = doneOk ? "再次转存" : "一键转存";
      }
    }
  }

  /* ---------------- 顶栏按钮（独立于原生按钮） ---------------- */
  function syncTopbarButtons() {
    const actions = document.querySelector(".topbar-actions");
    if (!actions) return;
    const settingsBtn = document.getElementById("open-settings");
    let bBatch = document.getElementById("ext-btn-batch");
    let bQuark = document.getElementById("ext-btn-quark");
    if (!bBatch) {
      bBatch = document.createElement("button");
      bBatch.type = "button";
      bBatch.id = "ext-btn-batch";
      bBatch.className = "top-link";
      bBatch.textContent = "批量导入";
      bBatch.setAttribute("data-ext-action", "open-batch");
      actions.insertBefore(bBatch, settingsBtn || null);
    }
    if (!bQuark) {
      bQuark = document.createElement("button");
      bQuark.type = "button";
      bQuark.id = "ext-btn-quark";
      bQuark.className = "top-link";
      bQuark.textContent = "夸克搜片";
      bQuark.setAttribute("data-ext-action", "open-quark");
      actions.insertBefore(bQuark, settingsBtn || null);
    }
    bBatch.hidden = !S.cfg.batch_import_enabled;
    bQuark.hidden = !S.cfg.quark_enabled;
  }

  /* ---------------- 设置顶部「扩展功能」开关区块（DOM 注入，不改原生设置代码） ---------------- */
  function oauthBoxHtml(st) {
    if (!st || st.status === "idle") return "";
    if (st.status === "pending") {
      return `<div class="help" style="margin-top:8px;color:#6cf;">
        ⏳ ${esc(st.msg || "正在等待授权…")}
        <div class="btn-row" style="margin-top:6px;">
          <button type="button" class="ghost btn-sm" data-ext-action="q-oauth-open">若浏览器未弹出，点这里打开授权页</button>
          <button type="button" class="text-link muted" data-ext-action="q-oauth-cancel">取消</button>
        </div>
      </div>`;
    }
    if (st.status === "success") {
      return `<div class="help" style="margin-top:8px;">✓ ${esc(st.msg || "授权成功")}</div>`;
    }
    if (st.status === "error") {
      return `<div class="help" style="margin-top:8px;"><div>${esc(st.msg || "")}</div><div class="btn-row" style="margin-top:6px;"><button type="button" class="ghost btn-sm" data-ext-action="q-oauth-start">重新生成授权链接</button></div></div>`;
    }
    return `<div class="help" style="margin-top:8px;">${esc(st.msg || "")}</div>`;
  }

  let oauthTimer = null;
  function stopOauthPolling() {
    if (oauthTimer) { clearInterval(oauthTimer); oauthTimer = null; }
  }

  async function pollOauthOnce() {
    try {
      const st = await apiFetch("/api/quark/oauth/status");
      const prev = window.__cueExtOauthPrev || (S._oauthLast || "");
      S._oauthLast = st.status;
      S.oauthState = st;
      const box = document.getElementById("ext-oauth-box");
      if (box) box.innerHTML = oauthBoxHtml(st);
      if (st.status !== "pending") {
        stopOauthPolling();
        if (st.status === "success" && prev === "pending") {
          toast(st.msg || "夸克账号授权成功");
        } else if (st.status === "error" && prev === "pending") {
          toast(st.msg || "授权未完成");
        }
        S.cfg = await apiFetch("/api/ext/config");
        syncTopbarButtons();
        const cur = document.getElementById("cue-ext-settings-block");
        const active = document.activeElement;
        const typing = cur && active && cur.contains(active) && active.tagName === "INPUT";
        if (cur && cur.isConnected && !typing) cur.replaceWith(buildExtSettingsBlock());
      } else {
        window.__cueExtOauthPrev = "pending";
      }
    } catch {}
  }

  function startOauthPolling() {
    stopOauthPolling();
    window.__cueExtOauthPrev = "pending";
    S._oauthLast = "pending";
    pollOauthOnce();
    oauthTimer = setInterval(pollOauthOnce, 1800);
  }

  function buildExtSettingsBlock() {
    const sec = document.createElement("section");
    sec.className = "setting-group";
    sec.id = "cue-ext-settings-block";
    sec.setAttribute("data-ext-root", "1");
    sec.style.borderTop = "1px solid rgba(255,255,255,.12)";
    const q = S.cfg.quark;
    const rootVal = S.draftRoot !== null ? S.draftRoot : q.save_root;
    const off = q.official || {};
    const linked = Boolean(off.authorized);
    const oauthBoxInit = oauthBoxHtml(S.oauthState);
    const qSub = S.cfg.quark_enabled
      ? `<div class="sub-block" style="margin-top:10px;">
          <h4>夸克账号与一键转存（官方接口）</h4>
          <div class="sub-block" style="margin-bottom:10px;padding:10px;border-radius:10px;background:rgba(255,255,255,.04);">
            ${linked
              ? `<p class="help" style="margin-top:0;"><span class="badge ok">已授权连接</span> ${esc(off.nickname || off.msg || "夸克账号")} · 官方授权 token 自动刷新</p>`
              : `<p class="help" style="margin-top:0;">尚未连接夸克账号。点下方按钮走夸克官方授权，全程不用复制 Cookie。</p>`}
            <div class="btn-row">
              <button type="button" class="primary btn-sm" data-ext-action="q-oauth-start">${linked ? "重新授权 / 切换账号" : "连接夸克账号（一键授权）"}</button>
              ${linked ? `<button type="button" class="ghost btn-sm" data-ext-action="q-oauth-unbind">解除本机授权</button>` : ""}
            </div>
            <div id="ext-oauth-box">${oauthBoxInit}</div>
          </div>

          <div class="stack">
            <input id="ext-cfg-root" class="input" type="text" maxlength="200" value="${esc(rootVal)}" placeholder="转存保存目录，默认 /Cue影音" />
            <label class="help" style="display:flex;align-items:center;gap:8px;cursor:pointer;"><input type="checkbox" data-ext-change="q-bg-match" ${q.bg_match ? "checked" : ""} /> 后台自动为片单匹配夸克资源（结果在「夸克搜片 → 片单夸克匹配」查看）</label>
            <label class="help" style="display:flex;align-items:center;gap:8px;cursor:pointer;"><input type="checkbox" data-ext-change="q-auto-save" ${q.auto_save ? "checked" : ""} /> 匹配到后自动转存到夸克（需先完成上方授权）</label>
            <div class="btn-row">
              <button type="button" class="ghost btn-sm" data-ext-action="save-q-cfg">保存目录与开关</button>
            </div>

            <details class="help" style="margin-top:6px;">
              <summary style="cursor:pointer;">备用方式：手动粘贴授权码（授权页未自动完成跳转时用）</summary>
              <div class="stack" style="margin-top:8px;">
                <input id="ext-q-code" class="input" type="text" autocomplete="off" placeholder="粘贴授权页面上显示的授权码（code 值）" />
                <div class="btn-row">
                  <button type="button" class="ghost btn-sm" data-ext-action="q-code-submit">使用授权码登录</button>
                  <button type="button" class="text-link muted" data-ext-action="q-oauth-open">重新打开授权链接</button>
                </div>
              </div>
            </details>

            <details class="help" style="margin-top:6px;">
              <summary style="cursor:pointer;">高级备用：手动 Cookie（普通用户无需使用）</summary>
              <div class="stack" style="margin-top:8px;">
                <input id="ext-cfg-cookie" class="input" type="password" autocomplete="off" placeholder="${q.has_cookie ? "已保存过 Cookie（不回显），粘贴新 Cookie 可覆盖" : "粘贴 pan.quark.cn 完整 Cookie"}" />
                <div class="btn-row">
                  <button type="button" class="ghost btn-sm" data-ext-action="clear-q-cookie">清除已存 Cookie</button>
                  <button type="button" class="text-link muted" data-ext-action="help-cookie">Cookie 获取说明</button>
                </div>
              </div>
            </details>
          </div>
        </div>`
      : "";
    sec.innerHTML = `
      <div class="setting-head"><h3 class="setting-title">扩展功能（本地定制）</h3></div>
      <div class="sub-block" style="margin-top:6px;">
        <label class="help" style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;font-size:14px;">
          <input type="checkbox" data-ext-change="toggle-batch" ${S.cfg.batch_import_enabled ? "checked" : ""} style="margin-top:3px;" />
          <span><strong>启用「批量导入磁力」扩展</strong><br /><span class="muted">开启后显示顶栏「批量导入」入口及批量接口；关闭即隐藏并停用，不影响原生单条导入。</span></span>
        </label>
      </div>
      <div class="sub-block" style="margin-top:10px;">
        <label class="help" style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;font-size:14px;">
          <input type="checkbox" data-ext-change="toggle-quark" ${S.cfg.quark_enabled ? "checked" : ""} style="margin-top:3px;" />
          <span><strong>启用「夸克分享检索与一键转存」扩展</strong><br /><span class="muted">开启后提供顶栏「夸克搜片」、搜索抽屉「夸克分享」标签及片单夸克匹配；关闭即全部停用并移除，原生搜索与片单完全不受干扰。</span></span>
        </label>
        ${qSub}
      </div>`;
    return sec;
  }

  function syncSettingsBlock() {
    const dlg = document.getElementById("dialog-content");
    if (!dlg || !dlg.querySelector(".advanced-drawer")) {
      stopOauthPolling();
      return;
    }
    const body = dlg.querySelector(".dialog-body");
    if (!body) return;
    const cur = document.getElementById("cue-ext-settings-block");
    if (cur && cur.parentElement === body) return;
    if (cur) cur.remove();
    body.appendChild(buildExtSettingsBlock());
    apiFetch("/api/quark/oauth/status").then((st) => {
      S.oauthState = st;
      const box = document.getElementById("ext-oauth-box");
      if (box) box.innerHTML = oauthBoxHtml(st);
      if (st.status === "pending") startOauthPolling();
    }).catch(() => {});
    // 每次打开设置时以服务端最新配置为准（避免多端修改或缓存造成开关状态不一致）
    apiFetch("/api/ext/config").then((cfg) => {
      S.cfg = cfg;
      syncTopbarButtons();
      syncDrawerExtension();
      const c = document.getElementById("cue-ext-settings-block");
      const active = document.activeElement;
      const typing = c && active && c.contains(active) && (active.tagName === "INPUT" || active.tagName === "TEXTAREA");
      if (c && c.isConnected && !typing) c.replaceWith(buildExtSettingsBlock());
    }).catch(() => {});
  }

  async function refreshCfg() {
    try {
      const cfg = await apiFetch("/api/ext/config");
      S.cfg = cfg;
      syncTopbarButtons();
      syncDrawerExtension();
    } catch (err) {
      console.warn("[cue-ext] 读取扩展配置失败", err);
    }
  }

  /* ---------------- 原生搜索抽屉：仅注入切换标签，不混入原生列表数据 ---------------- */
  function extractNativeQuery(content) {
    const inp = document.getElementById("search-input");
    if (inp && inp.value.trim()) return inp.value.trim();
    const t = content.querySelector(".drawer-title");
    const m = t ? t.textContent.match(/“([^”]+)”/) : null;
    return m ? m[1] : "";
  }

  function restoreNativeDrawer() {
    const content = document.getElementById("drawer-content");
    if (content && S.nativeDrawerHtml) {
      content.innerHTML = S.nativeDrawerHtml;
    }
    S.drawerQuarkOpen = false;
    S.nativeDrawerHtml = "";
  }

  function renderDrawerQuarkShell(q) {
    const content = document.getElementById("drawer-content");
    if (!content) return;
    content.innerHTML = `
      <div data-ext-drawer-root="quark">
        <div class="drawer-head">
          <div class="drawer-head-left">
            <h2 class="drawer-title" id="drawer-title">“${esc(q)}” 的夸克分享</h2>
            <span class="drawer-sub">独立扩展视图 · 原生磁力列表保持不变</span>
          </div>
          <div class="drawer-head-right" style="display:flex;gap:6px;flex-wrap:wrap;">
            <div class="segmented compact">
              <button type="button" data-ext-action="drawer-tab" data-tab="native">磁力片源</button>
              <button type="button" class="active" data-ext-action="drawer-tab" data-tab="quark">夸克分享</button>
            </div>
          </div>
          <button type="button" class="icon-close" data-ext-action="close-native-drawer" aria-label="关闭">×</button>
        </div>
        <div class="drawer-body" id="ext-drawer-quark-body"></div>
      </div>`;
  }

  function renderDrawerQuarkBody() {
    const box = document.getElementById("ext-drawer-quark-body");
    if (!box) return;
    if (S.drawerLoading) {
      box.innerHTML = `<div class="empty-row">正在聚合检索夸克分享并检测有效性（约 5~10 秒）…</div>`;
      return;
    }
    if (S.drawerError) {
      box.innerHTML = `<div class="empty-row"><span>${esc(S.drawerError)}</span><button type="button" class="ghost btn-sm" data-ext-action="drawer-quark-retry">重试</button></div>`;
      return;
    }
    if (S.drawerData) {
      renderShareCards(box, S.drawerData.items || [], {
        scope: "drawer",
        showInvalid: S.drawerShowInvalid,
        hasCookie: S.drawerData.has_cookie,
        saveRoot: S.drawerData.save_root,
      });
    }
  }

  async function openDrawerQuarkTab() {
    const content = document.getElementById("drawer-content");
    if (!content) return;
    const q = extractNativeQuery(content);
    if (!S.drawerQuarkOpen) {
      const clone = content.cloneNode(true);
      clone.querySelectorAll("[data-ext-tabbar]").forEach((n) => n.remove());
      S.nativeDrawerHtml = clone.innerHTML;
    }
    S.drawerQuarkOpen = true;
    S.drawerQuery = q;
    S.drawerLoading = true;
    S.drawerData = null;
    S.drawerError = "";
    renderDrawerQuarkShell(q);
    renderDrawerQuarkBody();
    try {
      const res = await apiFetch(`/api/quark/search?q=${encodeURIComponent(q)}`);
      if (!S.drawerQuarkOpen || S.drawerQuery !== q) return;
      S.drawerLoading = false;
      S.drawerData = res;
      if (res && res.ok === false) S.drawerError = res.error || "检索失败";
      renderDrawerQuarkBody();
    } catch (err) {
      if (!S.drawerQuarkOpen) return;
      S.drawerLoading = false;
      S.drawerError = err.message;
      renderDrawerQuarkBody();
    }
  }

  function syncDrawerExtension() {
    const content = document.getElementById("drawer-content");
    if (!content) return;
    if (!S.cfg.quark_enabled) {
      if (S.drawerQuarkOpen) restoreNativeDrawer();
      content.querySelectorAll("[data-ext-tabbar]").forEach((n) => n.remove());
      return;
    }
    if (S.drawerQuarkOpen) {
      // 若原生代码重写了抽屉（例如用户重新搜索），自动退出夸克视图回到原生
      if (!content.querySelector('[data-ext-drawer-root="quark"]')) {
        S.drawerQuarkOpen = false;
        S.nativeDrawerHtml = "";
      } else {
        return;
      }
    }
    const backdrop = document.getElementById("drawer-backdrop");
    if (backdrop && backdrop.hidden) {
      content.querySelectorAll("[data-ext-tabbar]").forEach((n) => n.remove());
      return;
    }
    // 仅识别原生「搜索结果」抽屉（含画质筛选按钮）
    const filterSeg = content.querySelector('.segmented[aria-label="画质筛选"]');
    if (!filterSeg || filterSeg.querySelector("[data-ext-tabbar]")) return;
    if (content.querySelector("[data-ext-tabbar]")) return;
    const headRight = filterSeg.parentElement;
    if (!headRight) return;
    headRight.style.display = "flex";
    headRight.style.gap = "6px";
    headRight.style.flexWrap = "wrap";
    const tab = document.createElement("div");
    tab.className = "segmented compact";
    tab.setAttribute("data-ext-tabbar", "1");
    tab.innerHTML = `
      <button type="button" class="active" data-ext-action="drawer-tab" data-tab="native">磁力片源</button>
      <button type="button" data-ext-action="drawer-tab" data-tab="quark">夸克分享</button>`;
    headRight.insertBefore(tab, headRight.firstChild);
  }

  /* ---------------- 设置项输入草稿保存（防止 Cue 原生重绘冲掉未保存内容） ---------------- */
  const qDrafts = { cookie: "", autoSave: null, bgMatch: null };

  /* ---------------- 统一事件分发（capture 阶段拦截 data-ext-*，不进入原生事件链） ---------------- */
  document.addEventListener("click", async (e) => {
    const el = e.target.closest("[data-ext-action]");
    if (!el) return;
    e.preventDefault();
    e.stopPropagation();
    const act = el.dataset.extAction;

    try {
      if (act === "close-own-dialog") {
        document.getElementById(el.dataset.target)?.close();
      } else if (act === "open-batch") {
        S.batchShowResult = "";
        renderBatchBody();
        openOwnDialog(batchDialog);
      } else if (act === "open-quark") {
        renderQcBody();
        openOwnDialog(quarkDialog);
      } else if (act === "run-batch") {
        await runBatchImport();
      } else if (act === "batch-paste") {
        try {
          const t = await navigator.clipboard.readText();
          const ta = document.getElementById("ext-batch-text");
          if (ta && t) ta.value = ta.value.trim() ? `${ta.value.trim()}\n${t}` : t;
          if (!t) toast("剪贴板为空");
        } catch {
          toast("浏览器限制读取剪贴板，请直接 ⌘V 粘贴");
        }
      } else if (act === "qc-tab") {
        S.qcTab = el.dataset.tab === "watch" ? "watch" : "search";
        renderQcBody();
        if (S.qcTab === "watch") await loadWatchList();
      } else if (act === "qc-run-search") {
        const kw = document.getElementById("ext-qc-kw")?.value || "";
        await loadQcSearch(kw);
      } else if (act === "qc-search-title") {
        S.qcTab = "search";
        renderQcBody();
        await loadQcSearch(el.dataset.title || "");
      } else if (act === "quark-toggle-invalid") {
        const scope = el.dataset.scope;
        if (scope === "drawer") {
          S.drawerShowInvalid = !S.drawerShowInvalid;
          renderDrawerQuarkBody();
        } else {
          S.qcShowInvalid = !S.qcShowInvalid;
          const box = document.getElementById("ext-qc-results");
          if (box && S.qcResults) {
            renderShareCards(box, S.qcResults.items || [], {
              scope: "qc", showInvalid: S.qcShowInvalid, hasCookie: S.qcResults.has_cookie, saveRoot: S.qcResults.save_root,
            });
          }
        }
      } else if (act === "quark-open") {
        const full = shareUrlWithPwd(el.dataset.url, el.dataset.pwd);
        if (full) window.open(full, "_blank", "noopener");
      } else if (act === "quark-save") {
        await saveQuarkShare(el);
      } else if (act === "copy-magnet-ext") {
        const ok = await copyText(el.dataset.magnet || "");
        toast(ok ? "已复制磁力链接" : "复制失败，请手动复制");
      } else if (act === "toggle-qc-mags") {
        S.qcMagsOpen = !S.qcMagsOpen;
        if (S.qcResults) document.getElementById("ext-qc-mags").innerHTML = renderMagnetsExtra(S.qcResults.magnets);
      } else if (act === "refresh-watch") {
        await loadWatchList();
      } else if (act === "match-now-watch" || act === "match-now") {
        await apiFetch("/api/quark/match-now", {});
        toast("已开始后台匹配片单夸克资源，稍后自动更新状态");
        setTimeout(fetchWlMatches, 6000);
        setTimeout(fetchWlMatches, 15000);
        setTimeout(fetchWlMatches, 30000);
        if (act === "match-now-watch") {
          setTimeout(() => { if (S.qcTab === "watch") loadWatchList(); }, 12000);
        }
      } else if (act === "drawer-tab") {
        if (el.dataset.tab === "quark") {
          await openDrawerQuarkTab();
        } else {
          restoreNativeDrawer();
        }
      } else if (act === "close-native-drawer") {
        const wrap = document.getElementById("drawer-backdrop") || document.body;
        const tmp = document.createElement("button");
        tmp.type = "button";
        tmp.setAttribute("data-action", "close-drawer");
        tmp.style.display = "none";
        wrap.appendChild(tmp);
        tmp.click();
        tmp.remove();
        S.drawerQuarkOpen = false;
      } else if (act === "open-settings") {
        // 触发原生设置按钮（关闭自有弹窗与抽屉交给原生逻辑）
        const ob = document.getElementById("open-settings");
        if (quarkDialog.open) quarkDialog.close();
        if (ob) ob.click();
        setTimeout(() => {
          document.getElementById("cue-ext-settings-block")?.scrollIntoView({ behavior: "smooth", block: "start" });
        }, 250);
      } else if (act === "q-oauth-start") {
        S.oauthState = await apiFetch("/api/quark/oauth/start", {});
        const box = document.getElementById("ext-oauth-box");
        if (box) box.innerHTML = oauthBoxHtml(S.oauthState);
        startOauthPolling();
        toast("已在浏览器打开夸克官方授权页，请点击「允许」完成授权");
      } else if (act === "q-oauth-open") {
        let u = S.oauthState?.url || "";
        if (!u) {
          S.oauthState = await apiFetch("/api/quark/oauth/status");
          u = S.oauthState?.url || "";
        }
        if (u) window.open(u, "_blank", "noopener");
        else toast("授权链接尚未生成，请先点「连接夸克账号（一键授权）」");
      } else if (act === "q-oauth-cancel") {
        stopOauthPolling();
        S.oauthState = await apiFetch("/api/quark/oauth/cancel", {});
        const box = document.getElementById("ext-oauth-box");
        if (box) box.innerHTML = oauthBoxHtml(S.oauthState);
      } else if (act === "q-code-submit") {
        const code = (document.getElementById("ext-q-code")?.value || "").trim();
        if (!code) { toast("请先粘贴授权码"); return; }
        el.disabled = true;
        try {
          const res = await apiFetch("/api/quark/oauth/code", { code });
          toast(res.msg || "授权登录成功");
          S.cfg = await apiFetch("/api/ext/config");
          const cur = document.getElementById("cue-ext-settings-block");
          if (cur) cur.replaceWith(buildExtSettingsBlock());
        } catch (err) {
          toast(err.message);
        } finally {
          if (el.isConnected) el.disabled = false;
        }
      } else if (act === "q-oauth-unbind") {
        await apiFetch("/api/quark/oauth/unbind", {});
        S.oauthState = null;
        S.cfg = await apiFetch("/api/ext/config");
        toast("已清除本机授权凭证");
        const cur = document.getElementById("cue-ext-settings-block");
        if (cur) cur.replaceWith(buildExtSettingsBlock());
      } else if (act === "save-q-cfg") {
        const cookie = (document.getElementById("ext-cfg-cookie")?.value || "").trim();
        const rootVal = (document.getElementById("ext-cfg-root")?.value || "").trim();
        el.disabled = true;
        try {
          const cfg = await apiFetch("/api/ext/config", {
            cookie,
            save_root: rootVal,
            auto_save: qDrafts.autoSave !== null ? qDrafts.autoSave : S.cfg.quark.auto_save,
            bg_match: qDrafts.bgMatch !== null ? qDrafts.bgMatch : S.cfg.quark.bg_match,
          });
          S.cfg = cfg;
          S.draftRoot = null;
          qDrafts.cookie = ""; qDrafts.autoSave = null; qDrafts.bgMatch = null;
          toast(cookie ? "Cookie 校验通过并已加密保存" : "夸克配置已保存");
          syncTopbarButtons();
          const cur = document.getElementById("cue-ext-settings-block");
          if (cur) cur.replaceWith(buildExtSettingsBlock());
        } catch (err) {
          toast(err.message);
        } finally {
          if (el.isConnected) el.disabled = false;
        }
      } else if (act === "clear-q-cookie") {
        const cfg = await apiFetch("/api/ext/config", { clear_cookie: true });
        S.cfg = cfg;
        toast("已清除夸克 Cookie");
        const cur = document.getElementById("cue-ext-settings-block");
        if (cur) cur.replaceWith(buildExtSettingsBlock());
      } else if (act === "help-cookie") {
        window.alert("获取夸克 Cookie：\n\n1. Chrome/Edge 打开 https://pan.quark.cn 并登录\n2. 按 F12（Mac 可按 ⌥⌘I）→「网络 / Network」\n3. 点一下网盘里的文件夹，点左侧任意请求\n4. 「标头 / Headers」→「请求标头」里复制 Cookie 整行值\n\nCookie 仅加密保存在你这台 Mac 上，请勿发给他人。");
      }
    } catch (err) {
      toast(err.message || "操作失败");
    }
  }, true);

  document.addEventListener("change", async (e) => {
    const el = e.target.closest("[data-ext-change]");
    if (!el) return;
    e.stopPropagation();
    const kind = el.dataset.extChange;
    try {
      if (kind === "toggle-batch") {
        S.cfg = await apiFetch("/api/ext/config", { batch_import_enabled: el.checked });
        syncTopbarButtons();
        toast(el.checked ? "批量导入扩展已开启" : "批量导入扩展已关闭");
        if (batchDialog.open && !el.checked) batchDialog.close();
        const cur = document.getElementById("cue-ext-settings-block");
        if (cur) cur.replaceWith(buildExtSettingsBlock());
      } else if (kind === "toggle-quark") {
        S.cfg = await apiFetch("/api/ext/config", { quark_enabled: el.checked });
        syncTopbarButtons();
        syncDrawerExtension();
        if (el.checked) await fetchWlMatches();
        else applyWlLabels();
        if (quarkDialog.open && !el.checked) quarkDialog.close();
        toast(el.checked ? "夸克扩展已开启" : "夸克扩展已关闭（原生功能完全恢复原样）");
        const cur = document.getElementById("cue-ext-settings-block");
        if (cur) cur.replaceWith(buildExtSettingsBlock());
      } else if (kind === "q-auto-save") {
        qDrafts.autoSave = el.checked;
      } else if (kind === "q-bg-match") {
        qDrafts.bgMatch = el.checked;
      }
    } catch (err) {
      toast(err.message || "切换失败");
      el.checked = !el.checked;
    }
  }, true);

  document.addEventListener("input", (e) => {
    if (e.target && e.target.id === "ext-cfg-root") {
      S.draftRoot = e.target.value;
    }
  }, true);

  /* ---------------- 片单状态文字的独立显示层联动（不改原生表数据/按钮，受夸克开关控制） ---------------- */
  let wlByWid = null;
  let wlFetching = false;

  async function fetchWlMatches() {
    if (!S.cfg.quark_enabled || wlFetching) return;
    wlFetching = true;
    try {
      const res = await apiFetch("/api/quark/watch-matches");
      wlByWid = new Map((res.items || []).map((x) => [x.wid, x]));
      applyWlLabels();
    } catch {
      wlByWid = null;
    } finally {
      wlFetching = false;
    }
  }

  function patchTextOnce(el, newText, extraClass) {
    if (!el) return;
    if (el.dataset.extPatched !== "1") {
      el.dataset.extPatched = "1";
      el.dataset.extOrig = el.textContent || "";
      el.dataset.extOrigCls = el.className || "";
    }
    if (el.textContent !== newText) el.textContent = newText;
    if (extraClass && el.className !== extraClass) el.className = extraClass;
  }

  function restorePatchedLabels() {
    document.querySelectorAll('[data-ext-patched="1"]').forEach((el) => {
      if (el.dataset.extOrig !== undefined && el.textContent !== el.dataset.extOrig) {
        el.textContent = el.dataset.extOrig;
      }
      if (el.dataset.extOrigCls !== undefined && el.className !== el.dataset.extOrigCls) {
        el.className = el.dataset.extOrigCls;
      }
      delete el.dataset.extPatched;
      delete el.dataset.extOrig;
      delete el.dataset.extOrigCls;
    });
  }

  function applyWlLabels() {
    if (!S.cfg.quark_enabled) {
      restorePatchedLabels();
      return;
    }
    if (!wlByWid || !wlByWid.size) return;

    // 1) 首页海报卡（仅处理原生「自动追更中」状态文字，不动卡片结构与点击）
    document.querySelectorAll('.cf-card[data-key^="wl-"]').forEach((card) => {
      const wid = String(card.dataset.key || "").slice(3);
      const m = wlByWid.get(wid);
      const span = card.querySelector(".cf-meta-span");
      if (!span) return;
      if (!m || !m.url || m.validity === "invalid") {
        // 无夸克匹配且曾被我们改过则还原
        if (span.dataset.extPatched === "1") restoreOne(span);
        return;
      }
      const label = m.saved_at ? "已转存到夸克" : "已找到夸克资源";
      const isPatched = span.dataset.extPatched === "1";
      const cur = span.textContent || "";
      if (!isPatched && !cur.includes("自动追更中")) return; // 原生已是其它明确状态则不覆盖
      const prefix = isPatched ? (span.dataset.extPrefix || "") : cur.slice(0, cur.indexOf("自动追更中"));
      if (!isPatched) span.dataset.extPrefix = prefix;
      patchTextOnce(span, `${prefix}${label}`);
    });

    // 2) 「我的片单」原生列表行（仅改第一个状态徽章文字，不增删按钮）
    document.querySelectorAll("li.row-item").forEach((li) => {
      const dismiss = li.querySelector('[data-action="watchlist-dismiss"]');
      if (!dismiss || !dismiss.dataset.wid) return;
      const m = wlByWid.get(dismiss.dataset.wid);
      const badge = li.querySelector(".row-sub .badge");
      if (!badge) return;
      if (!m || !m.url || m.validity === "invalid") {
        if (badge.dataset.extPatched === "1") restoreOne(badge);
        return;
      }
      const label = m.saved_at ? "已转存到夸克" : "已找到夸克资源";
      if (badge.dataset.extPatched !== "1" && badge.textContent.trim() !== "自动追更中") return;
      patchTextOnce(badge, label, "badge ok");
    });
  }

  function restoreOne(el) {
    if (el.dataset.extOrig !== undefined) el.textContent = el.dataset.extOrig;
    if (el.dataset.extOrigCls !== undefined) el.className = el.dataset.extOrigCls;
    delete el.dataset.extPatched;
    delete el.dataset.extOrig;
    delete el.dataset.extOrigCls;
    delete el.dataset.extPrefix;
  }

  /* ---------------- 观察原生 DOM 重绘，保持独立入口同步（不覆盖原生内容） ---------------- */
  const mainObserver = new MutationObserver(() => {
    syncTopbarButtons();
    syncSettingsBlock();
    syncDrawerExtension();
    applyWlLabels();
  });
  mainObserver.observe(document.body, { childList: true, subtree: true });

  // 初始化：读取开关配置，并定时同步独立匹配结果
  fetchCsrfToken().then(() => refreshCfg()).then(() => fetchWlMatches());
  setInterval(fetchWlMatches, 20000);
  // 顶栏夸克入口或片单标签可见时立即补拉一次
  document.getElementById("dock-wrap")?.addEventListener("click", (e) => {
    if (e.target.closest("#tab-mine")) setTimeout(fetchWlMatches, 150);
  }, true);
})();
