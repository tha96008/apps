const enabledToggle = document.getElementById("enabledToggle");
const statusBanner = document.getElementById("statusBanner");
const errorBanner = document.getElementById("errorBanner");
const summaryText = document.getElementById("summaryText");
const tabList = document.getElementById("tabList");
const mergeGroupsBtn = document.getElementById("mergeGroupsBtn");
const cleanupNowBtn = document.getElementById("cleanupNowBtn");
const idleSelect = document.getElementById("idleSelect");
const duplicateToggle = document.getElementById("duplicateToggle");
const autoMergeToggle = document.getElementById("autoMergeToggle");
const domainChips = document.getElementById("domainChips");
const domainInput = document.getElementById("domainInput");
const addDomainBtn = document.getElementById("addDomainBtn");
const closedList = document.getElementById("closedList");

let statusTimer = null;

function showError(message) {
  errorBanner.textContent = message || "작업 중 오류가 발생했습니다.";
  errorBanner.classList.remove("hidden");
}

function clearError() {
  errorBanner.textContent = "";
  errorBanner.classList.add("hidden");
}

function showStatus(message) {
  clearTimeout(statusTimer);
  statusBanner.textContent = message;
  statusBanner.classList.remove("hidden");
  statusTimer = setTimeout(() => {
    statusBanner.classList.add("hidden");
  }, 3000);
}

async function sendMessage(payload) {
  if (
    typeof chrome === "undefined" ||
    !chrome.runtime ||
    typeof chrome.runtime.sendMessage !== "function"
  ) {
    showError(
      "크롬 주소창 오른쪽 퍼즐 아이콘(🧩)에서 '클로드 탭 청소기'를 눌러 열어주세요. (파일을 직접 열면 크롬 탭에 접근할 수 없습니다)"
    );
    return null;
  }
  try {
    const response = await chrome.runtime.sendMessage(payload);
    if (!response || !response.ok) {
      throw new Error(response?.error || "요청을 처리하지 못했습니다.");
    }
    clearError();
    return response;
  } catch (err) {
    showError(err?.message || "확장프로그램과 통신하지 못했습니다.");
    return null;
  }
}

function formatIdleMinutes(ms) {
  const minutes = Math.floor(ms / 60000);
  if (minutes < 1) return "방금 전";
  if (minutes < 60) return `${minutes}분 전`;
  const hours = Math.floor(minutes / 60);
  const rem = minutes % 60;
  return rem > 0 ? `${hours}시간 ${rem}분 전` : `${hours}시간 전`;
}

function formatThresholdLabel(minutes) {
  if (minutes >= 60 && minutes % 60 === 0) {
    return `${minutes / 60}시간`;
  }
  return `${minutes}분`;
}

function renderTabs(tabs, idleMinutes, groups = []) {
  tabList.textContent = "";
  const thresholdMs = idleMinutes * 60 * 1000;
  const staleCount = tabs.filter(
    (tab) => !tab.active && !tab.pinned && !tab.audible && tab.idleMs >= thresholdMs
  ).length;

  const groupPrefix = groups.length > 0 ? `클로드 그룹 ${groups.length}개 · ` : "";
  summaryText.textContent = `${groupPrefix}대상 탭 ${tabs.length}개 · ${formatThresholdLabel(idleMinutes)} 넘게 방치 ${staleCount}개`;

  if (tabs.length === 0 && groups.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "지금은 정리할 탭이 없습니다";
    tabList.appendChild(empty);
    return;
  }

  for (const group of groups) {
    const row = document.createElement("div");
    row.className = "tab-row";

    const info = document.createElement("div");
    info.className = "tab-info";

    const titleEl = document.createElement("div");
    titleEl.className = "tab-title";
    titleEl.textContent = `📁 ${group.title}`;

    const metaEl = document.createElement("div");
    metaEl.className = "tab-meta";
    const statusText = group.hasActive ? "사용 중 포함" : formatIdleMinutes(group.idleMs);
    metaEl.textContent = `탭 ${group.tabCount}개 · ${statusText}`;

    info.appendChild(titleEl);
    info.appendChild(metaEl);

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "icon-btn";
    closeBtn.textContent = "×";
    closeBtn.setAttribute("aria-label", `${group.title} 그룹 닫기`);
    closeBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const res = await sendMessage({ type: "closeGroup", groupId: group.id });
      if (res) {
        showStatus(`${res.closedCount}개 탭을 정리했습니다`);
        await loadState();
      }
    });

    row.appendChild(info);
    row.appendChild(closeBtn);
    tabList.appendChild(row);
  }

  const standaloneTabs = groups.length > 0 ? tabs.filter((t) => t.groupId < 0) : tabs;

  for (const tab of standaloneTabs) {
    const row = document.createElement("div");
    row.className = "tab-row";
    row.tabIndex = 0;
    row.setAttribute("role", "button");
    row.setAttribute("aria-label", `${tab.title} 탭으로 이동`);

    const info = document.createElement("div");
    info.className = "tab-info";

    const titleEl = document.createElement("div");
    titleEl.className = "tab-title";
    titleEl.textContent = tab.title;

    const metaEl = document.createElement("div");
    metaEl.className = "tab-meta";
    const flags = [];
    if (tab.active) flags.push("현재 탭");
    if (tab.pinned) flags.push("고정");
    if (tab.audible) flags.push("재생 중");
    const statusText = flags.length > 0 ? flags.join(" · ") : formatIdleMinutes(tab.idleMs);
    metaEl.textContent = `${tab.host} · ${statusText}`;

    info.appendChild(titleEl);
    info.appendChild(metaEl);

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "icon-btn";
    closeBtn.textContent = "×";
    closeBtn.setAttribute("aria-label", `${tab.title} 탭 닫기`);

    closeBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      try {
        await chrome.tabs.remove(tab.id);
        await loadState();
      } catch {
        showError("탭을 닫지 못했습니다.");
      }
    });

    const activateTab = async () => {
      try {
        await chrome.tabs.update(tab.id, { active: true });
        window.close();
      } catch {
        showError("탭으로 이동하지 못했습니다.");
      }
    };

    row.addEventListener("click", activateTab);
    row.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        activateTab();
      }
    });

    row.appendChild(info);
    row.appendChild(closeBtn);
    tabList.appendChild(row);
  }
}

function renderDomains(domains) {
  domainChips.textContent = "";
  for (const domain of domains) {
    const chip = document.createElement("span");
    chip.className = "chip";

    const label = document.createElement("span");
    label.className = "chip-text";
    label.textContent = domain;

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "chip-remove";
    removeBtn.textContent = "×";
    removeBtn.setAttribute("aria-label", `${domain} 도메인 삭제`);
    removeBtn.addEventListener("click", async () => {
      const res = await sendMessage({ type: "removeDomain", domain });
      if (res) await loadState();
    });

    chip.appendChild(label);
    chip.appendChild(removeBtn);
    domainChips.appendChild(chip);
  }
}

function renderClosed(closed) {
  closedList.textContent = "";
  const items = closed.slice(0, 5);

  if (items.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "최근 정리된 탭이 없습니다";
    closedList.appendChild(empty);
    return;
  }

  items.forEach((item, index) => {
    const row = document.createElement("div");
    row.className = "closed-row";

    const titleEl = document.createElement("div");
    titleEl.className = "closed-title";
    titleEl.textContent = item.title || item.url;
    titleEl.title = item.url || "";

    const reopenBtn = document.createElement("button");
    reopenBtn.type = "button";
    reopenBtn.className = "reopen-btn";
    reopenBtn.textContent = "되살리기";
    reopenBtn.setAttribute("aria-label", `${item.title || item.url} 탭 되살리기`);
    reopenBtn.addEventListener("click", async () => {
      const res = await sendMessage({ type: "reopen", index });
      if (res) await loadState();
    });

    row.appendChild(titleEl);
    row.appendChild(reopenBtn);
    closedList.appendChild(row);
  });
}

function renderState(state) {
  const { settings, groups = [], tabs = [], closed = [] } = state;
  enabledToggle.checked = Boolean(settings.enabled);
  idleSelect.value = String(settings.idleMinutes);
  duplicateToggle.checked = Boolean(settings.closeDuplicates);
  autoMergeToggle.checked = Boolean(settings.autoMergeGroups);
  renderTabs(tabs, settings.idleMinutes, groups);
  renderDomains(settings.domains);
  renderClosed(closed);
}

async function loadState() {
  const state = await sendMessage({ type: "getState" });
  if (state) {
    renderState(state);
  }
}

async function handleAddDomain() {
  const value = domainInput.value.trim();
  if (!value) return;
  const res = await sendMessage({ type: "addDomain", domain: value });
  if (res) {
    domainInput.value = "";
    await loadState();
  }
}

enabledToggle.addEventListener("change", async () => {
  const res = await sendMessage({
    type: "saveSettings",
    patch: { enabled: enabledToggle.checked }
  });
  if (res) await loadState();
});

idleSelect.addEventListener("change", async () => {
  const res = await sendMessage({
    type: "saveSettings",
    patch: { idleMinutes: Number(idleSelect.value) }
  });
  if (res) await loadState();
});

duplicateToggle.addEventListener("change", async () => {
  const res = await sendMessage({
    type: "saveSettings",
    patch: { closeDuplicates: duplicateToggle.checked }
  });
  if (res) await loadState();
});

autoMergeToggle.addEventListener("change", async () => {
  const res = await sendMessage({
    type: "saveSettings",
    patch: { autoMergeGroups: autoMergeToggle.checked }
  });
  if (res) {
    if (autoMergeToggle.checked) {
      await sendMessage({ type: "mergeGroups" });
    }
    await loadState();
  }
});

mergeGroupsBtn.addEventListener("click", async () => {
  mergeGroupsBtn.disabled = true;
  const res = await sendMessage({ type: "mergeGroups" });
  mergeGroupsBtn.disabled = false;
  if (res) {
    showStatus(
      res.mergedCount > 0
        ? `${res.mergedCount}개 그룹을 '✅ Claude' 하나로 합쳤습니다`
        : "이미 하나로 모여 있거나 합칠 그룹이 없습니다"
    );
    await loadState();
  }
});

addDomainBtn.addEventListener("click", handleAddDomain);

domainInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    handleAddDomain();
  }
});

cleanupNowBtn.addEventListener("click", async () => {
  cleanupNowBtn.disabled = true;
  const res = await sendMessage({ type: "cleanupNow" });
  cleanupNowBtn.disabled = false;
  if (res) {
    showStatus(`${res.closedCount}개 탭을 정리했습니다`);
    await loadState();
  }
});

loadState();