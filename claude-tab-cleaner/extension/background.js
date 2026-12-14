const ALARM_NAME = "claude-tab-cleaner-sweep";
const MAX_CLOSED = 10;
const ALLOWED_IDLE_MINUTES = [10, 30, 60, 180];
const DEFAULT_SETTINGS = {
  enabled: true,
  idleMinutes: 30,
  closeDuplicates: true,
  autoMergeGroups: true,
  domains: ["claude.ai", "console.anthropic.com", "localhost", "127.0.0.1"]
};

function normalizeDomain(input) {
  if (typeof input !== "string") return "";
  let value = input.trim().toLowerCase();
  if (!value) return "";
  value = value.replace(/^[a-z][a-z0-9+.-]*:\/\//, "");
  value = value.split(/[/?#]/)[0];
  value = value.replace(/:\d+$/, "");
  value = value.replace(/^\.+|\.+$/g, "");
  if (!value || /\s/.test(value)) return "";
  return value;
}

function getHost(url) {
  if (typeof url !== "string" || !url) return "";
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
    return parsed.hostname.toLowerCase();
  } catch {
    return "";
  }
}

function isDomainMatch(host, domains) {
  if (!host || !Array.isArray(domains)) return false;
  for (const raw of domains) {
    const domain = normalizeDomain(raw);
    if (!domain) continue;
    if (domain === "localhost" || domain === "127.0.0.1") {
      if (host === domain) return true;
    } else if (host === domain || host.endsWith("." + domain)) {
      return true;
    }
  }
  return false;
}

function isProtectedTab(tab) {
  return Boolean(tab.active || tab.pinned || tab.audible);
}

function isClaudeGroup(group) {
  const title = typeof group?.title === "string" ? group.title.trim() : "";
  if (!title) return false;
  return (
    title.startsWith("✅") ||
    title.toLowerCase().includes("claude") ||
    title.includes("클로드")
  );
}

async function getClaudeGroupMap() {
  const map = new Map();
  if (!chrome.tabGroups || typeof chrome.tabGroups.query !== "function") {
    return map;
  }
  try {
    const groups = await chrome.tabGroups.query({});
    for (const group of groups) {
      if (typeof group.id === "number" && isClaudeGroup(group)) {
        map.set(group.id, group);
      }
    }
  } catch {}
  return map;
}

async function mergeClaudeGroups() {
  if (!chrome.tabGroups || typeof chrome.tabGroups.query !== "function") {
    return { mergedCount: 0 };
  }
  try {
    const groups = await chrome.tabGroups.query({});
    const byWindow = new Map();
    for (const g of groups) {
      if (!isClaudeGroup(g)) continue;
      if (!byWindow.has(g.windowId)) byWindow.set(g.windowId, []);
      byWindow.get(g.windowId).push(g);
    }

    let mergedCount = 0;
    for (const list of byWindow.values()) {
      if (list.length < 2) continue;
      const primary =
        list.find((g) => {
          const t = (g.title || "").trim();
          return t === "✅ Claude" || t === "✅Claude";
        }) || list[0];

      const otherIds = new Set(list.filter((g) => g.id !== primary.id).map((g) => g.id));
      const allTabs = await chrome.tabs.query({ windowId: primary.windowId });
      const tabIdsToMove = allTabs
        .filter((t) => typeof t.id === "number" && otherIds.has(t.groupId))
        .map((t) => t.id);

      if (tabIdsToMove.length > 0) {
        await chrome.tabs.group({ groupId: primary.id, tabIds: tabIdsToMove });
        mergedCount += otherIds.size;
      }
      if ((primary.title || "").trim() !== "✅ Claude") {
        await chrome.tabGroups.update(primary.id, { title: "✅ Claude" }).catch(() => {});
      }
    }
    return { mergedCount };
  } catch {
    return { mergedCount: 0 };
  }
}

function isTargetTab(tab, settings, claudeGroupMap) {
  if (typeof tab?.id !== "number") return false;
  if (
    typeof tab.groupId === "number" &&
    tab.groupId >= 0 &&
    claudeGroupMap &&
    claudeGroupMap.has(tab.groupId)
  ) {
    return true;
  }
  return isDomainMatch(getHost(tab.url), settings.domains);
}

async function getStorageData() {
  const data = await chrome.storage.local.get([
    "settings",
    "lastActive",
    "closed",
    "lastSweep"
  ]);
  const rawSettings = data.settings || {};
  const settings = {
    enabled: typeof rawSettings.enabled === "boolean" ? rawSettings.enabled : DEFAULT_SETTINGS.enabled,
    idleMinutes: ALLOWED_IDLE_MINUTES.includes(Number(rawSettings.idleMinutes))
      ? Number(rawSettings.idleMinutes)
      : DEFAULT_SETTINGS.idleMinutes,
    closeDuplicates:
      typeof rawSettings.closeDuplicates === "boolean"
        ? rawSettings.closeDuplicates
        : DEFAULT_SETTINGS.closeDuplicates,
    autoMergeGroups:
      typeof rawSettings.autoMergeGroups === "boolean"
        ? rawSettings.autoMergeGroups
        : DEFAULT_SETTINGS.autoMergeGroups,
    domains: Array.isArray(rawSettings.domains)
      ? rawSettings.domains.map(normalizeDomain).filter(Boolean)
      : [...DEFAULT_SETTINGS.domains]
  };
  const lastActive = data.lastActive && typeof data.lastActive === "object" ? data.lastActive : {};
  const closed = Array.isArray(data.closed) ? data.closed : [];
  const lastSweep =
    data.lastSweep && typeof data.lastSweep === "object"
      ? data.lastSweep
      : { at: 0, count: 0 };
  return { settings, lastActive, closed, lastSweep };
}

async function ensureAlarm() {
  const existing = await chrome.alarms.get(ALARM_NAME);
  if (!existing) {
    await chrome.alarms.create(ALARM_NAME, { periodInMinutes: 1 });
  }
}

async function recordTabActivity(tabId, url) {
  if (typeof tabId !== "number") return;
  try {
    const { lastActive } = await getStorageData();
    const key = String(tabId);
    const prev = lastActive[key];
    const nextUrl = typeof url === "string" ? url : prev?.url || "";
    lastActive[key] = { at: Date.now(), url: nextUrl };
    await chrome.storage.local.set({ lastActive });
  } catch {}
}

function getInitialTabTimestamp(tab, now) {
  if (tab && typeof tab.lastAccessed === "number" && tab.lastAccessed > 0) {
    return tab.lastAccessed;
  }
  return now;
}

async function seedExistingTargetTabs() {
  try {
    const { settings, lastActive } = await getStorageData();
    const [tabs, claudeGroupMap] = await Promise.all([
      chrome.tabs.query({}),
      getClaudeGroupMap()
    ]);
    const now = Date.now();
    let changed = false;
    for (const tab of tabs) {
      if (!isTargetTab(tab, settings, claudeGroupMap)) continue;
      const key = String(tab.id);
      if (!lastActive[key]) {
        lastActive[key] = { at: getInitialTabTimestamp(tab, now), url: tab.url || "" };
        changed = true;
      }
    }
    if (changed) {
      await chrome.storage.local.set({ lastActive });
    }
  } catch {}
}

function getClosableTargets(tabs, settings, lastActive, now, claudeGroupMap) {
  const targetTabs = tabs.filter((tab) => isTargetTab(tab, settings, claudeGroupMap));

  const closableMap = new Map();
  const idleLimitMs = settings.idleMinutes * 60 * 1000;

  if (settings.closeDuplicates) {
    const byUrl = new Map();
    for (const tab of targetTabs) {
      if (!tab.url) continue;
      if (!byUrl.has(tab.url)) byUrl.set(tab.url, []);
      byUrl.get(tab.url).push(tab);
    }
    for (const group of byUrl.values()) {
      if (group.length < 2) continue;
      group.sort((a, b) => {
        const aTime = lastActive[String(a.id)]?.at || 0;
        const bTime = lastActive[String(b.id)]?.at || 0;
        if (bTime !== aTime) return bTime - aTime;
        return (b.id || 0) - (a.id || 0);
      });
      for (let i = 1; i < group.length; i++) {
        const tab = group[i];
        if (!isProtectedTab(tab)) {
          closableMap.set(tab.id, { tab, reason: "중복" });
        }
      }
    }
  }

  for (const tab of targetTabs) {
    if (closableMap.has(tab.id) || isProtectedTab(tab)) continue;
    const entry = lastActive[String(tab.id)];
    const lastAt = entry && typeof entry.at === "number" ? entry.at : now;
    if (now - lastAt >= idleLimitMs) {
      closableMap.set(tab.id, { tab, reason: "방치" });
    }
  }

  return Array.from(closableMap.values());
}

async function updateBadge() {
  try {
    const { settings, lastActive } = await getStorageData();
    if (!settings.enabled) {
      await chrome.action.setBadgeText({ text: "" });
      return;
    }
    const [tabs, claudeGroupMap] = await Promise.all([
      chrome.tabs.query({}),
      getClaudeGroupMap()
    ]);
    const closable = getClosableTargets(tabs, settings, lastActive, Date.now(), claudeGroupMap);
    const text = closable.length > 0 ? String(closable.length) : "";
    await chrome.action.setBadgeText({ text });
    if (text) {
      await chrome.action.setBadgeBackgroundColor({ color: "#D97706" });
    }
  } catch {}
}

async function safeRemoveTab(tab) {
  if (typeof tab?.groupId === "number" && tab.groupId >= 0 && typeof chrome.tabs.ungroup === "function") {
    await chrome.tabs.ungroup(tab.id).catch(() => {});
  }
  await chrome.tabs.remove(tab.id);
}

async function runSweep() {
  try {
    const { settings, lastActive, closed } = await getStorageData();
    if (!settings.enabled) {
      await updateBadge();
      return;
    }
    const [tabs, claudeGroupMap] = await Promise.all([
      chrome.tabs.query({}),
      getClaudeGroupMap()
    ]);
    const now = Date.now();
    let activeChanged = false;

    for (const tab of tabs) {
      if (!isTargetTab(tab, settings, claudeGroupMap)) continue;
      const key = String(tab.id);
      if (!lastActive[key]) {
        lastActive[key] = { at: getInitialTabTimestamp(tab, now), url: tab.url || "" };
        activeChanged = true;
      }
    }

    const closable = getClosableTargets(tabs, settings, lastActive, now, claudeGroupMap);
    let closedCount = 0;

    for (const item of closable) {
      const { tab, reason } = item;
      try {
        await safeRemoveTab(tab);
        closed.unshift({
          title: tab.title || tab.url || "제목 없음",
          url: tab.url || "",
          at: Date.now(),
          reason
        });
        delete lastActive[String(tab.id)];
        closedCount += 1;
        activeChanged = true;
      } catch {}
    }

    const trimmedClosed = closed.slice(0, MAX_CLOSED);
    const updates = {
      lastSweep: { at: now, count: closedCount }
    };
    if (activeChanged) updates.lastActive = lastActive;
    if (closedCount > 0) updates.closed = trimmedClosed;

    await chrome.storage.local.set(updates);
    await updateBadge();
  } catch {}
}

async function handleGetState() {
  const { settings, lastActive, closed, lastSweep } = await getStorageData();
  const [allTabs, claudeGroupMap] = await Promise.all([
    chrome.tabs.query({}),
    getClaudeGroupMap()
  ]);
  const now = Date.now();
  let changed = false;
  const targetTabs = [];
  const groupStats = new Map();

  for (const tab of allTabs) {
    if (!isTargetTab(tab, settings, claudeGroupMap)) continue;
    const host = getHost(tab.url) || "브라우저 탭";
    const key = String(tab.id);
    if (!lastActive[key]) {
      lastActive[key] = { at: getInitialTabTimestamp(tab, now), url: tab.url || "" };
      changed = true;
    }
    const lastAt = tab.active ? now : lastActive[key].at;
    const idleMs = Math.max(0, now - lastAt);
    const groupObj =
      typeof tab.groupId === "number" && tab.groupId >= 0
        ? claudeGroupMap.get(tab.groupId)
        : null;
    const groupTitle = groupObj ? groupObj.title : "";

    if (groupObj) {
      if (!groupStats.has(groupObj.id)) {
        groupStats.set(groupObj.id, {
          id: groupObj.id,
          title: groupObj.title || "클로드 그룹",
          tabCount: 0,
          idleMs: Number.MAX_SAFE_INTEGER,
          hasActive: false
        });
      }
      const g = groupStats.get(groupObj.id);
      g.tabCount += 1;
      if (tab.active) g.hasActive = true;
      g.idleMs = Math.min(g.idleMs, idleMs);
    }

    targetTabs.push({
      id: tab.id,
      title: tab.title || tab.url || "제목 없음",
      url: tab.url || "",
      host,
      groupId: groupObj ? groupObj.id : -1,
      groupTitle,
      idleMs,
      active: Boolean(tab.active),
      pinned: Boolean(tab.pinned),
      audible: Boolean(tab.audible)
    });
  }

  const groups = Array.from(groupStats.values()).map((g) => ({
    ...g,
    idleMs: g.idleMs === Number.MAX_SAFE_INTEGER ? 0 : g.idleMs
  }));
  groups.sort((a, b) => b.idleMs - a.idleMs);

  if (changed) {
    await chrome.storage.local.set({ lastActive });
  }

  targetTabs.sort((a, b) => b.idleMs - a.idleMs);
  await updateBadge();

  return {
    ok: true,
    settings,
    groups,
    tabs: targetTabs,
    closed,
    lastSweep
  };
}

async function handleCloseGroup(groupId) {
  if (typeof groupId !== "number" || groupId < 0) {
    return { ok: false, error: "올바른 탭 그룹이 아닙니다." };
  }
  const { lastActive, closed } = await getStorageData();
  const tabs = await chrome.tabs.query({ groupId });
  let closedCount = 0;

  for (const tab of tabs) {
    if (typeof tab.id !== "number") continue;
    if (isProtectedTab(tab)) continue;
    try {
      await safeRemoveTab(tab);
      closed.unshift({
        title: tab.title || tab.url || "제목 없음",
        url: tab.url || "",
        at: Date.now(),
        reason: "그룹 정리"
      });
      delete lastActive[String(tab.id)];
      closedCount += 1;
    } catch {}
  }

  await chrome.storage.local.set({
    lastActive,
    closed: closed.slice(0, MAX_CLOSED),
    lastSweep: { at: Date.now(), count: closedCount }
  });
  await updateBadge();
  return { ok: true, closedCount };
}

async function handleCleanupNow() {
  const { settings, lastActive, closed } = await getStorageData();
  const [tabs, claudeGroupMap] = await Promise.all([
    chrome.tabs.query({}),
    getClaudeGroupMap()
  ]);
  let closedCount = 0;

  for (const tab of tabs) {
    if (!isTargetTab(tab, settings, claudeGroupMap)) continue;
    if (isProtectedTab(tab)) continue;
    try {
      await safeRemoveTab(tab);
      closed.unshift({
        title: tab.title || tab.url || "제목 없음",
        url: tab.url || "",
        at: Date.now(),
        reason: "방치"
      });
      delete lastActive[String(tab.id)];
      closedCount += 1;
    } catch {}
  }

  await chrome.storage.local.set({
    lastActive,
    closed: closed.slice(0, MAX_CLOSED),
    lastSweep: { at: Date.now(), count: closedCount }
  });
  await updateBadge();

  return { ok: true, closedCount };
}

async function handleReopen(index) {
  const { closed } = await getStorageData();
  if (typeof index !== "number" || index < 0 || index >= closed.length) {
    return { ok: false, error: "되살릴 탭을 찾을 수 없습니다." };
  }
  const target = closed[index];
  if (!target || !target.url) {
    return { ok: false, error: "유효한 URL이 아닙니다." };
  }
  await chrome.tabs.create({ url: target.url, active: true });
  closed.splice(index, 1);
  await chrome.storage.local.set({ closed });
  return { ok: true };
}

async function handleSaveSettings(patch) {
  const { settings } = await getStorageData();
  const next = { ...settings };
  if (patch && typeof patch === "object") {
    if (typeof patch.enabled === "boolean") {
      next.enabled = patch.enabled;
    }
    if (ALLOWED_IDLE_MINUTES.includes(Number(patch.idleMinutes))) {
      next.idleMinutes = Number(patch.idleMinutes);
    }
    if (typeof patch.closeDuplicates === "boolean") {
      next.closeDuplicates = patch.closeDuplicates;
    }
    if (typeof patch.autoMergeGroups === "boolean") {
      next.autoMergeGroups = patch.autoMergeGroups;
    }
    if (Array.isArray(patch.domains)) {
      next.domains = Array.from(
        new Set(patch.domains.map(normalizeDomain).filter(Boolean))
      );
    }
  }
  await chrome.storage.local.set({ settings: next });
  await updateBadge();
  return { ok: true, settings: next };
}

async function handleAddDomain(domain) {
  const normalized = normalizeDomain(domain);
  if (!normalized) {
    return { ok: false, error: "올바른 도메인을 입력해 주세요." };
  }
  const { settings } = await getStorageData();
  if (!settings.domains.includes(normalized)) {
    settings.domains.push(normalized);
    await chrome.storage.local.set({ settings });
    await seedExistingTargetTabs();
    await updateBadge();
  }
  return { ok: true, settings };
}

async function handleRemoveDomain(domain) {
  const normalized = normalizeDomain(domain);
  const { settings } = await getStorageData();
  settings.domains = settings.domains.filter((d) => d !== normalized);
  await chrome.storage.local.set({ settings });
  await updateBadge();
  return { ok: true, settings };
}

chrome.runtime.onInstalled.addListener(async () => {
  try {
    const { settings } = await getStorageData();
    await chrome.storage.local.set({ settings });
    await ensureAlarm();
    if (settings.autoMergeGroups) {
      await mergeClaudeGroups();
    }
    await seedExistingTargetTabs();
    await runSweep();
  } catch {}
});

chrome.runtime.onStartup.addListener(async () => {
  try {
    const { settings } = await getStorageData();
    await ensureAlarm();
    if (settings.autoMergeGroups) {
      await mergeClaudeGroups();
    }
    await seedExistingTargetTabs();
    await runSweep();
  } catch {}
});

let mergeTimer = null;
function scheduleGroupMerge() {
  if (mergeTimer) clearTimeout(mergeTimer);
  mergeTimer = setTimeout(async () => {
    try {
      const { settings } = await getStorageData();
      if (settings.autoMergeGroups) {
        await mergeClaudeGroups();
        await updateBadge();
      }
    } catch {}
  }, 400);
}

if (chrome.tabGroups) {
  chrome.tabGroups.onCreated?.addListener((group) => {
    if (isClaudeGroup(group)) scheduleGroupMerge();
  });
  chrome.tabGroups.onUpdated?.addListener((group) => {
    if (isClaudeGroup(group)) scheduleGroupMerge();
  });
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) {
    runSweep();
  }
});

chrome.tabs.onActivated.addListener(async (activeInfo) => {
  try {
    const tab = await chrome.tabs.get(activeInfo.tabId);
    await recordTabActivity(activeInfo.tabId, tab.url || "");
    await updateBadge();
  } catch {}
});

chrome.tabs.onCreated.addListener(async (tab) => {
  try {
    if (typeof tab.id === "number") {
      await recordTabActivity(tab.id, tab.url || tab.pendingUrl || "");
      await updateBadge();
    }
  } catch {}
});

chrome.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
  try {
    if (changeInfo.url || changeInfo.status) {
      await recordTabActivity(tabId, changeInfo.url || tab.url || "");
      await updateBadge();
    }
  } catch {}
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  try {
    const { lastActive } = await getStorageData();
    const key = String(tabId);
    if (key in lastActive) {
      delete lastActive[key];
      await chrome.storage.local.set({ lastActive });
    }
    await updateBadge();
  } catch {}
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  (async () => {
    try {
      if (!message || typeof message.type !== "string") {
        sendResponse({ ok: false, error: "잘못된 요청입니다." });
        return;
      }
      switch (message.type) {
        case "getState":
          sendResponse(await handleGetState());
          return;
        case "cleanupNow":
          sendResponse(await handleCleanupNow());
          return;
        case "mergeGroups": {
          const result = await mergeClaudeGroups();
          await updateBadge();
          sendResponse({ ok: true, mergedCount: result.mergedCount });
          return;
        }
        case "closeGroup":
          sendResponse(await handleCloseGroup(message.groupId));
          return;
        case "reopen":
          sendResponse(await handleReopen(message.index));
          return;
        case "saveSettings":
          sendResponse(await handleSaveSettings(message.patch));
          return;
        case "addDomain":
          sendResponse(await handleAddDomain(message.domain));
          return;
        case "removeDomain":
          sendResponse(await handleRemoveDomain(message.domain));
          return;
        default:
          sendResponse({ ok: false, error: "알 수 없는 요청입니다." });
      }
    } catch (err) {
      sendResponse({
        ok: false,
        error: err && err.message ? err.message : "요청 처리 중 오류가 발생했습니다."
      });
    }
  })();
  return true;
});