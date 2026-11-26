/* Service 入口排查页控制器（无框架，原生 JS）。
 *
 * 排查会话状态以“状态令牌”形式保存在本文件的 state 变量中，随每个 API
 * 请求整体回传；页面刷新后需要重新校验快照。视图完全由服务端引擎返回的
 * view 对象渲染。
 */
(() => {
  "use strict";

  let state = null;
  let view = null;

  const $ = (id) => document.getElementById(id);
  const nodesCard = $("nodes-card");
  const manifestCard = $("manifest-card");
  const watchCard = $("watch-card");
  const viewSection = $("view-section");
  const globalError = $("global-error");

  function showError(message) {
    globalError.textContent = message;
    globalError.hidden = false;
    globalError.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function clearError() {
    globalError.hidden = true;
    globalError.textContent = "";
  }

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
    ));
  }

  async function api(path, body) {
    clearError();
    let response;
    try {
      response = await fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (networkError) {
      throw new Error("无法连接服务，请确认演练台已启动");
    }
    let payload;
    try {
      payload = await response.json();
    } catch (parseError) {
      throw new Error(`服务返回了非 JSON 响应（HTTP ${response.status}）`);
    }
    if (!response.ok || !payload.ok) {
      throw new Error(payload.error || `请求失败（HTTP ${response.status}）`);
    }
    return payload;
  }

  async function fillFromExample(path, textareaId, button) {
    const buttonEl = typeof button === "string" ? $(button) : button;
    const original = buttonEl ? buttonEl.textContent : "";
    if (buttonEl) {
      buttonEl.disabled = true;
      buttonEl.textContent = "载入中…";
    }
    try {
      const response = await fetch(path, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      $(textareaId).value = JSON.stringify(data, null, 2);
    } catch (error) {
      showError("示例文件载入失败，请确认服务已启动。");
    } finally {
      if (buttonEl) {
        buttonEl.disabled = false;
        buttonEl.textContent = original;
      }
    }
  }

  function bindFileToTextarea(inputId, textareaId, titleId) {
    const input = $(inputId);
    const title = $(titleId);
    input.addEventListener("change", async () => {
      const file = input.files && input.files[0];
      if (!file) return;
      try {
        $(textareaId).value = await file.text();
        if (title) title.textContent = `已选择：${file.name}`;
      } catch (error) {
        showError("无法读取该文件，请确认它是 UTF-8 编码的 JSON。");
      }
    });
  }

  // ---------------------------------------------------------------
  // 步骤 1：校验快照
  // ---------------------------------------------------------------
  $("snapshot-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const raw = $("snapshot-text").value;
    if (!raw.trim()) {
      showError("请上传或粘贴快照 JSON");
      return;
    }
    let snapshot;
    try {
      snapshot = JSON.parse(raw);
    } catch (error) {
      showError(`快照 JSON 解析失败：${error.message}`);
      return;
    }
    try {
      const payload = await api("/api/traffic/session", { snapshot });
      state = payload.state;
      view = payload.view;
      renderAll();
    } catch (error) {
      showError(error.message);
    }
  });

  // ---------------------------------------------------------------
  // 步骤 2：勾选 LB 入口节点
  // ---------------------------------------------------------------
  function renderNodeCheckboxes() {
    const grid = $("traffic-node-grid");
    const selected = new Set(view.trafficNodes);
    grid.innerHTML = "";
    for (const node of view.snapshotNodes) {
      const label = document.createElement("label");
      label.className = "node-choice";
      const checked = selected.has(node) ? "checked" : "";
      label.innerHTML = `
        <input type="checkbox" name="traffic_node" value="${escapeHtml(node)}" ${checked}>
        <span class="node-choice-body">
          <strong>${escapeHtml(node)}</strong>
          <span class="node-meta">外部负载均衡器正在向该节点转发流量时勾选</span>
        </span>`;
      grid.appendChild(label);
    }
    $("snapshot-summary").textContent = `快照节点 ${view.snapshotNodes.length} 台`;
  }

  async function syncSelectedNodes() {
    const trafficNodes = Array.from(
      document.querySelectorAll('input[name="traffic_node"]:checked')
    ).map((input) => input.value);
    try {
      const payload = await api("/api/traffic/nodes", { state, trafficNodes });
      state = payload.state;
      view = payload.view;
      renderView();
    } catch (error) {
      showError(error.message);
    }
  }

  // ---------------------------------------------------------------
  // 步骤 3：导入清单 / 换列
  // ---------------------------------------------------------------
  function parseTextareaOrError(textareaId, label) {
    const raw = $(textareaId).value;
    if (!raw.trim()) throw new Error(`请粘贴或选择${label} JSON`);
    try {
      return JSON.parse(raw);
    } catch (error) {
      throw new Error(`${label} JSON 解析失败：${error.message}`);
    }
  }

  $("manifest-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    let manifest;
    try {
      manifest = parseTextareaOrError("manifest-text", "EndpointSlice 清单");
    } catch (error) {
      showError(error.message);
      return;
    }
    const path = view?.stale ? "/api/traffic/relist" : "/api/traffic/manifest";
    try {
      const payload = await api(path, { state, manifest });
      state = payload.state;
      view = payload.view;
      $("manifest-text").value = "";
      $("manifest-file").value = "";
      $("manifest-file-title").textContent = "点击选择 EndpointSlice / EndpointSliceList JSON";
      renderAll();
    } catch (error) {
      showError(error.message);
    }
  });

  // ---------------------------------------------------------------
  // 步骤 4：回放 watch
  // ---------------------------------------------------------------
  function renderManifestSelect() {
    const select = $("manifest-select");
    const current = view.manifestId;
    select.innerHTML = "";
    const option = document.createElement("option");
    option.value = current;
    option.textContent = `${current}（当前清单${view.stale ? "，已过期" : ""}）`;
    select.appendChild(option);
  }

  $("watch-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    let records;
    try {
      records = parseTextareaOrError("watch-text", "watch 记录");
    } catch (error) {
      showError(error.message);
      return;
    }
    if (!Array.isArray(records)) records = [records];
    const legacyId = $("legacy-manifest-id").value.trim();
    const manifestId = legacyId || $("manifest-select").value;
    if (!manifestId) {
      showError("请选择该批 watch 记录所属的清单");
      return;
    }
    try {
      const payload = await api("/api/traffic/watch", { state, records, manifestId });
      state = payload.state;
      view = payload.view;
      $("watch-text").value = "";
      $("watch-file").value = "";
      $("watch-file-title").textContent = "点击选择 watch 记录 JSON（单条对象或数组）";
      renderAll();
    } catch (error) {
      showError(error.message);
    }
  });

  $("relist-jump").addEventListener("click", () => {
    manifestCard.scrollIntoView({ behavior: "smooth" });
  });

  // ---------------------------------------------------------------
  // 步骤 5：视图渲染
  // ---------------------------------------------------------------
  function statusPill(entry) {
    if (entry.hasReadyLocalEndpoint) {
      return '<span class="tag tag-success">有就绪本地端点</span>';
    }
    return '<span class="tag tag-danger">缺少本地端点</span>';
  }

  function advicePill(entry) {
    if (!entry.recommendRemove) {
      return '<span class="tag">保留在负载均衡器</span>';
    }
    if (entry.recommendRemoveFrozen) {
      return '<span class="tag tag-warn">建议摘除（已冻结，待换列确认）</span>';
    }
    return '<span class="tag tag-danger">建议从负载均衡器摘除</span>';
  }

  function endpointDetails(entry) {
    if (!entry.endpoints.length) {
      return '<span class="muted">该入口在所有切片中均无端点</span>';
    }
    return entry.endpoints.map((ep) => {
      const addr = (ep.addresses || []).join(", ") || "—";
      const flags = [
        ep.ready ? "ready" : "not-ready",
        ep.terminating ? "terminating" : null,
      ].filter(Boolean).join(" / ");
      return `<code>${escapeHtml(ep.id)}</code>
        <span class="muted">${escapeHtml(addr)}（${escapeHtml(flags)}）</span>`;
    }).join("<br>");
  }

  function renderEntries() {
    const tbody = $("entries-tbody");
    tbody.innerHTML = "";
    if (!view.entries.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty-state">尚未勾选任何入口节点</td></tr>';
    }
    for (const entry of view.entries) {
      const tr = document.createElement("tr");
      tr.className = entry.recommendRemove ? "row-danger" : "";
      tr.innerHTML = `
        <td><strong>${escapeHtml(entry.node)}</strong></td>
        <td class="num">${entry.readyLocalEndpointCount}</td>
        <td>${statusPill(entry)}</td>
        <td>${advicePill(entry)}</td>
        <td class="endpoint-cell">${endpointDetails(entry)}</td>`;
      tbody.appendChild(tr);
    }

    const removalBox = $("removal-box");
    if (view.removalCandidates.length) {
      const verb = view.recommendationsPaused ? "最后一次判定建议摘除（视图已过期，建议已暂停）" : "建议从负载均衡器摘除";
      removalBox.className = "removal-box removal-danger";
      removalBox.innerHTML = `<strong>${escapeHtml(verb)}：</strong>` +
        view.removalCandidates.map((n) => `<code>${escapeHtml(n)}</code>`).join("、");
    } else {
      removalBox.className = "removal-box removal-ok";
      removalBox.innerHTML = view.recommendationsPaused
        ? "视图已过期：暂停给出新的摘除建议。"
        : "所有入口均有已就绪且未终止的本地端点，无需摘除。";
    }

    const other = $("other-nodes");
    const parts = [];
    if (view.otherNodesWithReadyEndpoints.length) {
      parts.push("未选为入口但仍有就绪本地端点的节点：" +
        view.otherNodesWithReadyEndpoints.map((n) => `${n.node}（${n.readyLocalEndpointCount}）`).join("、"));
    }
    if (view.unknownNodesInSlices.length) {
      parts.push("切片中出现但不在快照内的节点：" + view.unknownNodesInSlices.join("、"));
    }
    other.textContent = parts.join("　");
  }

  function renderEndpointTable() {
    const tbody = $("endpoints-tbody");
    tbody.innerHTML = "";
    let rowCount = 0;
    for (const entry of view.entries) {
      for (const ep of entry.endpoints) {
        rowCount += 1;
        const tr = document.createElement("tr");
        tr.innerHTML = `
          <td><code>${escapeHtml(ep.slice)}</code></td>
          <td>${escapeHtml(ep.node || "（未绑定节点）")}</td>
          <td><code>${escapeHtml(ep.id)}</code>
            <span class="muted">${escapeHtml((ep.addresses || []).join(", "))}</span></td>
          <td>${ep.ready ? '<span class="tag tag-success">是</span>' : '<span class="tag">否</span>'}</td>
          <td>${ep.terminating ? '<span class="tag tag-warn">是</span>' : '<span class="tag">否</span>'}</td>
          <td>${ep.countsAsReadyLocal ? '<span class="tag tag-success">计入</span>' : '<span class="tag">不计入</span>'}</td>`;
        tbody.appendChild(tr);
      }
    }
    if (!rowCount) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty-state">暂无端点数据</td></tr>';
    }
    $("slice-count-tag").textContent = `切片 ${view.sliceCount} 个`;
  }

  function renderBadgesAndBanner() {
    const badges = $("view-badges");
    const service = view.service;
    const serviceLabel = service
      ? `${service.namespace || "default"}/${service.name}` +
        (service.policyVerified ? "（Local 已校验）" : "（未提供 Service 对象，策略未校验）")
      : "未导入清单";
    const manifestLabel = view.manifestId
      ? `清单 ${view.manifestId}${view.stale ? " · 已过期" : " · 新鲜"}`
      : "无清单";
    badges.innerHTML =
      `<span class="tag tag-info">${escapeHtml(serviceLabel)}</span>` +
      `<span class="tag">${escapeHtml(manifestLabel)}</span>` +
      `<span class="tag">watch revision: ${escapeHtml(view.watchRevision || "—")}</span>`;

    const banner = $("stale-banner");
    if (view.stale) {
      banner.hidden = false;
      banner.innerHTML = `<strong>端点视图已过期：</strong>${escapeHtml(view.staleReason || "watch 已过期")}
        。摘除建议已暂停并冻结，请导入完整的新清单（relist）恢复。`;
    } else {
      banner.hidden = true;
      banner.innerHTML = "";
    }
    $("relist-panel").hidden = !view.stale;
  }

  function renderAudit() {
    const list = $("audit-list");
    list.innerHTML = "";
    for (const item of view.audit.slice().reverse()) {
      const li = document.createElement("li");
      li.innerHTML = `<span class="tag">${escapeHtml(item.kind)}</span> ${escapeHtml(item.message || "")}`;
      list.appendChild(li);
    }
  }

  function renderView() {
    if (!view) return;
    renderBadgesAndBanner();
    renderEntries();
    renderEndpointTable();
    renderAudit();
    renderManifestSelect();
  }

  function renderAll() {
    if (!state || !view) return;
    nodesCard.hidden = false;
    renderNodeCheckboxes();
    if (view.manifestId) {
      manifestCard.hidden = false;
      watchCard.hidden = false;
      viewSection.hidden = false;
      // 提交按钮在过期后语义切换为“换入新清单”。
      $("manifest-submit").textContent = view.stale
        ? "换入完整新清单（relist）"
        : "重新导入完整清单";
    } else {
      $("manifest-submit").textContent = "导入完整清单";
    }
    renderView();
  }

  // 示例按钮与文件选择绑定。
  $("load-snapshot-example").addEventListener("click", (e) =>
    fillFromExample("/examples/traffic-snapshot.json", "snapshot-text", e.currentTarget)
  );
  $("load-manifest-example").addEventListener("click", (e) =>
    fillFromExample("/examples/traffic-manifest.json", "manifest-text", e.currentTarget)
  );
  $("load-relist-example").addEventListener("click", (e) =>
    fillFromExample("/examples/traffic-manifest-relist.json", "manifest-text", e.currentTarget)
  );
  $("load-watch-example").addEventListener("click", (e) =>
    fillFromExample("/examples/traffic-watch.json", "watch-text", e.currentTarget)
  );
  bindFileToTextarea("snapshot-file", "snapshot-text", "snapshot-file-title");
  bindFileToTextarea("manifest-file", "manifest-text", "manifest-file-title");
  bindFileToTextarea("watch-file", "watch-text", "watch-file-title");

  // 勾选变化后即时同步入口集合。
  $("traffic-node-grid").addEventListener("change", syncSelectedNodes);
})();
