/* IPTV-Hub 前端控制台交互与 HLS 试看播放器逻辑 */

let currentTab = "dashboard";
let currentCategory = "all";
let currentPage = 1;
let expandedChannels = new Set();
let sourcesCache = [];
let settingsCache = {};
let hlsInstance = null;
let currentPlaying = { url: "", stdName: "", tvgName: "", meta: "" };
let searchDebounceTimer = null;
let wasTaskRunning = false;

const TAB_TITLES = {
  dashboard: ["总览与订阅中心", "实时聚合开源与私有直播源，自动对齐高清台标与电子节目单"],
  channels: ["频道工作台 & 实时试看", "查看各频道多源聚合线路、真实测速指标、在线试看与手动置顶优选"],
  migu: ["咪咕视频永久会员 (VIP) 融合专区", "按需部分采用咪咕蓝光/原画50帧/4K高画质源，与公开双栈源主备互补并内置防风控保护"],
  sources: ["上游与自建源管理", "管理远程 M3U/TXT 开源仓库链接，或直接粘贴家庭宽带组播与私有直播源"],
  settings: ["双栈与台标/EPG 策略设置", "配置 IPv4/IPv6 双栈优先级、分辨率门槛、高清台标库与常驻定时巡检"],
};

document.addEventListener("DOMContentLoaded", () => {
  initNavTabs();
  initCategoryPills();
  loadSettings().then(() => {
    loadDashboard();
    loadSources();
  });
  setInterval(pollTaskStatus, 1800);
});

function showToast(msg) {
  const wrap = document.getElementById("toastContainer");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

async function apiFetch(url, options = {}) {
  const opts = { ...options };
  if (opts.body && typeof opts.body === "object") {
    opts.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    opts.body = JSON.stringify(opts.body);
  }
  const resp = await fetch(url, opts);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || `请求失败 (${resp.status})`);
  }
  return data;
}

function switchTab(tab) {
  currentTab = tab;
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
  const [h, s] = TAB_TITLES[tab] || ["IPTV-Hub", ""];
  document.getElementById("pageHeading").textContent = h;
  document.getElementById("pageSubheading").textContent = s;

  if (tab === "dashboard") loadDashboard();
  if (tab === "channels") loadChannels(currentPage);
  if (tab === "migu") loadSettings();
  if (tab === "sources") loadSources();
  if (tab === "settings") loadSettings();
}

function initNavTabs() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
}

function initCategoryPills() {
  document.querySelectorAll("#channelCatPills .pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentCategory = btn.dataset.cat;
      document.querySelectorAll("#channelCatPills .pill").forEach((b) => b.classList.toggle("active", b === btn));
      loadChannels(1);
    });
  });
}

function formatTimeAgo(ts) {
  if (!ts) return "尚未执行";
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/* ==================== 仪表盘与订阅链接 ==================== */
async function loadDashboard() {
  try {
    const data = await apiFetch("/api/dashboard");
    const st = data.streams;
    document.getElementById("kpiExportedChannels").textContent = st.exported_channels;
    document.getElementById("kpiStdChannels").textContent = st.std_channels;
    document.getElementById("kpiTotalStreams").textContent = st.total;
    document.getElementById("kpiOnlineStreams").textContent = st.online;
    document.getElementById("kpiRes4k").textContent = st.res_4k;
    document.getElementById("kpiRes1080").textContent = st.res_1080p;
    document.getElementById("kpiRes720").textContent = st.res_720p;
    document.getElementById("kpiIpv6Online").textContent = st.ipv6_online;
    document.getElementById("kpiIpv4Online").textContent = st.ipv4_online;
    document.getElementById("kpiIpv6Total").textContent = st.ipv6_total;
    document.getElementById("kpiEpgChannels").textContent = data.epg.channels;
    const miguBadge = document.getElementById("kpiMiguBadge");
    if (data.migu && data.migu.enabled) {
      const roleMap = { vip_primary: "主力优先", vip_backup: "黄金备选", fill_missing: "缺台补盲" };
      miguBadge.textContent = `👑 咪咕已启用 · 精选 ${data.migu.adopted_count} 台 (${roleMap[data.migu.role] || "融合"})`;
      miguBadge.className = "tag tag-emerald";
    } else {
      miguBadge.textContent = "👑 咪咕未开启 (点击配置会员)";
      miguBadge.className = "tag tag-gold";
    }
    document.getElementById("kpiEpgTime").textContent = data.epg.last_updated_at
      ? `EPG 更新 ${formatTimeAgo(data.epg.last_updated_at)}`
      : "EPG 待同步";

    const isLocalLoopback = ["127.0.0.1", "localhost", "::1"].includes(window.location.hostname);
    const defaultHost = isLocalLoopback
      ? `http://${data.network.lan_ipv4}:${data.network.port}`
      : window.location.origin;
    document.getElementById("sidebarLanInfo").textContent = isLocalLoopback
      ? `${data.network.lan_ipv4}:${data.network.port}`
      : window.location.host;
    const hostInput = document.getElementById("subHostInput");
    if (!hostInput.value) {
      hostInput.value = defaultHost;
    }
    refreshSubLinks();

    // 分类分布
    const catBox = document.getElementById("categoryBreakdown");
    if (!data.categories.length) {
      catBox.innerHTML = `<div class="empty-hint">暂无频道数据，请点击右上角「同步源」或「一键全流程更新」</div>`;
    } else {
      catBox.innerHTML = data.categories
        .map(
          (c) => `
        <div class="cat-stat-row">
          <div><strong>${escapeHtml(c.category)}</strong> <span class="muted">(${c.channel_count} 个频道)</span></div>
          <div>
            <span class="badge badge-emerald">在线 ${c.online_count || 0}</span>
            <span class="badge badge-outline">总流 ${c.stream_count}</span>
          </div>
        </div>`
        )
        .join("");
    }

    // 日志列表
    const logBox = document.getElementById("taskLogList");
    if (!data.logs.length) {
      logBox.innerHTML = `<div class="empty-hint">暂无运行记录</div>`;
    } else {
      logBox.innerHTML = data.logs
        .map(
          (l) => `
        <div class="log-row">
          <div>
            <span class="badge ${l.status === "ok" ? "badge-emerald" : "badge-danger"}">${escapeHtml(l.task_type.toUpperCase())}</span>
            <span>${escapeHtml(l.summary)}</span>
          </div>
          <span class="muted">${formatTimeAgo(l.finished_at)}</span>
        </div>`
        )
        .join("");
    }

    renderTaskBanner(data.task);
  } catch (err) {
    console.error(err);
  }
}

function refreshSubLinks() {
  const base = (document.getElementById("subHostInput").value || window.location.origin).replace(/\/+$/, "");
  const token = (settingsCache.sub_token || "").trim();
  const tkSuffix = token ? `?token=${encodeURIComponent(token)}` : "";

  document.getElementById("urlMainM3u").textContent = `${base}/sub/live.m3u${tkSuffix}`;
  document.getElementById("urlMainTxt").textContent = `${base}/sub/live.txt${tkSuffix}`;
  document.getElementById("urlIpv6M3u").textContent = `${base}/sub/ipv6.m3u${tkSuffix}`;
  document.getElementById("urlIpv4M3u").textContent = `${base}/sub/ipv4.m3u${tkSuffix}`;
  document.getElementById("urlEpgXml").textContent = `${base}/sub/epg.xml${tkSuffix}`;

  const params = new URLSearchParams();
  if (token) params.set("token", token);
  const ip = document.getElementById("customSubIp").value;
  const grp = document.getElementById("customSubGroup").value;
  const res = document.getElementById("customSubRes").value;
  if (ip) params.set("ip", ip);
  if (grp) params.set("group", grp);
  if (res) params.set("min_height", res);
  const qs = params.toString();
  document.getElementById("urlCustomSub").textContent = `${base}/sub/live.m3u${qs ? "?" + qs : ""}`;
}

function copyTextById(id) {
  const txt = document.getElementById(id).textContent;
  navigator.clipboard.writeText(txt).then(() => showToast("已复制订阅链接到剪贴板"));
}

function copyInputVal(id) {
  const txt = document.getElementById(id).value;
  if (!txt) return;
  navigator.clipboard.writeText(txt).then(() => showToast("已复制流直链地址"));
}

/* ==================== 实时后台任务轮询与触发 ==================== */
async function pollTaskStatus() {
  try {
    const st = await apiFetch("/api/task/status");
    renderTaskBanner(st);
    if (wasTaskRunning && !st.running) {
      showToast(st.phase || "后台任务执行完毕");
      loadDashboard();
      if (currentTab === "channels") loadChannels(currentPage);
      if (currentTab === "sources") loadSources();
    }
    wasTaskRunning = st.running;
  } catch (_) {}
}

function renderTaskBanner(st) {
  const banner = document.getElementById("taskBanner");
  if (!st || !st.running) {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  document.getElementById("taskPhaseText").textContent = st.phase || "正在处理...";
  document.getElementById("taskStatsText").textContent =
    st.total > 0 ? `${st.completed}/${st.total} (${st.progress}%)` : "执行中";
  document.getElementById("taskProgressBar").style.width = `${st.progress || 5}%`;
}

async function triggerSyncSources(sourceId = null) {
  try {
    const res = await apiFetch("/api/task/sync", {
      method: "POST",
      body: sourceId ? { source_id: sourceId } : {},
    });
    showToast(res.message || "开始同步直播源");
    pollTaskStatus();
  } catch (err) {
    showToast(err.message);
  }
}

function openProbeModal() {
  document.getElementById("probeModal").classList.remove("hidden");
}

function closeModal(id) {
  document.getElementById(id).classList.add("hidden");
}

async function confirmStartProbe() {
  const scope = document.getElementById("probeScopeSelect").value;
  const limit = parseInt(document.getElementById("probeLimitInput").value || "0", 10);
  closeModal("probeModal");
  try {
    await apiFetch("/api/task/probe", { method: "POST", body: { scope, limit } });
    showToast("已启动并发真实流深度测速");
    pollTaskStatus();
  } catch (err) {
    showToast(err.message);
  }
}

async function probeCurrentCategory() {
  try {
    const cat = currentCategory === "all" ? "" : currentCategory;
    await apiFetch("/api/task/probe", {
      method: "POST",
      body: { scope: "all", category: cat },
    });
    showToast(cat ? `开始测速分类：${cat}` : "开始全量测速");
    pollTaskStatus();
  } catch (err) {
    showToast(err.message);
  }
}

async function triggerSyncEpg() {
  try {
    await apiFetch("/api/task/epg", { method: "POST", body: {} });
    showToast("正在后台同步 XMLTV EPG 电子节目单...");
    pollTaskStatus();
  } catch (err) {
    showToast(err.message);
  }
}

async function triggerFullPipeline() {
  try {
    await apiFetch("/api/task/pipeline", { method: "POST", body: { scope: "standard" } });
    showToast("已启动「同步源 + EPG + 标准台深度测速」全流程流水线");
    pollTaskStatus();
  } catch (err) {
    showToast(err.message);
  }
}

async function stopRunningTask() {
  await apiFetch("/api/task/stop", { method: "POST", body: {} });
  showToast("已发送安全停止指令");
}

/* ==================== 频道工作台与内置播放器 ==================== */
function debouncedLoadChannels() {
  clearTimeout(searchDebounceTimer);
  searchDebounceTimer = setTimeout(() => loadChannels(1), 260);
}

async function loadChannels(page = 1) {
  currentPage = page;
  const params = new URLSearchParams({
    category: currentCategory,
    q: document.getElementById("chSearchInput").value.trim(),
    status: document.getElementById("chStatusSelect").value,
    ip: document.getElementById("chIpSelect").value,
    res: document.getElementById("chResSelect").value,
    std_only: document.getElementById("chStdOnlyCheck").checked ? "true" : "false",
    page: String(page),
    page_size: "25",
  });

  const data = await apiFetch(`/api/channels?${params.toString()}`);
  const box = document.getElementById("channelListContainer");

  if (!data.items.length) {
    box.innerHTML = `<div class="card empty-hint">当前筛选条件下暂无频道。可点击顶部「同步源」拉取订阅源，或放宽筛选条件。</div>`;
    document.getElementById("channelPagination").innerHTML = "";
    return;
  }

  box.innerHTML = data.items.map((ch) => renderChannelCard(ch)).join("");
  renderPagination(data.total, data.page, data.page_size);
}

function resBadgeHtml(height, label) {
  if (!height && !label) return "";
  if (height >= 2160) return `<span class="tag tag-gold">${escapeHtml(label || "4K")}</span>`;
  if (height >= 1080) return `<span class="tag tag-emerald">${escapeHtml(label || "1080P")}</span>`;
  if (height >= 720) return `<span class="tag tag-blue">${escapeHtml(label || "720P")}</span>`;
  return `<span class="badge badge-outline">${escapeHtml(label || height + "P")}</span>`;
}

function statusBadgeHtml(st) {
  if (st === "online") return `<span class="badge badge-emerald">在线</span>`;
  if (st === "loop") return `<span class="badge badge-amber">挂机循环</span>`;
  if (st === "offline") return `<span class="badge badge-danger">失效</span>`;
  return `<span class="badge badge-outline">未测</span>`;
}

function renderChannelCard(ch) {
  const isOpen = expandedChannels.has(ch.std_name);
  const nowProg = ch.epg && ch.epg.now
    ? `正在播出：${escapeHtml(ch.epg.now.title)} (${ch.epg.now.start}-${ch.epg.now.stop})`
    : `分类：${escapeHtml(ch.category)} · 共 ${ch.total_count} 条候选源（在线 ${ch.online_count} 条）`;

  const streamsHtml = ch.streams
    .map((s) => {
      const ipBadge = s.is_migu
        ? `<span class="tag tag-gold">👑 咪咕VIP</span>`
        : s.effective_ip === "ipv6"
        ? `<span class="badge badge-purple">IPv6</span>`
        : `<span class="badge badge-blue">IPv4</span>`;
      const dispUrl = s.display_url || s.url;
      const playTarget = s.play_url || s.url;
      const metrics = s.is_migu
        ? `<span class="text-emerald">按需实时鉴权 · 防风控保护</span>`
        : s.status === "online"
        ? `<span>⚡ ${s.speed_kbps} KB/s</span> · <span>⏱ ${s.latency_ms} ms</span> · <span>⭐ ${s.quality_score}分</span>`
        : s.fail_reason
        ? `<span style="color:#fca5a5">${escapeHtml(s.fail_reason)}</span>`
        : `<span class="muted">等待测速验证</span>`;

      return `
      <div class="stream-line ${s.disabled ? "is-disabled" : ""}">
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0;">
          ${s.pinned ? `<span class="badge badge-amber">📌 置顶</span>` : ""}
          ${statusBadgeHtml(s.status)}
          ${ipBadge}
          ${resBadgeHtml(s.height, s.resolution)}
          ${s.codec ? `<span class="badge badge-outline">${escapeHtml(s.codec)}</span>` : ""}
          <strong>[${escapeHtml(s.source_name)}]</strong>
          <span class="stream-url-text" title="${escapeHtml(dispUrl)}">${escapeHtml(dispUrl)}</span>
        </div>
        <div class="stream-actions">
          ${metrics}
          <button class="btn btn-xs btn-primary" onclick="playStream('${escapeJs(playTarget)}', '${escapeJs(ch.std_name)}', '${escapeJs(ch.tvg_name)}', '${escapeJs(s.source_name + (s.is_migu ? " · 实时VIP流" : " · " + s.effective_ip.toUpperCase()))}')">▶ 试看</button>
          <button class="btn btn-xs btn-secondary" onclick="probeOneStream(${s.id}, this)">⚡ 测速</button>
          <button class="btn btn-xs btn-secondary" onclick="toggleStreamFlag(${s.id}, 'pinned')">${s.pinned ? "取消置顶" : "置顶"}</button>
          <button class="btn btn-xs btn-secondary" onclick="toggleStreamFlag(${s.id}, 'disabled')">${s.disabled ? "启用" : "禁用"}</button>
        </div>
      </div>`;
    })
    .join("");

  const safeLogo = ch.logo_url
    ? `<img class="ch-logo" src="${escapeHtml(ch.logo_url)}" alt="" onerror="this.style.visibility='hidden'" />`
    : `<div class="ch-logo"></div>`;

  return `
  <div class="ch-card">
    <div class="ch-row" onclick="toggleChannelDrawer('${escapeJs(ch.std_name)}')">
      <div class="ch-left">
        ${safeLogo}
        <div class="ch-info">
          <div class="ch-title-line">
            <span class="ch-name">${escapeHtml(ch.std_name)}</span>
            <span class="badge badge-outline">${escapeHtml(ch.category)}</span>
            ${ch.has_migu ? `<span class="tag tag-gold">👑 咪咕VIP</span>` : ""}
            ${ch.has_ipv6 ? `<span class="badge badge-purple">IPv6</span>` : ""}
            ${ch.has_ipv4 ? `<span class="badge badge-blue">IPv4</span>` : ""}
            ${resBadgeHtml(ch.best_height, ch.best_resolution)}
            ${ch.best_speed > 0 ? `<span class="muted" style="font-size:12px">${ch.best_speed} KB/s · ${ch.best_latency}ms</span>` : ""}
          </div>
          <div class="ch-epg-line">${nowProg}</div>
        </div>
      </div>
      <div class="ch-right" onclick="event.stopPropagation()">
        <span class="badge ${ch.online_count > 0 ? "badge-emerald" : "badge-outline"}">${ch.online_count}/${ch.total_count} 可用</span>
        <button class="btn btn-xs btn-primary" onclick="playStream('${escapeJs(ch.best_url)}', '${escapeJs(ch.std_name)}', '${escapeJs(ch.tvg_name)}', '首选最佳线路')">▶ 试看</button>
        <button class="btn btn-xs btn-secondary" onclick="toggleChannelDrawer('${escapeJs(ch.std_name)}')">${isOpen ? "收起 ▲" : "线路 ▼"}</button>
      </div>
    </div>
    <div class="ch-streams-drawer ${isOpen ? "" : "hidden"}" id="drawer-${cssSafeId(ch.std_name)}">
      ${streamsHtml}
    </div>
  </div>`;
}

function escapeJs(str) {
  return String(str || "").replace(/\\/g, "\\\\").replace(/'/g, "\\'");
}

function cssSafeId(str) {
  return encodeURIComponent(str).replace(/%/g, "_");
}

function toggleChannelDrawer(stdName) {
  const el = document.getElementById(`drawer-${cssSafeId(stdName)}`);
  if (!el) return;
  if (expandedChannels.has(stdName)) {
    expandedChannels.delete(stdName);
    el.classList.add("hidden");
  } else {
    expandedChannels.add(stdName);
    el.classList.remove("hidden");
  }
}

function renderPagination(total, page, pageSize) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const bar = document.getElementById("channelPagination");
  bar.innerHTML = `
    <div>共 <strong>${total}</strong> 个聚合频道 · 第 ${page}/${totalPages} 页</div>
    <div style="display:flex;gap:8px;">
      <button class="btn btn-xs btn-secondary" ${page <= 1 ? "disabled" : ""} onclick="loadChannels(${page - 1})">上一页</button>
      <button class="btn btn-xs btn-secondary" ${page >= totalPages ? "disabled" : ""} onclick="loadChannels(${page + 1})">下一页</button>
    </div>
  `;
}

async function probeOneStream(streamId, btnEl) {
  const oldTxt = btnEl.textContent;
  btnEl.textContent = "测速中...";
  btnEl.disabled = true;
  try {
    const res = await apiFetch(`/api/streams/${streamId}/probe`, { method: "POST", body: {} });
    const r = res.result;
    if (r.status === "online") {
      showToast(`测速通过：${r.resolution || "在线"} · ${r.speed_kbps} KB/s · ${r.latency_ms}ms`);
    } else {
      showToast(`流不可用：${r.fail_reason || r.status}`);
    }
    loadChannels(currentPage);
  } catch (err) {
    showToast(err.message);
  } finally {
    btnEl.textContent = oldTxt;
    btnEl.disabled = false;
  }
}

async function toggleStreamFlag(streamId, field) {
  await apiFetch(`/api/streams/${streamId}/toggle`, { method: "POST", body: { field } });
  loadChannels(currentPage);
}

async function cleanupDeadStreams() {
  const res = await apiFetch("/api/streams/cleanup", { method: "POST", body: { mode: "offline" } });
  showToast(`已清理剔除 ${res.deleted} 条失效/挂机假源`);
  loadChannels(1);
  loadDashboard();
}

function playStream(url, stdName, tvgName, metaLabel) {
  if (!url) return;
  currentPlaying = { url, stdName, tvgName, meta: metaLabel };
  document.getElementById("playerChannelTitle").textContent = `📺 ${stdName}`;
  document.getElementById("playerStreamMeta").textContent = metaLabel;
  document.getElementById("playerRawUrl").value = url;

  const useProxy = document.getElementById("useProxyCheck").checked;
  const playUrl = useProxy && url.startsWith("http")
    ? `/api/proxy/stream?url=${encodeURIComponent(url)}`
    : url;

  const video = document.getElementById("liveVideo");
  if (hlsInstance) {
    hlsInstance.destroy();
    hlsInstance = null;
  }

  if (window.Hls && Hls.isSupported()) {
    hlsInstance = new Hls({ enableWorker: true, lowLatencyMode: true });
    hlsInstance.loadSource(playUrl);
    hlsInstance.attachMedia(video);
    hlsInstance.on(Hls.Events.MANIFEST_PARSED, () => {
      video.play().catch(() => {});
    });
  } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
    video.src = playUrl;
    video.play().catch(() => {});
  } else {
    video.src = playUrl;
    video.play().catch(() => {});
  }

  loadPlayerEpg(tvgName, stdName);
}

function reloadCurrentPlayer() {
  if (currentPlaying.url) {
    playStream(currentPlaying.url, currentPlaying.stdName, currentPlaying.tvgName, currentPlaying.meta);
  }
}

async function loadPlayerEpg(tvgName, stdName) {
  const box = document.getElementById("playerEpgSchedule");
  try {
    const res = await apiFetch(
      `/api/channels/epg?tvg_name=${encodeURIComponent(tvgName)}&std_name=${encodeURIComponent(stdName)}`
    );
    if (!res.schedule || !res.schedule.length) {
      box.innerHTML = `<div class="empty-hint">暂无该频道 EPG 数据（可先点击右上角「同步 EPG」）</div>`;
      return;
    }
    box.innerHTML = res.schedule
      .map(
        (p) => `
      <div class="epg-item ${p.is_live ? "live" : ""}">
        <span class="epg-time">${p.start}-${p.stop}</span>
        <span>${p.is_live ? "<strong>[直播中]</strong> " : ""}${escapeHtml(p.title)}</span>
      </div>`
      )
      .join("");
  } catch (_) {
    box.innerHTML = `<div class="empty-hint">EPG 加载失败</div>`;
  }
}

/* ==================== 直播源管理 ==================== */
async function loadSources() {
  const data = await apiFetch("/api/sources");
  sourcesCache = data.items || [];
  const wrap = document.getElementById("sourcesTableWrap");
  if (!sourcesCache.length) {
    wrap.innerHTML = `<div class="empty-hint">暂无订阅源，请点击右上角按钮添加</div>`;
    return;
  }

  wrap.innerHTML = sourcesCache
    .map(
      (s) => `
    <div class="source-card">
      <div style="flex:1;min-width:240px;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px;">
          <strong>${escapeHtml(s.name)}</strong>
          <span class="badge ${s.enabled ? "badge-emerald" : "badge-outline"}">${s.enabled ? "已启用" : "已停用"}</span>
          <span class="badge badge-primary">权重 ${s.priority}</span>
          <span class="badge badge-outline">解析流 ${s.stream_count} · 在线 ${s.online_count || 0}</span>
          ${s.last_status === "error" ? `<span class="badge badge-danger" title="${escapeHtml(s.last_error)}">同步异常</span>` : ""}
        </div>
        <div class="source-url">${escapeHtml(s.source_type === "manual" ? "[本地手动维护 M3U/TXT 源]" : s.url)}</div>
        ${s.note ? `<div class="muted" style="font-size:12px;margin-top:3px;">${escapeHtml(s.note)} · 上次同步: ${formatTimeAgo(s.last_sync_at)}</div>` : ""}
      </div>
      <div style="display:flex;gap:8px;align-items:center;">
        <button class="btn btn-xs btn-secondary" onclick="triggerSyncSources(${s.id})">🔄 同步此源</button>
        <button class="btn btn-xs btn-secondary" onclick="toggleSourceEnabled(${s.id}, ${s.enabled ? 0 : 1})">${s.enabled ? "停用" : "启用"}</button>
        <button class="btn btn-xs btn-secondary" onclick="editSource(${s.id})">编辑</button>
        <button class="btn btn-xs btn-danger-ghost" onclick="removeSource(${s.id})">删除</button>
      </div>
    </div>`
    )
    .join("");
}

function openSourceModal(defaultType = "url") {
  document.getElementById("sourceModalTitle").textContent =
    defaultType === "manual" ? "粘贴自建 / 家庭宽带组播源" : "添加远程订阅源";
  document.getElementById("srcId").value = "";
  document.getElementById("srcName").value = "";
  document.getElementById("srcType").value = defaultType;
  document.getElementById("srcUrl").value = "";
  document.getElementById("srcContent").value = "";
  document.getElementById("srcPriority").value = defaultType === "manual" ? "120" : "90";
  document.getElementById("srcNote").value = "";
  toggleSourceTypeFields();
  document.getElementById("sourceModal").classList.remove("hidden");
}

function editSource(id) {
  const s = sourcesCache.find((x) => x.id === id);
  if (!s) return;
  document.getElementById("sourceModalTitle").textContent = `编辑直播源：${s.name}`;
  document.getElementById("srcId").value = String(s.id);
  document.getElementById("srcName").value = s.name;
  document.getElementById("srcType").value = s.source_type;
  document.getElementById("srcUrl").value = s.source_type === "manual" ? "" : s.url;
  document.getElementById("srcContent").value = s.content || "";
  document.getElementById("srcPriority").value = String(s.priority);
  document.getElementById("srcNote").value = s.note || "";
  toggleSourceTypeFields();
  document.getElementById("sourceModal").classList.remove("hidden");
}

function toggleSourceTypeFields() {
  const t = document.getElementById("srcType").value;
  document.getElementById("srcUrlGroup").classList.toggle("hidden", t === "manual");
  document.getElementById("srcManualGroup").classList.toggle("hidden", t !== "manual");
}

function convertMulticastToUdpxy() {
  const proxy = document.getElementById("udpxyAddr").value.trim().replace(/\/+$/, "");
  if (!proxy) {
    showToast("请先输入你的软路由/光猫 UDPxy 地址，如 http://192.168.1.1:4022");
    return;
  }
  const area = document.getElementById("srcContent");
  area.value = area.value.replace(/(rtp|udp):\/\/([0-9.:]+)/gi, (_, proto, addr) => {
    return `${proxy}/${proto.toLowerCase()}/${addr}`;
  });
  showToast("已将文本中的 rtp:// 与 udp:// 批量转换为 UDPxy HTTP 代理流地址");
}

async function submitSourceForm(e) {
  e.preventDefault();
  const id = document.getElementById("srcId").value;
  const sourceType = document.getElementById("srcType").value;
  const payload = {
    name: document.getElementById("srcName").value.trim(),
    source_type: sourceType,
    url: sourceType === "manual" ? "local://custom" : document.getElementById("srcUrl").value.trim(),
    content: document.getElementById("srcContent").value,
    priority: parseInt(document.getElementById("srcPriority").value || "90", 10),
    note: document.getElementById("srcNote").value.trim(),
    enabled: true,
    resync: true,
  };
  if (id) {
    await apiFetch(`/api/sources/${id}`, { method: "PUT", body: payload });
    showToast("直播源已更新并触发重新解析");
  } else {
    await apiFetch("/api/sources", { method: "POST", body: payload });
    showToast("新直播源已添加并开始后台同步");
  }
  closeModal("sourceModal");
  loadSources();
  pollTaskStatus();
}

async function toggleSourceEnabled(id, enabled) {
  await apiFetch(`/api/sources/${id}`, { method: "PUT", body: { enabled: Boolean(enabled) } });
  loadSources();
  loadDashboard();
}

async function removeSource(id) {
  if (!confirm("确定要删除该直播源及其下属流吗？")) return;
  await apiFetch(`/api/sources/${id}`, { method: "DELETE" });
  showToast("已删除直播源");
  loadSources();
  loadDashboard();
}

/* ==================== 系统设置与咪咕 VIP 专区 ==================== */
async function loadSettings() {
  const data = await apiFetch("/api/settings");
  settingsCache = data;
  const form = document.getElementById("settingsForm");
  Object.entries(data).forEach(([k, v]) => {
    if (form.elements[k]) {
      form.elements[k].value = v;
    }
  });
  populateMiguForm(data);
  refreshSubLinks();
}

function populateMiguForm(data) {
  const setVal = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.value = val ?? "";
  };
  setVal("miguEnabled", data.migu_enabled || "false");
  setVal("miguMode", data.migu_mode || "builtin");
  setVal("miguUserId", data.migu_user_id || "");
  setVal("miguUserToken", data.migu_user_token || "");
  setVal("miguRole", data.migu_role || "vip_primary");
  setVal("miguRateType", data.migu_rate_type || "7");
  setVal("miguStreamMode", data.migu_stream_mode || "redirect");
  setVal("miguSidecarUrl", data.migu_sidecar_url || "http://127.0.0.1:1234");
  setVal("miguWhitelist", data.migu_channel_whitelist || "");
  setVal("miguBlacklist", data.migu_channel_blacklist || "");

  const activeScopes = new Set(
    (data.migu_scopes || "cctv_core,sat_top,sports")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
  );
  document.querySelectorAll("#miguScopesGrid input[type='checkbox']").forEach((cb) => {
    cb.checked = activeScopes.has(cb.value);
  });
  toggleMiguModeUI();
}

function toggleMiguModeUI() {
  const mode = document.getElementById("miguMode")?.value || "builtin";
  document.getElementById("miguBuiltinAuthBox")?.classList.toggle("hidden", mode === "sidecar");
  document.getElementById("miguSidecarBox")?.classList.toggle("hidden", mode !== "sidecar");
}

async function parseMiguCookieInput() {
  const raw = document.getElementById("miguCookieRaw").value.trim();
  if (!raw) {
    showToast("请先粘贴 Cookie 中的 UserInfo 内容");
    return;
  }
  try {
    const res = await apiFetch("/api/migu/parse-cookie", { method: "POST", body: { raw } });
    document.getElementById("miguUserId").value = res.user_id;
    document.getElementById("miguUserToken").value = res.user_token;
    showToast("已成功拆分并填入 userId 与 userToken！");
  } catch (err) {
    showToast(err.message);
  }
}

async function verifyMiguVipNow(btn) {
  const box = document.getElementById("miguVerifyResult");
  const uid = document.getElementById("miguUserId").value.trim();
  const utk = document.getElementById("miguUserToken").value.trim();
  const rate = document.getElementById("miguRateType").value;
  const oldTxt = btn.textContent;
  btn.textContent = "正在请求咪咕网关验证...";
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/migu/verify", {
      method: "POST",
      body: { migu_user_id: uid, migu_user_token: utk, migu_rate_type: rate },
    });
    box.className = "migu-verify-box";
    box.innerHTML = `✅ <strong>凭证验证成功！</strong> 测试频道：${escapeHtml(res.channel)} · 实测解锁画质：<strong>${escapeHtml(res.rate_desc)} (rateType=${escapeHtml(res.rate_type)})</strong>`;
    box.classList.remove("hidden");
  } catch (err) {
    box.className = "migu-verify-box err";
    box.textContent = `❌ 验证未通过：${err.message}`;
    box.classList.remove("hidden");
  } finally {
    btn.textContent = oldTxt;
    btn.disabled = false;
  }
}

async function saveAndSyncMigu(e) {
  e.preventDefault();
  const scopes = [];
  document.querySelectorAll("#miguScopesGrid input[type='checkbox']").forEach((cb) => {
    if (cb.checked) scopes.push(cb.value);
  });

  const payload = {
    migu_enabled: document.getElementById("miguEnabled").value,
    migu_mode: document.getElementById("miguMode").value,
    migu_user_id: document.getElementById("miguUserId").value.trim(),
    migu_user_token: document.getElementById("miguUserToken").value.trim(),
    migu_role: document.getElementById("miguRole").value,
    migu_rate_type: document.getElementById("miguRateType").value,
    migu_stream_mode: document.getElementById("miguStreamMode").value,
    migu_sidecar_url: document.getElementById("miguSidecarUrl").value.trim(),
    migu_scopes: scopes.join(","),
    migu_channel_whitelist: document.getElementById("miguWhitelist").value.trim(),
    migu_channel_blacklist: document.getElementById("miguBlacklist").value.trim(),
  };

  try {
    const res = await apiFetch("/api/migu/save-sync", { method: "POST", body: payload });
    await loadSettings();
    loadDashboard();
    loadSources();
    showToast(res.summary || `咪咕 VIP 配置已生效，已精选注入 ${res.adopted || 0} 个频道！`);
  } catch (err) {
    showToast(err.message);
  }
}

async function saveSettingsForm(e) {
  e.preventDefault();
  const form = document.getElementById("settingsForm");
  const fd = new FormData(form);
  const payload = {};
  for (const [k, v] of fd.entries()) {
    payload[k] = v;
  }
  const res = await apiFetch("/api/settings", { method: "PUT", body: payload });
  settingsCache = res.settings;
  refreshSubLinks();
  showToast("全局双栈与台标/EPG 策略已保存生效！");
}
