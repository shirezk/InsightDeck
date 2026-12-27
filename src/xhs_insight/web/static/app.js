(function () {
  "use strict";

  const $ = (selector, root) => (root || document).querySelector(selector);
  const $$ = (selector, root) => Array.from((root || document).querySelectorAll(selector));

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function toast(message, tone) {
    const stack = $("#toastStack");
    if (!stack) return;
    const node = document.createElement("div");
    node.className = "toast" + (tone === "error" ? " is-error" : tone === "ok" ? " is-ok" : "");
    node.textContent = message;
    stack.appendChild(node);
    window.setTimeout(() => node.remove(), 4200);
  }

  async function api(url, options) {
    const response = await fetch(url, options || {});
    const text = await response.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch (error) {
      data = { detail: text };
    }
    if (!response.ok) {
      let detail = data && data.detail;
      if (Array.isArray(detail)) {
        detail = detail.map((item) => item.msg || JSON.stringify(item)).join("；");
      }
      if (!detail && data && data.message) detail = data.message;
      if (!detail && data && Array.isArray(data.errors)) {
        detail = data.errors
          .map((item) => (item && (item.message || item.msg || item.code)) || "")
          .filter(Boolean)
          .join("；");
      }
      const error = new Error(detail || `请求失败（${response.status}）`);
      error.status = response.status;
      error.data = data;
      throw error;
    }
    return data;
  }

  /* ---------- sidebar ---------- */

  const menuToggle = $("#menuToggle");
  const sidebarScrim = $("#sidebarScrim");
  function closeSidebar() {
    document.body.classList.remove("sidebar-open");
    if (sidebarScrim) sidebarScrim.hidden = true;
    if (menuToggle) menuToggle.setAttribute("aria-expanded", "false");
  }
  if (menuToggle) {
    menuToggle.addEventListener("click", () => {
      const open = document.body.classList.toggle("sidebar-open");
      if (sidebarScrim) sidebarScrim.hidden = !open;
      menuToggle.setAttribute("aria-expanded", String(open));
    });
  }
  if (sidebarScrim) sidebarScrim.addEventListener("click", closeSidebar);
  $$(".nav-item").forEach((item) => item.addEventListener("click", closeSidebar));
  /* ---------- dropdown menus & back-to-top ---------- */

  const menus = $$("details.menu");
  menus.forEach((menu) => {
    menu.addEventListener("toggle", () => {
      if (!menu.open) return;
      menus.forEach((other) => {
        if (other !== menu) other.open = false;
      });
    });
  });
  document.addEventListener("click", (event) => {
    const menuItem = event.target.closest("details.menu .menu-item");
    if (menuItem) {
      const owner = menuItem.closest("details.menu");
      if (owner) window.setTimeout(() => { owner.open = false; }, 0);
      return;
    }
    if (!event.target.closest("details.menu")) {
      menus.forEach((menu) => { menu.open = false; });
    }
  });

  const backToTop = $("#backToTop");
  if (backToTop) {
    const syncBackToTop = () => { backToTop.hidden = window.scrollY < 480; };
    window.addEventListener("scroll", syncBackToTop, { passive: true });
    syncBackToTop();
    backToTop.addEventListener("click", () => window.scrollTo({ top: 0, behavior: "smooth" }));
  }

  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeSidebar();
      menus.forEach((menu) => { menu.open = false; });
    }
  });

  /* ---------- shared clicks ---------- */

  document.addEventListener("click", async (event) => {
    const copyUrl = event.target.closest("[data-copy-url]");
    const copyBtn = event.target.closest("[data-copy]");
    if (!copyUrl && !copyBtn) return;
    let text = "";
    let message = "任务 ID 已复制";
    if (copyUrl) {
      const rawUrl = copyUrl.getAttribute("data-copy-url") || "";
      try {
        text = new URL(rawUrl, window.location.origin).href;
      } catch (error) {
        text = rawUrl;
      }
      message = copyUrl.getAttribute("data-copy-message") || "链接已复制";
    } else {
      text = copyBtn.getAttribute("data-copy") || "";
      message = copyBtn.getAttribute("data-copy-message") || message;
    }
    try {
      await navigator.clipboard.writeText(text);
      toast(message, "ok");
    } catch (error) {
      toast("复制失败，请手动选择文本", "error");
    }
  });

  const printBtn = $("#printReport");
  if (printBtn) printBtn.addEventListener("click", () => window.print());
  const refreshHealth = $("#refreshHealth");
  if (refreshHealth) refreshHealth.addEventListener("click", () => window.location.reload());

  /* ---------- pain point feedback ---------- */

  $$("[data-pain-feedback]").forEach((button) => {
    button.addEventListener("click", async () => {
      const taskId = button.getAttribute("data-task-id");
      const rank = button.getAttribute("data-pain-rank");
      const verdict = button.getAttribute("data-pain-verdict");
      const active = button.classList.contains("is-active");
      button.disabled = true;
      try {
        let result;
        if (active) {
          result = await api(
            `/api/tasks/${encodeURIComponent(taskId)}/feedback/${encodeURIComponent(rank)}`,
            { method: "DELETE" }
          );
          toast("已清除痛点反馈", "ok");
        } else {
          result = await api(`/api/tasks/${encodeURIComponent(taskId)}/feedback`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              pain_rank: Number(rank),
              verdict,
              pain_title: button.getAttribute("data-pain-title") || "",
            }),
          });
          toast(verdict === "useful" ? "已标记为有用" : "已标记为无用", "ok");
        }
        const group = button.closest(".pain-feedback") || button.parentElement;
        if (group) {
          $$("[data-pain-feedback]", group).forEach((el) => {
            const on = !active && el.getAttribute("data-pain-verdict") === verdict;
            el.classList.toggle("is-active", on);
            el.setAttribute("aria-pressed", on ? "true" : "false");
          });
        }
        const summary = $("#feedbackSummary");
        if (summary && result && result.counts) {
          summary.setAttribute("data-useful", result.counts.useful);
          summary.setAttribute("data-useless", result.counts.useless);
          summary.innerHTML = `人工反馈：有用 <strong>${result.counts.useful}</strong> · 无用 <strong>${result.counts.useless}</strong>（点击痛点旁按钮标记，将按提示词版本汇总到用量页）`;
        }
      } catch (error) {
        toast(error.message, "error");
      } finally {
        button.disabled = false;
      }
    });
  });

  /* ---------- report template interactions ---------- */

  document.addEventListener("click", async (event) => {
    const evidenceToggle = event.target.closest("[data-evidence-toggle]");
    if (evidenceToggle) {
      const itemKey = evidenceToggle.getAttribute("data-evidence-toggle") || "";
      const panelId = evidenceToggle.getAttribute("aria-controls") || "";
      let panel = panelId ? document.getElementById(panelId) : null;
      if (!panel) {
        panel = $$("[data-evidence-panel]").find(
          (node) => node.getAttribute("data-evidence-panel") === itemKey
        ) || null;
      }
      if (!panel) return;
      const expanded = panel.hidden;
      panel.hidden = !expanded;
      evidenceToggle.setAttribute("aria-expanded", expanded ? "true" : "false");
      evidenceToggle.textContent = expanded ? "收起证据" : "查看证据";
      return;
    }
    const feedbackBtn = event.target.closest("[data-feedback-verdict]");
    if (!feedbackBtn) return;
    const group = feedbackBtn.closest(".pain-feedback") || feedbackBtn.parentElement;
    if (group && group.getAttribute("data-feedback-busy") === "1") return;
    if (feedbackBtn.disabled) return;
    const taskId = feedbackBtn.getAttribute("data-task-id") || "";
    const itemKey = feedbackBtn.getAttribute("data-item-key") || "";
    const verdict = feedbackBtn.getAttribute("data-feedback-verdict") || "";
    if (!taskId || !itemKey || (verdict !== "useful" && verdict !== "useless")) return;
    const buttons = group ? $$("[data-feedback-verdict]", group) : [feedbackBtn];
    const wasActive = feedbackBtn.classList.contains("is-active") ||
      feedbackBtn.getAttribute("aria-pressed") === "true";
    const previousStates = buttons.map((el) => ({
      el,
      active: el.classList.contains("is-active"),
      pressed: el.getAttribute("aria-pressed") || "false",
    }));
    if (group) group.setAttribute("data-feedback-busy", "1");
    buttons.forEach((el) => { el.disabled = true; });
    try {
      if (wasActive) {
        await api(
          `/api/tasks/${encodeURIComponent(taskId)}/finding-feedback/${encodeURIComponent(itemKey)}`,
          { method: "DELETE" }
        );
        toast("已取消反馈", "ok");
      } else {
        const body = { item_key: itemKey, verdict };
        const findingId = feedbackBtn.getAttribute("data-finding-id");
        if (findingId && /^\d+$/.test(findingId)) body.finding_id = Number(findingId);
        await api(`/api/tasks/${encodeURIComponent(taskId)}/finding-feedback`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        toast(verdict === "useful" ? "已标记为有用" : "已标记为无用", "ok");
      }
      const nextVerdict = wasActive ? null : verdict;
      buttons.forEach((el) => {
        const on = Boolean(nextVerdict) && el.getAttribute("data-feedback-verdict") === nextVerdict;
        el.classList.toggle("is-active", on);
        el.setAttribute("aria-pressed", on ? "true" : "false");
      });
    } catch (error) {
      previousStates.forEach((state) => {
        state.el.classList.toggle("is-active", state.active);
        state.el.setAttribute("aria-pressed", state.pressed);
      });
      toast(errorMessage(error) || "反馈提交失败", "error");
    } finally {
      buttons.forEach((el) => { el.disabled = false; });
      if (group) group.removeAttribute("data-feedback-busy");
    }
  });

  /* ---------- data view tag filter ---------- */

  const dataTagFilter = $("#dataTagFilter");
  if (dataTagFilter) {
    const tagForm = dataTagFilter.closest("form");
    const tagTypeInput = $("#dataTagType");
    const tagValueInput = $("#dataTagValue");
    const syncTagInputs = () => {
      const option = dataTagFilter.options[dataTagFilter.selectedIndex];
      const active = Boolean(option && option.value !== "");
      if (tagTypeInput) tagTypeInput.value = active ? (option.getAttribute("data-tag-type") || "") : "";
      if (tagValueInput) tagValueInput.value = active ? (option.getAttribute("data-tag-value") || "") : "";
    };
    dataTagFilter.addEventListener("change", syncTagInputs);
    if (tagForm) tagForm.addEventListener("submit", syncTagInputs);
    syncTagInputs();
  }

  /* ---------- health login status ---------- */

  const loginStatusBadges = $$("[data-login-status]");
  const loginStatusTones = { ok: "ok", auth_required: "warn", unavailable: "danger", disabled: "quiet" };

  async function loadLoginStatus(refresh) {
    if (!loginStatusBadges.length) return;
    try {
      const url = "/api/health/login-status" + (refresh ? "?refresh=1" : "");
      const data = await api(url);
      (data.sources || []).forEach((row) => {
        const badge = document.querySelector(`[data-login-status="${row.source_id}"]`);
        const detail = document.querySelector(`[data-login-detail="${row.source_id}"]`);
        if (badge) {
          const tone = loginStatusTones[row.status] || "quiet";
          badge.className = `status-pill tone-${tone}`;
          badge.innerHTML = `<span class="dot"></span>${escapeHtml(row.label || row.status)}`;
          if (row.detail) badge.title = row.detail;
        }
        if (detail) detail.textContent = row.detail || "";
      });
    } catch (error) {
      loginStatusBadges.forEach((badge) => {
        const sourceId = badge.getAttribute("data-login-status");
        const detail = document.querySelector(`[data-login-detail="${sourceId}"]`);
        badge.className = "status-pill tone-warn";
        badge.innerHTML = '<span class="dot"></span>检查失败';
        badge.title = error.message || "登录状态检查失败";
        if (detail && !detail.textContent) {
          detail.textContent = "登录状态检查失败，可点击“检查登录状态”重试";
        }
      });
      throw error;
    }
  }

  if (loginStatusBadges.length) {
    loadLoginStatus(false).catch(() => {});
    const checkLoginStatus = $("#checkLoginStatus");
    if (checkLoginStatus) {
      checkLoginStatus.addEventListener("click", async () => {
        const original = checkLoginStatus.textContent;
        checkLoginStatus.disabled = true;
        checkLoginStatus.textContent = "检查中…";
        try {
          await loadLoginStatus(true);
        } catch (error) {
          toast(error.message || "登录状态检查失败", "error");
        } finally {
          checkLoginStatus.disabled = false;
          checkLoginStatus.textContent = original;
        }
      });
    }
  }

  /* ---------- managed MCP process ---------- */

  $$("[data-process-action]").forEach((button) => {
    button.addEventListener("click", async () => {
      const sourceId = button.getAttribute("data-process-source");
      const action = button.getAttribute("data-process-action");
      const labels = { start: "启动", stop: "停止", restart: "重启" };
      if (action === "stop" && !window.confirm(`确认停止本机 MCP 进程 ${sourceId}？`)) return;
      const original = button.textContent;
      button.disabled = true;
      button.textContent = `${labels[action] || "处理"}中…`;
      try {
        await api(`/api/sources/${encodeURIComponent(sourceId)}/process/${action}`, { method: "POST" });
        toast(`MCP 进程已${labels[action] || "更新"}`, "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        toast(error.message, "error");
        button.disabled = false;
        button.textContent = original;
      }
    });
  });

  /* ---------- QR login ---------- */

  const qrPollTimers = {};

  function stopQrPolling(sourceId) {
    if (qrPollTimers[sourceId]) {
      window.clearTimeout(qrPollTimers[sourceId]);
      delete qrPollTimers[sourceId];
    }
  }

  function setQrMessage(sourceId, text) {
    const el = document.querySelector(`[data-qr-message="${sourceId}"]`);
    if (el) el.textContent = text;
  }

  function showQrPanel(sourceId, payload) {
    const panel = document.querySelector(`[data-qr-panel="${sourceId}"]`);
    const image = document.querySelector(`[data-qr-image="${sourceId}"]`);
    if (panel) panel.hidden = false;
    const hasImage = Boolean(payload && payload.image);
    const isWindow = Boolean(payload && (payload.mode === "browser_window" || !hasImage));
    if (panel) {
      panel.classList.toggle("is-window", isWindow);
      const title = panel.querySelector(`[data-qr-title="${sourceId}"]`);
      if (title) title.textContent = isWindow ? "浏览器登录窗口" : "扫码登录";
    }
    if (image) {
      if (hasImage) {
        image.src = payload.image;
        image.alt = `${sourceId} 登录二维码`;
        image.hidden = false;
      } else {
        image.removeAttribute("src");
        image.hidden = true;
      }
    }
    setQrMessage(
      sourceId,
      (payload && payload.message) ||
        (isWindow ? "已打开浏览器登录窗口，请在窗口内完成登录" : "请使用对应 App 扫码登录")
    );
  }

  function scheduleQrPoll(sourceId) {
    stopQrPolling(sourceId);
    qrPollTimers[sourceId] = window.setTimeout(async () => {
      try {
        const data = await api(`/api/sources/${encodeURIComponent(sourceId)}/login-qr/status`);
        if (data.status === "pending") {
          setQrMessage(sourceId, data.message || "等待扫码并在手机上确认…");
          scheduleQrPoll(sourceId);
          return;
        }
        if (data.status === "ok") {
          setQrMessage(sourceId, data.message || "登录成功");
          toast(data.message || "登录成功", "ok");
          window.setTimeout(() => window.location.reload(), 700);
          return;
        }
        if (data.status === "expired" || data.status === "no_session" || data.status === "error") {
          setQrMessage(sourceId, data.message || "登录会话已结束，请刷新二维码");
          if (data.status === "error") toast(data.message || "登录状态检查失败", "error");
          return;
        }
        scheduleQrPoll(sourceId);
      } catch (error) {
        setQrMessage(sourceId, error.message);
        toast(error.message, "error");
      }
    }, 2500);
  }

  async function requestLoginQr(sourceId) {
    stopQrPolling(sourceId);
    const button = document.querySelector(`[data-login-qr="${sourceId}"]`);
    let original = "扫码登录";
    if (button) {
      original = button.textContent;
      button.disabled = true;
      button.textContent = "准备登录…";
    }
    const panel = document.querySelector(`[data-qr-panel="${sourceId}"]`);
    if (panel) panel.hidden = false;
    setQrMessage(sourceId, "正在准备登录…");
    try {
      const data = await api(`/api/sources/${encodeURIComponent(sourceId)}/login-qr`, { method: "POST" });
      if (data.status === "already_logged_in") {
        if (panel) panel.hidden = true;
        toast(data.message || "已登录，无需扫码", "ok");
        await loadLoginStatus(true);
        return;
      }
      showQrPanel(sourceId, data);
      scheduleQrPoll(sourceId);
    } catch (error) {
      setQrMessage(sourceId, error.message);
      toast(error.message, "error");
    } finally {
      if (button) {
        button.disabled = false;
        button.textContent = original;
      }
    }
  }

  $$("[data-login-qr]").forEach((button) => {
    button.addEventListener("click", () => requestLoginQr(button.getAttribute("data-login-qr")));
  });
  $$("[data-qr-refresh]").forEach((button) => {
    button.addEventListener("click", () => requestLoginQr(button.getAttribute("data-qr-refresh")));
  });
  $$("[data-qr-cancel]").forEach((button) => {
    button.addEventListener("click", async () => {
      const sourceId = button.getAttribute("data-qr-cancel");
      stopQrPolling(sourceId);
      const panel = document.querySelector(`[data-qr-panel="${sourceId}"]`);
      if (panel) panel.hidden = true;
      try {
        await api(`/api/sources/${encodeURIComponent(sourceId)}/login-qr`, { method: "DELETE" });
      } catch (error) {
        /* 收起面板不依赖会话清理成功 */
      }
    });
  });

  /* ---------- dashboard platform status ---------- */

  const dashboardPlatformEls = $$("[data-dashboard-platform]");
  if (dashboardPlatformEls.length) {
    api("/api/health/login-status")
      .then((data) => {
        const rank = { ok: 3, auth_required: 2, unavailable: 1 };
        const labels = { ok: "登录正常", auth_required: "需要登录", unavailable: "不可用" };
        const tones = { ok: "ok", auth_required: "warn", unavailable: "danger" };
        const byPlatform = {};
        (data.sources || []).forEach((row) => {
          if (!row.platform || row.type === "manual" || row.type === "fixture") return;
          const current = byPlatform[row.platform];
          if (!current || (rank[row.status] || 0) > (rank[current.status] || 0)) {
            byPlatform[row.platform] = row;
          }
        });
        dashboardPlatformEls.forEach((el) => {
          const platform = el.getAttribute("data-dashboard-platform");
          const row = byPlatform[platform];
          if (!row) {
            el.className = "status-pill tone-quiet";
            el.innerHTML = '<span class="dot"></span>未检查';
            return;
          }
          el.className = `status-pill tone-${tones[row.status] || "quiet"}`;
          el.innerHTML = `<span class="dot"></span>${escapeHtml(labels[row.status] || row.label || row.status)}`;
          if (row.detail) el.title = row.detail;
        });
      })
      .catch(() => {
        dashboardPlatformEls.forEach((el) => {
          el.className = "status-pill tone-quiet";
          el.innerHTML = '<span class="dot"></span>未检查';
        });
      });
  }

  /* ---------- shared template catalog & params ---------- */

  function readTemplateCatalog() {
    const node = document.getElementById("templateCatalog");
    if (!node) return {};
    try {
      const parsed = JSON.parse(node.textContent || "[]");
      const map = {};
      (Array.isArray(parsed) ? parsed : []).forEach((item) => {
        if (item && item.template_id) map[item.template_id] = item;
      });
      return map;
    } catch (error) {
      return {};
    }
  }

  const templateCatalog = readTemplateCatalog();

  function templateById(templateId) {
    return templateCatalog[templateId] || null;
  }

  function findTemplateGroup(container, templateId) {
    if (!container) return null;
    return $$("[data-template-params-for]", container).find(
      (node) => node.getAttribute("data-template-params-for") === templateId
    ) || null;
  }

  function findTemplateField(group, fieldName) {
    if (!group) return null;
    return $$("[data-template-field]", group).find(
      (node) => node.getAttribute("data-field-name") === fieldName
    ) || null;
  }

  function setFieldError(wrapper, message) {
    if (!wrapper) return;
    const node = wrapper.querySelector("[data-field-error]");
    wrapper.classList.toggle("has-error", Boolean(message));
    if (node) {
      node.textContent = message || "";
      node.hidden = !message;
    }
  }

  function clearTemplateErrors(container) {
    if (!container) return;
    $$("[data-template-field]", container).forEach((wrapper) => {
      setFieldError(wrapper, "");
    });
  }

  function normalizeListKey(value) {
    let text = String(value || "");
    try {
      text = text.normalize("NFKC");
    } catch (error) {
      /* 旧浏览器不支持 normalize 时退回普通比较 */
    }
    return text.replace(/\s+/g, "").toLowerCase();
  }

  function splitListInput(raw) {
    return String(raw || "")
      .split(/[\n,，、;；]+/)
      .map((item) => item.trim().replace(/\s+/g, " "))
      .filter(Boolean);
  }

  function formatFieldNumber(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return String(value);
    return Number.isInteger(number) ? String(number) : String(number);
  }

  function collectTemplateParams(container, templateId) {
    const template = templateById(templateId);
    const group = findTemplateGroup(container, templateId);
    const errors = [];
    const params = {};
    if (!group || !template) return { params, errors };
    clearTemplateErrors(group);
    const schema = template.input_schema || {};
    const specs = Array.isArray(schema.fields) ? schema.fields : [];
    specs.forEach((spec) => {
      const name = String(spec.name || "");
      if (!name) return;
      const wrapper = findTemplateField(group, name);
      if (!wrapper) return;
      const input = wrapper.querySelector('[data-role="template-input"]');
      if (!input) return;
      const label = spec.label || name;
      const type = spec.type;
      const required = Boolean(spec.required);
      let message = "";
      if (type === "string") {
        const cleaned = String(input.value || "").trim().replace(/\s+/g, " ");
        if (required && !cleaned) message = `${label}不能为空`;
        else if (spec.min_length != null && cleaned.length < spec.min_length) {
          message = `${label}长度不能少于 ${spec.min_length} 个字符`;
        } else if (spec.max_length != null && cleaned.length > spec.max_length) {
          message = `${label}长度不能超过 ${spec.max_length} 个字符`;
        }
        if (cleaned) params[name] = cleaned;
      } else if (type === "string_list") {
        const items = splitListInput(input.value);
        if (required && items.length === 0 && spec.min_items == null) {
          message = `${label}不能为空`;
        } else if (spec.min_items != null && items.length < spec.min_items) {
          message = `${label}至少需要 ${spec.min_items} 个`;
        } else if (spec.max_items != null && items.length > spec.max_items) {
          message = `${label}最多 ${spec.max_items} 个`;
        } else if (spec.unique) {
          const seen = new Set();
          for (const item of items) {
            const key = normalizeListKey(item);
            if (seen.has(key)) {
              message = `${label}不能包含重复项：${item}`;
              break;
            }
            seen.add(key);
          }
        }
        if (!message) {
          for (let index = 0; index < items.length; index += 1) {
            const item = items[index];
            if (spec.min_length != null && item.length < spec.min_length) {
              message = `${label}第 ${index + 1} 项长度不能少于 ${spec.min_length} 个字符`;
              break;
            }
            if (spec.max_length != null && item.length > spec.max_length) {
              message = `${label}第 ${index + 1} 项长度不能超过 ${spec.max_length} 个字符`;
              break;
            }
          }
        }
        if (items.length) params[name] = items;
      } else if (type === "number" || type === "integer") {
        const raw = String(input.value || "").trim();
        if (!raw) {
          if (required) message = `${label}不能为空`;
        } else {
          const number = Number(raw);
          if (!Number.isFinite(number)) {
            message = `${label}必须为${type === "integer" ? "整数" : "有效数字"}`;
          } else if (type === "integer" && !Number.isInteger(number)) {
            message = `${label}必须为整数`;
          } else if (spec.min != null && number < Number(spec.min)) {
            message = `${label}不能小于 ${formatFieldNumber(spec.min)}`;
          } else if (spec.max != null && number > Number(spec.max)) {
            message = `${label}不能大于 ${formatFieldNumber(spec.max)}`;
          } else {
            params[name] = type === "integer" ? Math.trunc(number) : number;
          }
        }
      } else if (type === "boolean") {
        params[name] = Boolean(input.checked);
      } else if (type === "enum") {
        const allowed = Array.isArray(spec.enum) ? spec.enum.map(String) : [];
        const cleaned = String(input.value || "").trim();
        if (!cleaned) {
          if (required) message = `${label}只能取：${allowed.join("、")}`;
        } else if (allowed.length && !allowed.includes(cleaned)) {
          message = `${label}只能取：${allowed.join("、")}`;
        } else {
          params[name] = cleaned;
        }
      }
      if (message) {
        errors.push({ field: name, message });
        setFieldError(wrapper, message);
      }
    });
    const rules = Array.isArray(schema.rules) ? schema.rules : [];
    rules.forEach((rule) => {
      if (!rule || rule.type !== "min_le_max") return;
      const minField = String(rule.min_field || "");
      const maxField = String(rule.max_field || "");
      if (!(minField in params) || !(maxField in params)) return;
      const minValue = Number(params[minField]);
      const maxValue = Number(params[maxField]);
      if (Number.isFinite(minValue) && Number.isFinite(maxValue) && minValue > maxValue) {
        const fieldName = String(rule.field || maxField);
        const message = String(rule.message || `${minField} 不能大于 ${maxField}`);
        errors.push({ field: fieldName, message });
        setFieldError(findTemplateField(group, fieldName), message);
      }
    });
    return { params, errors };
  }

  function applyServerTemplateErrors(container, templateId, error) {
    const data = error && error.data;
    const list = data && Array.isArray(data.errors) ? data.errors : [];
    if (!list.length) return [];
    const group = findTemplateGroup(container, templateId);
    if (!group) return [];
    const messages = [];
    list.forEach((item) => {
      const message = item && (item.message || item.msg || item.code);
      if (!message) return;
      messages.push(message);
      if (item.field) setFieldError(findTemplateField(group, item.field), message);
    });
    return messages;
  }

  function errorMessage(error) {
    const data = error && error.data;
    if (data && Array.isArray(data.errors) && data.errors.length) {
      const messages = data.errors
        .map((item) => item && (item.message || item.msg || item.code))
        .filter(Boolean);
      if (messages.length) return messages.join("；");
    }
    return (error && error.message) || "请求失败";
  }

  function updateTemplateGroups(container, templateId) {
    $$("[data-template-params-for]", container).forEach((group) => {
      group.hidden = group.getAttribute("data-template-params-for") !== templateId;
    });
  }

  /* ---------- dashboard launch ---------- */

  function readNumber(selector, fallback) {
    const el = $(selector);
    if (!el) return fallback;
    const value = Number.parseInt(el.value, 10);
    return Number.isNaN(value) ? fallback : value;
  }

  function checkRangeField(el, label, min, max, options) {
    if (!el) return null;
    const allowDecimal = Boolean(options && options.allowDecimal);
    const raw = String(el.value || "").trim();
    if (raw === "") {
      el.removeAttribute("aria-invalid");
      return null;
    }
    const value = Number(raw);
    let message = "";
    if (!Number.isFinite(value) || (!allowDecimal && !Number.isInteger(value))) {
      message = `${label}需填写 ${min}–${max} 之间的${allowDecimal ? "数字" : "整数"}（当前输入 ${raw}）`;
    } else if (value < min || value > max) {
      message = `${label}需在 ${min}–${max} 之间（当前输入 ${raw}），请调整后再提交`;
    }
    if (message) el.setAttribute("aria-invalid", "true");
    else el.removeAttribute("aria-invalid");
    return message ? { el, message } : null;
  }

  document.addEventListener("input", (event) => {
    const target = event.target;
    if (target && target.matches && target.matches('input[aria-invalid="true"]')) {
      target.removeAttribute("aria-invalid");
    }
  });

  const launchForm = $("#launchForm");
  if (launchForm) {
    const estimateEl = $("#launchEstimate");
    const errorBox = $("#launchError");
    const launchBtn = $("#launchBtn");
    const launchLabel = launchBtn ? $(".btn-label", launchBtn) : null;
    const templateHintText = $("#templateHint [data-template-hint-text]");
    const demoWarning = $("#templateDemoWarning");
    const templateSection = $("#templateSection");
    const templateParams = $("#templateParams");
    const templateRadios = $$('input[name="template_id"]', launchForm);
    const demoModeEl = $("#demoMode");
    const collectOnlyEl = $("#collectOnly");
    const sourceModeNew = $("#sourceModeNew");
    const sourceModeReuse = $("#sourceModeReuse");
    const reusePicker = $("#reusePicker");
    const reuseTaskSelect = $("#reuseTaskSelect");
    const noteEl = $("#launchNote");
    const initialNoteText = noteEl ? noteEl.textContent.trim() : "";
    const newOnlySections = $$("[data-new-collect-only]", launchForm);
    let submitting = false;
    let previousTemplateBeforeCollect = "";

    $$("[data-fill-keyword]").forEach((chip) => {
      chip.addEventListener("click", () => {
        const input = $("#keywordInput");
        if (!input) return;
        input.value = chip.getAttribute("data-fill-keyword") || "";
        input.focus();
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
    });

    function selectedTemplateId() {
      const checked = templateRadios.find((radio) => radio.checked);
      return checked ? checked.value : "pain_point";
    }

    function templateFieldValue(templateId, fieldName) {
      const group = findTemplateGroup(templateParams, templateId);
      const wrapper = group ? findTemplateField(group, fieldName) : null;
      const input = wrapper ? wrapper.querySelector('[data-role="template-input"]') : null;
      return input ? String(input.value || "").trim() : "";
    }

    function isReuseMode() {
      return Boolean(sourceModeReuse && sourceModeReuse.checked);
    }

    function templateIsDemoBlocked() {
      const template = templateById(selectedTemplateId());
      return Boolean(demoModeEl && demoModeEl.checked && template && template.supports_demo === false);
    }

    function updateTemplateUi() {
      const templateId = selectedTemplateId();
      updateTemplateGroups(templateParams, templateId);
      const template = templateById(templateId);
      if (templateHintText) {
        templateHintText.textContent = template
          ? `当前模板：${template.name} v${template.version} · 建议样本：${template.threshold_hint || "—"}`
          : `当前模板：${templateId}`;
      }
      const blocked = templateIsDemoBlocked();
      if (demoWarning) demoWarning.hidden = !blocked;
      if (launchForm) launchForm.setAttribute("data-demo-blocked", blocked ? "1" : "0");
    }

    function syncLaunchState() {
      const blocked = templateIsDemoBlocked();
      const reuseMissing = isReuseMode() && !(reuseTaskSelect && reuseTaskSelect.value);
      if (launchBtn) {
        launchBtn.disabled = Boolean(submitting || blocked || reuseMissing);
        launchBtn.setAttribute("aria-disabled", launchBtn.disabled ? "true" : "false");
      }
      if (launchLabel && !submitting) {
        launchLabel.textContent = isReuseMode() ? "开始分析" : "开始研究";
      }
    }

    function syncSourceUi() {
      const reuse = isReuseMode();
      if (reusePicker) reusePicker.hidden = !reuse;
      newOnlySections.forEach((section) => {
        section.hidden = reuse;
      });
      updateLaunchEstimate();
      syncLaunchState();
    }

    function syncCollectOnlyUi() {
      updateLaunchEstimate();
      updateTemplateUi();
      syncLaunchState();
    }

    function readQuotaValue(platformId, field) {
      const el = document.querySelector(`[data-quota-platform="${platformId}"][data-quota-field="${field}"]`);
      if (!el) return null;
      const raw = String(el.value || "").trim();
      if (!raw) return null;
      const value = Number(raw);
      return Number.isFinite(value) ? value : null;
    }

    function platformNotesLimit(platformId, fallback) {
      const value = readQuotaValue(platformId, "max_notes");
      return value !== null && value > 0 ? Math.round(value) : fallback;
    }

    function validateCollectionRanges() {
      const problems = [];
      if (isReuseMode()) return problems;
      [
        ["#maxNotes", "笔记上限", 1, 100, false],
        ["#maxTotalComments", "总评论上限", 0, 2000, false],
        ["#maxCommentsPerNote", "单篇评论上限", 0, 100, false],
      ].forEach(([selector, label, min, max, allowDecimal]) => {
        const problem = checkRangeField($(selector), label, min, max, { allowDecimal });
        if (problem) problems.push(problem);
      });
      const demoChecked = Boolean(demoModeEl && demoModeEl.checked);
      if (!demoChecked) {
        $$("[data-platform-check]:checked").forEach((check) => {
          const platformId = check.value;
          const platformCard = check.closest(".platform-check");
          const platformLabelEl = platformCard ? platformCard.querySelector(".platform-check-main") : null;
          const platformName = (platformLabelEl ? platformLabelEl.textContent : platformId).trim();
          const quotaRow = document.querySelector(`[data-quota-row="${platformId}"]`);
          if (!quotaRow) return;
          [
            ["max_notes", "笔记上限", 1, 100, false],
            ["max_comments_per_note", "单篇评论上限", 0, 100, false],
            ["min_quality_score", "质量分门槛", 0, 100, true],
          ].forEach(([field, label, min, max, allowDecimal]) => {
            const input = quotaRow.querySelector(`[data-quota-field="${field}"]`);
            const problem = checkRangeField(input, `${platformName}的${label}`, min, max, { allowDecimal });
            if (problem) problems.push(problem);
          });
        });
      }
      return problems;
    }

    function updateLaunchEstimate() {
      if (!estimateEl) return;
      if (isReuseMode()) {
        estimateEl.textContent = "复用已有任务语料：不请求任何平台 · 采集费用：¥0";
        if (noteEl) noteEl.textContent = "复用模式：直接使用所选任务的笔记与评论进入模板分析";
        return;
      }
      const demo = Boolean(demoModeEl && demoModeEl.checked);
      if (demo) {
        if (noteEl && noteEl.textContent.trim() !== initialNoteText && initialNoteText) {
          noteEl.textContent = initialNoteText;
        }
        estimateEl.textContent = "预计耗时：约 3–5 秒（本地演示数据）· 采集费用：¥0";
        return;
      }
      const maxNotes = readNumber("#maxNotes", 30);
      const maxComments = readNumber("#maxCommentsPerNote", 30);
      const collectOnly = Boolean(collectOnlyEl && collectOnlyEl.checked);
      if (noteEl) {
        noteEl.textContent = collectOnly
          ? "先采集数据，完成后在任务详情查看快速 / 均衡 / 质量三档方案与费用预估，确认后再生成报告"
          : (noteEl.getAttribute("data-run-note") || noteEl.textContent);
      }
      const llmSuffix = collectOnly
        ? " · 采集完成后先确认三档方案与费用，再调用 LLM"
        : " · 采集完成后自动按默认档位分析";
      const checks = $$("[data-platform-check]:checked");
      if (!checks.length) {
        estimateEl.textContent = `未选择平台：将按默认单平台策略尝试采集 · 采集费用：¥0${llmSuffix}`;
        return;
      }
      let seconds = 0;
      const manualPlatforms = [];
      checks.forEach((el) => {
        const id = el.value;
        const mode = el.getAttribute("data-platform-mode");
        const notesLimit = platformNotesLimit(id, maxNotes);
        if (mode === "manual") {
          manualPlatforms.push(el.closest(".platform-check")?.querySelector(".platform-check-main")?.textContent || id);
        } else if (id === "xiaohongshu") {
          seconds += 25 + notesLimit * (maxComments > 0 ? 8 : 1.5);
        } else {
          seconds += 8 + notesLimit * 1.5;
        }
      });
      let text = "";
      if (seconds > 0) {
        text = seconds >= 90 ? `约 ${Math.round(seconds / 60)} 分钟` : `约 ${Math.max(5, Math.round(seconds))} 秒`;
      }
      if (manualPlatforms.length) {
        const manualText = `另需手动导入：${manualPlatforms.join("、")}`;
        text = text ? `${text}；${manualText}` : manualText;
      }
      estimateEl.textContent = `预计耗时：${text || "—"}（实际受网络与数据源影响）· 采集费用：¥0（当前仅启用免费数据源）${llmSuffix}`;
    }

    function syncQuotaRows() {
      $$("[data-quota-row]").forEach((row) => {
        const platformId = row.getAttribute("data-quota-row");
        const check = document.querySelector(`[data-platform-check][value="${platformId}"]`);
        row.hidden = !(check && check.checked);
      });
    }

    syncQuotaRows();
    ["#maxNotes", "#maxTotalComments", "#maxCommentsPerNote", "#demoMode", "#collectOnly"].forEach((selector) => {
      const el = $(selector);
      if (el) el.addEventListener("input", updateLaunchEstimate);
      if (el) el.addEventListener("change", updateLaunchEstimate);
    });
    $$("[data-platform-check]").forEach((el) =>
      el.addEventListener("change", () => {
        syncQuotaRows();
        updateLaunchEstimate();
      })
    );
    $$("[data-quota-platform]").forEach((el) => {
      el.addEventListener("input", updateLaunchEstimate);
      el.addEventListener("change", updateLaunchEstimate);
    });
    templateRadios.forEach((radio) => {
      radio.addEventListener("change", () => {
        clearTemplateErrors(templateParams);
        if (errorBox) errorBox.hidden = true;
        updateTemplateUi();
        syncLaunchState();
      });
    });
    if (demoModeEl) {
      demoModeEl.addEventListener("change", () => {
        updateTemplateUi();
        syncLaunchState();
      });
    }
    if (collectOnlyEl) {
      collectOnlyEl.addEventListener("change", syncCollectOnlyUi);
    }
    [sourceModeNew, sourceModeReuse].forEach((radio) => {
      if (radio) radio.addEventListener("change", syncSourceUi);
    });
    if (reuseTaskSelect) reuseTaskSelect.addEventListener("change", syncLaunchState);

    updateTemplateUi();
    syncSourceUi();
    syncCollectOnlyUi();
    updateLaunchEstimate();

    launchForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (submitting) return;
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = "";
      }
      const reuseMode = isReuseMode();
      const templateId = selectedTemplateId();
      const keywordInput = $("#keywordInput");
      let keyword = (keywordInput && keywordInput.value ? keywordInput.value : "").trim();
      if (!reuseMode && !keyword && templateId === "company_reputation") {
        const companyName = templateFieldValue(templateId, "company_name");
        if (companyName) {
          keyword = companyName;
          if (keywordInput) keywordInput.value = keyword;
        }
      }
      if (!reuseMode && !keyword) {
        if (errorBox) {
          errorBox.textContent = "请先输入一个关键词";
          errorBox.hidden = false;
        }
        if (keywordInput) keywordInput.focus();
        return;
      }
      if (templateIsDemoBlocked()) {
        const message = "演示模式仅支持痛点与机会报告，请关闭演示模式或切换回痛点模板";
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        syncLaunchState();
        return;
      }
      let reuseTaskId = "";
      if (reuseMode) {
        reuseTaskId = reuseTaskSelect ? reuseTaskSelect.value : "";
        if (!reuseTaskId) {
          if (errorBox) {
            errorBox.textContent = "请选择要复用的已有任务";
            errorBox.hidden = false;
          }
          return;
        }
      }
      clearTemplateErrors(templateParams);
      const collected = collectTemplateParams(templateParams, templateId);
      if (collected.errors.length) {
        const message = collected.errors.map((item) => item.message).join("；");
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        return;
      }
      const templateParamsValue = collected.params || {};
      const rangeProblems = validateCollectionRanges();
      if (rangeProblems.length) {
        const message = rangeProblems.map((item) => item.message).join("；");
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        const target = rangeProblems[0].el;
        const advanced = $("#advancedOptions");
        if (advanced && target.closest("#advancedOptions")) advanced.open = true;
        if (target && target.focus) target.focus();
        return;
      }
      submitting = true;
      syncLaunchState();
      if (launchBtn) launchBtn.classList.add("is-loading");
      if (launchLabel) launchLabel.textContent = "提交中…";
      try {
        let result;
        if (reuseMode) {
          result = await api(`/api/tasks/${encodeURIComponent(reuseTaskId)}/analyses`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ template_id: templateId, template_params: templateParamsValue }),
          });
        } else {
          const selectedPlatforms = $$("[data-platform-check]:checked").map((el) => el.value);
          const demoChecked = Boolean(demoModeEl && demoModeEl.checked);
          const collectChecked = Boolean(collectOnlyEl && collectOnlyEl.checked);
          const payload = {
            keyword,
            max_notes: readNumber("#maxNotes", 30),
            max_total_comments: readNumber("#maxTotalComments", 500),
            max_comments_per_note: readNumber("#maxCommentsPerNote", 30),
            refresh: Boolean($("#refreshCache") && $("#refreshCache").checked),
            demo: demoChecked,
            mode: collectChecked ? "collect" : "run",
            template_id: templateId,
            template_params: templateParamsValue,
          };
          const platformQuotas = {};
          if (!demoChecked) {
            selectedPlatforms.forEach((id) => {
              const quota = {};
              const notesLimit = readQuotaValue(id, "max_notes");
              if (notesLimit !== null && notesLimit >= 1) quota.max_notes = Math.round(notesLimit);
              const perNote = readQuotaValue(id, "max_comments_per_note");
              if (perNote !== null && perNote >= 0) quota.max_comments_per_note = Math.round(perNote);
              const minScore = readQuotaValue(id, "min_quality_score");
              if (minScore !== null && minScore >= 0) quota.min_quality_score = minScore;
              if (Object.keys(quota).length) platformQuotas[id] = quota;
            });
          }
          const hasQuotas = Object.keys(platformQuotas).length > 0;
          if (!demoChecked && selectedPlatforms.length &&
              (hasQuotas || selectedPlatforms.length > 1 || selectedPlatforms[0] !== "xiaohongshu")) {
            payload.platforms = selectedPlatforms;
          }
          if (hasQuotas) payload.platform_quotas = platformQuotas;
          result = await api("/api/tasks", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
        }
        window.location.href = `/tasks/${encodeURIComponent(result.task_id)}`;
      } catch (error) {
        const serverMessages = applyServerTemplateErrors(templateParams, templateId, error);
        const message = serverMessages.length ? serverMessages.join("；") : errorMessage(error);
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        submitting = false;
        if (launchBtn) launchBtn.classList.remove("is-loading");
        syncLaunchState();
      }
    });
  }

  /* ---------- task detail polling & actions ---------- */

  const taskPage = $("[data-task-page]");
  if (taskPage) {
    // 弹窗挂到 body，避免被内容区动画 transform 形成的包含块影响 fixed 定位与点击
    ["analysisPlanModal", "reanalyzeModal"].forEach((id) => {
      const modal = document.getElementById(id);
      if (modal && modal.parentElement !== document.body) document.body.appendChild(modal);
    });
    const taskId = taskPage.getAttribute("data-task-id");
    const statusLabelEl = $("#taskStatusLabel");
    const statusPill = $("#taskStatusPill");
    const livePanel = $("#livePanel");
    const liveBar = $("#liveBar");
    const livePercent = $("#livePercent");
    const liveMessage = $("#liveMessage");
    const liveLogs = $("#liveLogs");
    const statusLabels = {
      pending: "排队中",
      collecting: "采集中",
      collected: "待分析",
      needs_manual_input: "需人工导入",
      analyzing: "分析中",
      analyzed: "已分析",
      report_ready: "报告已生成",
      partial_report: "部分结果",
      failed: "失败",
    };
    const statusTones = {
      pending: "quiet",
      collecting: "active",
      collected: "sky",
      needs_manual_input: "warn",
      analyzing: "active",
      analyzed: "sky",
      report_ready: "ok",
      partial_report: "amber",
      failed: "danger",
    };
    let polling = taskPage.getAttribute("data-auto-poll") === "1";
    let actionStartedAt = 0;
    let pollTimer = null;

    function applyLive(live) {
      if (!live) return;
      if (livePercent && typeof live.percent === "number") livePercent.textContent = `${live.percent}%`;
      if (liveBar && typeof live.percent === "number") liveBar.style.width = `${Math.max(0, Math.min(100, live.percent))}%`;
      if (liveMessage && live.message) liveMessage.textContent = live.message;
      if (liveLogs && Array.isArray(live.logs)) {
        liveLogs.innerHTML = live.logs.map((item) => `<li>${escapeHtml(item.message)}</li>`).join("");
      }
    }

    function stopPolling() {
      if (pollTimer) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
    }

    async function pollTask() {
      if (!polling) return;
      try {
        const data = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
        const task = data.task;
        const live = data.live;
        if (statusLabelEl) statusLabelEl.textContent = task.cancelled ? "已取消" : (statusLabels[task.status] || task.status);
        if (statusPill) {
          statusPill.className = `status-pill tone-${task.cancelled ? "quiet" : (statusTones[task.status] || "quiet")}`;
        }
        applyLive(live);
        if (task.status === "pending") {
          const position = Number(data.queue_position || 0);
          if (liveMessage) {
            liveMessage.textContent = position > 0
              ? `排队中（第 ${position} 位），等待前一个任务完成…`
              : "排队中，等待执行…";
          }
          if (livePercent) livePercent.textContent = "排队";
        }
        const runningNow = ["pending", "collecting", "analyzing"].includes(task.status) || Boolean(live && live.active);
        const settled = !runningNow && ["report_ready", "partial_report", "needs_manual_input", "failed"].includes(task.status);
        const softSettled = !runningNow && ["collected", "analyzed"].includes(task.status);
        const inGrace = actionStartedAt && Date.now() - actionStartedAt < 2600;
        if (settled || (softSettled && !inGrace)) {
          polling = false;
          stopPolling();
          toast("任务状态已更新", "ok");
          window.setTimeout(() => window.location.reload(), 350);
          return;
        }
      } catch (error) {
        /* 轮询失败静默重试 */
      }
      if (polling) pollTimer = window.setTimeout(pollTask, 900);
    }

    if (polling) pollTimer = window.setTimeout(pollTask, 450);

    const planModal = $("#analysisPlanModal");
    let planForce = false;
    let planBundle = null;
    let planSelectedMode = "";
    let planSubmitting = false;

    function formatPlanNumber(value) {
      const num = Number(value || 0);
      return Number.isFinite(num) ? num.toLocaleString("zh-CN") : "0";
    }

    function formatPlanCost(option) {
      if (!option.pricing_configured || option.estimated_cost === null || option.estimated_cost === undefined) {
        return "未配置模型单价";
      }
      const cur = option.currency || "CNY";
      const low = Number(option.estimated_cost).toFixed(4);
      if (option.estimated_cost_upper === null || option.estimated_cost_upper === undefined) {
        return `${cur} ${low}`;
      }
      return `${cur} ${low} – ${Number(option.estimated_cost_upper).toFixed(4)}`;
    }

    function updatePlanSelection() {
      if (!planModal) return;
      $$("[data-plan-mode]", planModal).forEach((card) => {
        card.classList.toggle("is-selected", card.getAttribute("data-plan-mode") === planSelectedMode);
      });
      const confirmBtn = $("#analysisPlanConfirm", planModal);
      const opt = ((planBundle && planBundle.options) || []).find((item) => item.mode === planSelectedMode);
      if (confirmBtn) {
        confirmBtn.disabled = Boolean(planSubmitting || !opt || !opt.feasible);
        confirmBtn.textContent = planSubmitting ? "正在启动分析…" : "确认并生成报告";
      }
    }

    function renderPlan(bundle) {
      planBundle = bundle;
      const summaryEl = $("#analysisPlanSummary", planModal);
      const optionsEl = $("#analysisPlanOptions", planModal);
      const corpus = bundle.corpus || {};
      if (summaryEl) {
        const totalChars = Number(corpus.total_chars || 0);
        const approxTokens = Math.round(totalChars * 0.8);
        summaryEl.innerHTML = `
          <div class="plan-corpus-grid">
            <div class="plan-corpus-card">
              <span>已采集</span>
              <strong>${formatPlanNumber(corpus.collected_notes)}</strong>
              <small>篇笔记 / ${formatPlanNumber(corpus.collected_comments)} 条评论</small>
            </div>
            <div class="plan-corpus-card">
              <span>清洗后有效语料</span>
              <strong>${formatPlanNumber(corpus.effective_notes)}</strong>
              <small>篇笔记 / ${formatPlanNumber(corpus.effective_comments)} 条有效评论</small>
            </div>
            <div class="plan-corpus-card">
              <span>语料总量</span>
              <strong>${formatPlanNumber(totalChars)}</strong>
              <small>字符 · 约 ${formatPlanNumber(approxTokens)} token</small>
            </div>
          </div>
          <p class="plan-corpus-note">三档都会尽量纳入全部有效语料，区别在分块大小与调用规模；费用按当前时段（高峰/空闲）与缓存预计估算（首块冷启动、后续分块复用模板前缀），实际按调用返回的缓存命中 token 对账，不代表服务商最终账单。</p>`;
      }
      const options = bundle.options || [];
      if (!optionsEl) return;
      if (!options.length) {
        optionsEl.innerHTML = '<p class="micro-note">当前没有可用的分析方案。</p>';
        updatePlanSelection();
        return;
      }
      optionsEl.innerHTML = options.map((opt, index) => {
        const warnings = (opt.warnings || [])
          .map((warning) => `<p class="plan-card-warning">${escapeHtml(warning)}</p>`)
          .join("");
        const noteCov = opt.note_coverage_pct !== null && opt.note_coverage_pct !== undefined ? `${opt.note_coverage_pct}%` : "—";
        const commentCov = opt.comment_coverage_pct !== null && opt.comment_coverage_pct !== undefined ? `${opt.comment_coverage_pct}%` : "—";
        const periodLabel = opt.pricing_period === "off_peak" ? "空闲时段" : "高峰时段";
        const cur = opt.currency || "CNY";
        const offpeakText = opt.pricing_configured && opt.off_peak_cost !== null && opt.off_peak_cost !== undefined
          ? `空闲约 ${cur} ${Number(opt.off_peak_cost).toFixed(4)}`
          : "";
        const worstText = opt.pricing_configured && opt.worst_case_cost !== null && opt.worst_case_cost !== undefined
          ? `全未命中上限 ${cur} ${Number(opt.worst_case_cost).toFixed(4)}`
          : "";
        const costAlt = [offpeakText, worstText].filter(Boolean).join(" · ");
        return `<button type="button" class="plan-card${opt.feasible ? "" : " is-disabled"}" style="--i:${index}" data-plan-mode="${escapeHtml(opt.mode)}"${opt.feasible ? "" : " disabled"}>
          <div class="plan-card-head">
            <span class="plan-card-mode">${escapeHtml(String(opt.mode || "").toUpperCase())}</span>
            <span class="plan-card-head-right">
              ${opt.recommended ? '<span class="plan-card-badge">推荐</span>' : ""}
              <span class="plan-radio" aria-hidden="true"></span>
            </span>
          </div>
          <strong class="plan-card-name">${escapeHtml(opt.label || opt.mode)}</strong>
          <p class="plan-card-desc">${escapeHtml(opt.description || "")}</p>
          <div class="plan-card-cost">
            <span>${opt.pricing_configured ? `预计费用 · 当前${periodLabel}` : "预计费用 · 仅估算 token"}</span>
            <strong>${escapeHtml(formatPlanCost(opt))}</strong>
            ${costAlt ? `<small class="plan-cost-alt">${escapeHtml(costAlt)}</small>` : ""}
          </div>
          <dl class="plan-metrics">
            <div><dt>预计分块</dt><dd>${formatPlanNumber(opt.chunks)} 块</dd></div>
            <div><dt>预计调用</dt><dd>${formatPlanNumber(opt.calls)} 次</dd></div>
            <div><dt>输入 / 输出 token</dt><dd>${formatPlanNumber(opt.input_tokens)} / ${formatPlanNumber(opt.output_tokens)}</dd></div>
            <div><dt>预计覆盖</dt><dd>笔记 ${escapeHtml(noteCov)} · 评论 ${escapeHtml(commentCov)}</dd></div>
          </dl>
          ${warnings}
        </button>`;
      }).join("");
      const preferred = (options.find((opt) => opt.mode === (bundle.selected_mode || bundle.recommended_mode) && opt.feasible)
        || options.find((opt) => opt.feasible)
        || options[0] || {}).mode || "";
      planSelectedMode = preferred;
      $$("[data-plan-mode]", planModal).forEach((card) => {
        card.addEventListener("click", () => {
          if (card.disabled) return;
          planSelectedMode = card.getAttribute("data-plan-mode");
          updatePlanSelection();
        });
      });
      updatePlanSelection();
    }

    async function openPlanModal(force) {
      if (!planModal) {
        await api(`/api/tasks/${encodeURIComponent(taskId)}/analyze`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ force: Boolean(force) }),
        });
        window.location.reload();
        return;
      }
      planForce = Boolean(force);
      planSubmitting = false;
      planBundle = null;
      planSelectedMode = "";
      const errorBox = $("#analysisPlanError", planModal);
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = "";
      }
      const summaryEl = $("#analysisPlanSummary", planModal);
      if (summaryEl) summaryEl.textContent = "正在根据已采集语料计算分块、调用次数与费用预估…";
      const optionsEl = $("#analysisPlanOptions", planModal);
      if (optionsEl) optionsEl.innerHTML = '<p class="micro-note">正在计算分析方案与费用…</p>';
      const confirmBtn = $("#analysisPlanConfirm", planModal);
      if (confirmBtn) confirmBtn.disabled = true;
      planModal.hidden = false;
      document.body.classList.add("modal-open");
      const modalBody = $("#analysisPlanBody", planModal);
      if (modalBody) modalBody.scrollTop = 0;
      try {
        const bundle = await api(`/api/tasks/${encodeURIComponent(taskId)}/analysis-plan`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        renderPlan(bundle);
      } catch (error) {
        const message = errorMessage(error);
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        if (optionsEl) optionsEl.innerHTML = "";
        toast(message, "error");
      }
    }

    function closePlanModal() {
      if (!planModal || planSubmitting) return;
      planModal.hidden = true;
      document.body.classList.remove("modal-open");
    }

    if (planModal) {
      $$("[data-plan-close]", planModal).forEach((button) => {
        button.addEventListener("click", closePlanModal);
      });
      planModal.addEventListener("click", (event) => {
        if (event.target === planModal) closePlanModal();
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !planModal.hidden) closePlanModal();
      });
      const confirmBtn = $("#analysisPlanConfirm", planModal);
      if (confirmBtn) {
        confirmBtn.addEventListener("click", async () => {
          if (planSubmitting || !planBundle || !planSelectedMode) return;
          const option = (planBundle.options || []).find((item) => item.mode === planSelectedMode);
          if (!option || !option.feasible) return;
          const errorBox = $("#analysisPlanError", planModal);
          if (errorBox) {
            errorBox.hidden = true;
            errorBox.textContent = "";
          }
          planSubmitting = true;
          updatePlanSelection();
          try {
            await api(`/api/tasks/${encodeURIComponent(taskId)}/analyze`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                force: planForce,
                mode: planSelectedMode,
                confirm: true,
                plan_digest: planBundle.digest,
              }),
            });
            planModal.hidden = true;
            document.body.classList.remove("modal-open");
            actionStartedAt = Date.now();
            polling = true;
            toast("已按所选方案开始分析", "ok");
            if (statusLabelEl) statusLabelEl.textContent = "分析中";
            if (statusPill) statusPill.className = "status-pill tone-active";
            stopPolling();
            pollTimer = window.setTimeout(pollTask, 550);
            if (!livePanel) {
              window.setTimeout(() => {
                if (polling) window.location.reload();
              }, 700);
            }
          } catch (error) {
            const message = errorMessage(error);
            if (errorBox) {
              errorBox.textContent = message;
              errorBox.hidden = false;
            }
            toast(message, "error");
            planSubmitting = false;
            updatePlanSelection();
          }
        });
      }
    }

    $$("[data-action]", taskPage).forEach((button) => {
      if (button.closest("#analysisPlanModal") || button.closest("#reanalyzeModal")) return;
      if (button.getAttribute("data-action") === "reanalyze-template") return;
      button.addEventListener("click", async () => {
        const action = button.getAttribute("data-action");
        const force = button.getAttribute("data-force") === "1";
        if (action === "analyze") {
          openPlanModal(force);
          return;
        }
        if (action === "report" && !window.confirm("将基于已保存的痛点重新生成报告，继续？")) return;
        if (action === "supplement" && !window.confirm("将补采未达标平台并入当前任务；完成后需要重新分析生成报告，继续？")) return;
        if (action === "cancel" && !window.confirm("确认取消当前任务？已采集的数据会保留在任务记录中。")) return;
        if (action === "retry" && !window.confirm("将按原关键词和参数创建新任务并忽略当天缓存，继续？")) return;
        if (action === "delete" && !window.confirm("确认删除该任务及其笔记、评论与报告文件？此操作不可恢复。")) return;
        const original = button.textContent;
        const busyLabels = { report: "正在生成报告…", analyze: "正在分析…", supplement: "正在启动补采…", cancel: "正在取消…", retry: "正在创建新任务…", delete: "正在删除…" };
        button.disabled = true;
        button.textContent = busyLabels[action] || "处理中…";
        try {
          if (action === "supplement") {
            const platforms = (button.getAttribute("data-platforms") || "")
              .split(",")
              .map((item) => item.trim())
              .filter(Boolean);
            const result = await api(`/api/tasks/${encodeURIComponent(taskId)}/supplement`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ platforms }),
            });
            toast(`已开始补采：${(result.platforms || []).join(" / ")}`, "ok");
            actionStartedAt = Date.now();
            polling = true;
            stopPolling();
            window.setTimeout(() => window.location.reload(), 500);
          } else if (action === "report" || action === "analyze") {
            if (action === "report") {
              await api(`/api/tasks/${encodeURIComponent(taskId)}/report`, { method: "POST" });
            } else {
              await api(`/api/tasks/${encodeURIComponent(taskId)}/analyze`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ force }),
              });
            }
            actionStartedAt = Date.now();
            polling = true;
            toast(action === "report" ? "已提交重新生成报告" : "已开始分析", "ok");
            if (statusLabelEl) statusLabelEl.textContent = "分析中";
            if (statusPill) statusPill.className = "status-pill tone-active";
            stopPolling();
            pollTimer = window.setTimeout(pollTask, 550);
            if (!livePanel) {
              window.setTimeout(() => {
                if (polling) window.location.reload();
              }, 700);
            }
          } else if (action === "cancel") {
            await api(`/api/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
            actionStartedAt = Date.now();
            polling = true;
            toast("已请求取消任务", "ok");
            stopPolling();
            pollTimer = window.setTimeout(pollTask, 500);
          } else if (action === "retry") {
            const result = await api(`/api/tasks/${encodeURIComponent(taskId)}/retry`, { method: "POST" });
            toast("已创建新任务", "ok");
            window.location.href = `/tasks/${encodeURIComponent(result.task_id)}`;
          } else if (action === "delete") {
            await api(`/api/tasks/${encodeURIComponent(taskId)}`, { method: "DELETE" });
            toast("任务已删除", "ok");
            window.location.href = "/tasks";
          }
        } catch (error) {
          toast(error.message, "error");
          button.disabled = false;
          button.textContent = original;
        }
      });
    });

    const reanalyzeModal = $("#reanalyzeModal");
    if (reanalyzeModal) {
      const modalSelect = $("#reanalyzeTemplateSelect", reanalyzeModal);
      const modalParams = $("#reanalyzeParams", reanalyzeModal);
      const modalError = $("#reanalyzeError", reanalyzeModal);
      const modalSubmit = $('[data-action="submit-reanalyze"]', reanalyzeModal);
      const modalCancelBtns = $$('[data-action="cancel-reanalyze"]', reanalyzeModal);
      let modalSubmitting = false;

      function syncModalTemplate() {
        const templateId = modalSelect ? modalSelect.value : "";
        updateTemplateGroups(modalParams, templateId);
        clearTemplateErrors(modalParams);
        if (modalError) {
          modalError.hidden = true;
          modalError.textContent = "";
        }
      }

      function openReanalyzeModal() {
        if (modalError) {
          modalError.hidden = true;
          modalError.textContent = "";
        }
        reanalyzeModal.hidden = false;
        document.body.classList.add("modal-open");
        syncModalTemplate();
        const focusTarget = modalSelect || modalSubmit;
        if (focusTarget) focusTarget.focus();
      }

      function closeReanalyzeModal() {
        if (modalSubmitting) return;
        reanalyzeModal.hidden = true;
        document.body.classList.remove("modal-open");
        if (modalError) {
          modalError.hidden = true;
          modalError.textContent = "";
        }
      }

      $$('[data-action="reanalyze-template"]', taskPage).forEach((button) => {
        button.addEventListener("click", openReanalyzeModal);
      });
      if (modalSelect) modalSelect.addEventListener("change", syncModalTemplate);
      modalCancelBtns.forEach((button) => {
        button.addEventListener("click", closeReanalyzeModal);
      });
      reanalyzeModal.addEventListener("click", (event) => {
        if (event.target === reanalyzeModal) closeReanalyzeModal();
      });
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !reanalyzeModal.hidden) closeReanalyzeModal();
      });
      if (modalSubmit) {
        modalSubmit.addEventListener("click", async () => {
          if (modalSubmitting) return;
          if (modalError) {
            modalError.hidden = true;
            modalError.textContent = "";
          }
          const templateId = modalSelect ? modalSelect.value : "";
          if (!templateId) {
            const message = "请选择要使用的分析模板";
            if (modalError) {
              modalError.textContent = message;
              modalError.hidden = false;
            }
            return;
          }
          clearTemplateErrors(modalParams);
          const collected = collectTemplateParams(modalParams, templateId);
          if (collected.errors.length) {
            const message = collected.errors.map((item) => item.message).join("；");
            if (modalError) {
              modalError.textContent = message;
              modalError.hidden = false;
            }
            toast(message, "error");
            return;
          }
          modalSubmitting = true;
          const originalLabel = modalSubmit.textContent;
          modalSubmit.disabled = true;
          modalSubmit.textContent = "提交中…";
          modalCancelBtns.forEach((button) => {
            button.disabled = true;
          });
          try {
            const result = await api(`/api/tasks/${encodeURIComponent(taskId)}/analyses`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                template_id: templateId,
                template_params: collected.params || {},
              }),
            });
            toast("已创建分析任务，正在跳转…", "ok");
            reanalyzeModal.hidden = true;
            document.body.classList.remove("modal-open");
            window.location.href = `/tasks/${encodeURIComponent(result.task_id)}`;
          } catch (error) {
            const serverMessages = applyServerTemplateErrors(modalParams, templateId, error);
            const message = serverMessages.length ? serverMessages.join("；") : errorMessage(error);
            if (modalError) {
              modalError.textContent = message;
              modalError.hidden = false;
            }
            toast(message, "error");
            modalSubmitting = false;
            modalSubmit.disabled = false;
            modalSubmit.textContent = originalLabel;
            modalCancelBtns.forEach((button) => {
              button.disabled = false;
            });
          }
        });
      }
      const modalParamsQuery = new URLSearchParams(window.location.search);
      if (reanalyzeModal.getAttribute("data-auto-open") === "1" || modalParamsQuery.get("reanalyze") === "1") {
        openReanalyzeModal();
      }
    }

    window.addEventListener("beforeunload", stopPolling);
  }

  /* ---------- health reset ---------- */

  $$("[data-reset-source]").forEach((button) => {
    button.addEventListener("click", async () => {
      const sourceId = button.getAttribute("data-reset-source");
      if (!window.confirm(`确认重置数据源 ${sourceId} 的熔断状态？重置不会触发网络请求。`)) return;
      const original = button.textContent;
      button.disabled = true;
      button.textContent = "重置中…";
      try {
        await api(`/api/health/reset/${encodeURIComponent(sourceId)}`, { method: "POST" });
        toast(`${sourceId} 已重置为 CLOSED`, "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        toast(error.message, "error");
        button.disabled = false;
        button.textContent = original;
      }
    });
  });

  $$("[data-reset-rate-limit]").forEach((button) => {
    button.addEventListener("click", async () => {
      const sourceId = button.getAttribute("data-reset-rate-limit");
      if (!window.confirm(`确认清零数据源 ${sourceId} 的本地限流计数？分钟/小时/天窗口会重置，熔断状态不变。`)) return;
      const original = button.textContent;
      button.disabled = true;
      button.textContent = "清零中…";
      try {
        await api(`/api/health/reset-rate-limit/${encodeURIComponent(sourceId)}`, { method: "POST" });
        toast(`${sourceId} 本地限流计数已清零`, "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        toast(error.message, "error");
        button.disabled = false;
        button.textContent = original;
      }
    });
  });

  $$("[data-toggle-source]").forEach((button) => {
    button.addEventListener("click", async () => {
      const sourceId = button.getAttribute("data-toggle-source");
      const enabled = button.getAttribute("data-source-enabled") !== "1";
      const original = button.textContent;
      button.disabled = true;
      button.textContent = enabled ? "启用中…" : "停用中…";
      try {
        await api(`/api/sources/${encodeURIComponent(sourceId)}/settings`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled }),
        });
        toast(enabled ? `${sourceId} 已启用` : `${sourceId} 已停用`, "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        toast(error.message, "error");
        button.disabled = false;
        button.textContent = original;
      }
    });
  });

  $$("[data-save-priority]").forEach((button) => {
    button.addEventListener("click", async () => {
      const sourceId = button.getAttribute("data-save-priority");
      const input = document.querySelector(`[data-source-priority="${sourceId}"]`);
      const priority = Number(input ? input.value : "");
      if (!Number.isFinite(priority) || priority < 0 || priority > 99 || !Number.isInteger(priority)) {
        toast("优先级需为 0–99 的整数", "error");
        return;
      }
      const original = button.textContent;
      button.disabled = true;
      button.textContent = "保存中…";
      try {
        await api(`/api/sources/${encodeURIComponent(sourceId)}/settings`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ priority }),
        });
        toast("优先级已保存", "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        toast(error.message, "error");
        button.disabled = false;
        button.textContent = original;
      }
    });
  });

  /* ---------- resilience settings ---------- */

  const resilienceForm = $("#resilienceForm");
  if (resilienceForm) {
    resilienceForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorBox = $("#resilienceError");
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = "";
      }
      const button = $("#resilienceSubmit");
      const original = button ? button.textContent : "保存参数";
      if (button) {
        button.disabled = true;
        button.textContent = "正在保存…";
      }
      const readField = (selector) => {
        const el = document.querySelector(selector);
        return Number(el ? el.value : NaN);
      };
      const payload = {
        max_requests_per_minute: readField("#rlMinute"),
        max_requests_per_hour: readField("#rlHour"),
        max_requests_per_day: readField("#rlDay"),
        min_interval_ms: readField("#rlMinInterval"),
        max_random_delay_ms: readField("#rlRandomDelay"),
        task_deadline_s: readField("#taskDeadline"),
        source_deadline_s: readField("#sourceDeadline"),
        failure_threshold: readField("#breakerThreshold"),
        failure_window: readField("#breakerWindow"),
        failure_window_s: readField("#breakerWindowS"),
        open_duration_s: readField("#breakerOpen"),
        open_duration_rate_limit_s: readField("#breakerOpenRate"),
        open_duration_auth_s: readField("#breakerOpenAuth"),
        success_threshold: readField("#breakerSuccess"),
      };
      try {
        await api("/api/settings/resilience", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast("熔断与限流参数已保存", "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        if (errorBox) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
        }
        toast(error.message, "error");
        if (button) {
          button.disabled = false;
          button.textContent = original;
        }
      }
    });
  }

  /* ---------- import ---------- */

  const importForm = $("[data-import-form]");
  if (importForm) {
    const tabs = $$("[data-import-tab]", importForm);
    const panes = $$("[data-import-pane]", importForm);
    const fileInput = $("#importFile");
    const fileName = $("#fileName");
    const dropzone = $("#dropzone");
    const platformSelect = $("#importPlatform");
    const taskSelect = $("#importTask");
    let activeMode = "file";

    function syncImportPlatform() {
      if (!platformSelect || !taskSelect) return;
      const option = taskSelect.options[taskSelect.selectedIndex];
      const suggested = option ? option.getAttribute("data-suggested-platform") || "" : "";
      const raw = option ? option.getAttribute("data-platforms") || "" : "";
      const platforms = raw.split(",").map((item) => item.trim()).filter(Boolean);
      if (suggested) platformSelect.value = suggested;
      else if (platforms.length === 1) platformSelect.value = platforms[0];
      else platformSelect.value = "";
    }
    syncImportPlatform();
    if (taskSelect) taskSelect.addEventListener("change", syncImportPlatform);

    tabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        activeMode = tab.getAttribute("data-import-tab");
        tabs.forEach((item) => {
          const active = item === tab;
          item.classList.toggle("is-active", active);
          item.setAttribute("aria-selected", String(active));
        });
        panes.forEach((pane) => {
          pane.hidden = pane.getAttribute("data-import-pane") !== activeMode;
        });
      });
    });

    function refreshFileName() {
      if (!fileInput || !fileName) return;
      const file = fileInput.files && fileInput.files[0];
      if (file) {
        const sizeKb = Math.max(1, Math.round(file.size / 102.4) / 10);
        fileName.textContent = `${file.name} · ${sizeKb} KB`;
        if (dropzone) dropzone.classList.add("has-file");
      } else {
        fileName.textContent = "拖拽文件到这里，或点击选择";
        if (dropzone) dropzone.classList.remove("has-file");
      }
    }
    if (fileInput) fileInput.addEventListener("change", refreshFileName);

    if (dropzone) {
      ["dragenter", "dragover"].forEach((eventName) => {
        dropzone.addEventListener(eventName, (event) => {
          event.preventDefault();
          dropzone.classList.add("is-dragover");
        });
      });
      ["dragleave", "drop"].forEach((eventName) => {
        dropzone.addEventListener(eventName, (event) => {
          event.preventDefault();
          dropzone.classList.remove("is-dragover");
        });
      });
      dropzone.addEventListener("drop", (event) => {
        const files = event.dataTransfer && event.dataTransfer.files;
        if (files && files.length && fileInput) {
          fileInput.files = files;
          refreshFileName();
        }
      });
    }

    function renderResult(result) {
      const box = $("#importResult");
      if (!box) return;
      const errors = Array.isArray(result.errors) ? result.errors : [];
      const errorsHtml = errors.length
        ? `<div class="result-errors">拒绝或问题明细（共 ${errors.length} 条，展示前 8 条）：<br>${errors.slice(0, 8).map(escapeHtml).join("<br>")}</div>`
        : "";
      box.innerHTML = `
        <h4>${escapeHtml(result.message || "导入完成")}</h4>
        <div class="result-stats">
          <span>格式 ${escapeHtml(result.format)}</span>
          <span>总行数 ${result.rows_total}</span>
          <span>新增笔记 ${result.notes_imported}</span>
          <span>新增评论 ${result.comments_imported}</span>
          <span>重复跳过 ${result.rows_duplicate}</span>
          <span>拒绝 ${result.rows_rejected}</span>
        </div>
        ${errorsHtml}
        <div class="toolbar-actions">
          <a class="btn btn-small btn-primary" href="/tasks/${encodeURIComponent(result.task_id)}">查看任务并继续分析 →</a>
          <button class="btn btn-small" type="button" data-import-again>继续导入其他数据</button>
        </div>`;
      box.hidden = false;
      importForm.hidden = true;
      const again = box.querySelector("[data-import-again]");
      if (again) {
        again.addEventListener("click", () => {
          box.hidden = true;
          importForm.hidden = false;
          importForm.reset();
          activeMode = "file";
          tabs.forEach((item) => {
            const active = item.getAttribute("data-import-tab") === "file";
            item.classList.toggle("is-active", active);
            item.setAttribute("aria-selected", String(active));
          });
          panes.forEach((pane) => {
            pane.hidden = pane.getAttribute("data-import-pane") !== "file";
          });
          refreshFileName();
          syncImportPlatform();
        });
      }
    }

    importForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorBox = $("#importError");
      errorBox.hidden = true;
      errorBox.textContent = "";
      const taskId = $("#importTask") ? $("#importTask").value : "";
      if (!taskId) {
        errorBox.textContent = "请选择要补充数据的任务";
        errorBox.hidden = false;
        return;
      }
      const textValue = ($("#importText") && $("#importText").value) ? $("#importText").value.trim() : "";
      const file = fileInput && fileInput.files && fileInput.files[0];
      if (activeMode === "file" && !file) {
        errorBox.textContent = "请选择要上传的文件";
        errorBox.hidden = false;
        return;
      }
      if (activeMode === "paste" && !textValue) {
        errorBox.textContent = "请粘贴要导入的文本";
        errorBox.hidden = false;
        return;
      }
      const formData = new FormData();
      if (activeMode === "file" && file) formData.append("file", file, file.name);
      if (activeMode === "paste") formData.append("text", textValue);
      formData.append("format", $("#importFormat") ? $("#importFormat").value : "auto");
      if (platformSelect && platformSelect.value) formData.append("platform", platformSelect.value);
      const button = $("#importSubmit");
      const original = button ? button.textContent : "开始导入";
      if (button) {
        button.disabled = true;
        button.textContent = "正在导入…";
      }
      try {
        const result = await api(`/api/tasks/${encodeURIComponent(taskId)}/import`, {
          method: "POST",
          body: formData,
        });
        renderResult(result);
        toast("导入完成", "ok");
      } catch (error) {
        errorBox.textContent = error.message;
        errorBox.hidden = false;
        toast(error.message, "error");
        if (button) {
          button.disabled = false;
          button.textContent = original;
        }
      }
    });
  }

  /* ---------- notifications ---------- */

  const notifyTest = $("#notifyTest");
  if (notifyTest) {
    notifyTest.addEventListener("click", async () => {
      const original = notifyTest.textContent;
      notifyTest.disabled = true;
      notifyTest.textContent = "发送中…";
      try {
        const data = await api("/api/notifications/test", { method: "POST" });
        const result = data.result || {};
        if (result.sent) toast("测试提醒已发送", "ok");
        else if (result.skipped) toast("未配置 Webhook，请先在 .env 设置 XHS_NOTIFY_WEBHOOK", "error");
        else toast(result.error || "测试提醒发送失败", "error");
      } catch (error) {
        toast(error.message, "error");
      } finally {
        notifyTest.disabled = false;
        notifyTest.textContent = original;
      }
    });
  }

  /* ---------- watch rules ---------- */

  const watchForm = $("#watchForm");
  if (watchForm) {
    let editingRuleId = null;
    const watchFormTitle = $("#watchFormTitle");
    const watchCancelEdit = $("#watchCancelEdit");
    const watchFormCard = $("#watchFormCard");
    const watchTemplateSelect = $("#watchTemplateSelect");
    const watchTemplateParams = $("#watchTemplateParams");

    function currentWatchTemplateId() {
      return watchTemplateSelect ? watchTemplateSelect.value || "pain_point" : "pain_point";
    }

    function updateWatchTemplateUi() {
      updateTemplateGroups(watchTemplateParams, currentWatchTemplateId());
    }

    function fillWatchTemplateParams(templateId, params) {
      const group = findTemplateGroup(watchTemplateParams, templateId);
      if (!group) return;
      const template = templateById(templateId);
      const specs =
        template && template.input_schema && Array.isArray(template.input_schema.fields)
          ? template.input_schema.fields
          : [];
      const values = params && typeof params === "object" ? params : {};
      specs.forEach((spec) => {
        const name = String(spec.name || "");
        if (!name) return;
        const wrapper = findTemplateField(group, name);
        if (!wrapper) return;
        const input = wrapper.querySelector('[data-role="template-input"]');
        if (!input) return;
        const hasValue = Object.prototype.hasOwnProperty.call(values, name);
        const value = hasValue ? values[name] : spec.default;
        if (spec.type === "boolean") {
          input.checked = Boolean(value);
        } else if (spec.type === "string_list") {
          const list = Array.isArray(value) ? value : value ? [value] : [];
          input.value = list.join("\n");
        } else if (value === null || value === undefined) {
          input.value = "";
        } else {
          input.value = String(value);
        }
      });
    }

    if (watchTemplateSelect) {
      watchTemplateSelect.addEventListener("change", () => {
        clearTemplateErrors(watchTemplateParams);
        updateWatchTemplateUi();
      });
    }
    updateWatchTemplateUi();

    function syncWatchQuotaRows() {
      $$("[data-watch-quota-row]").forEach((row) => {
        const platformId = row.getAttribute("data-watch-quota-row");
        const check = document.querySelector(`[data-watch-platform][value="${platformId}"]`);
        row.hidden = !(check && check.checked);
      });
    }

    function syncIntervalPresets() {
      const input = $("#watchInterval");
      const value = input ? String(input.value || "") : "";
      $$("[data-interval-preset]").forEach((chip) => {
        chip.classList.toggle("is-active", chip.getAttribute("data-interval-preset") === value);
      });
    }

    $$("[data-watch-platform]").forEach((el) => el.addEventListener("change", syncWatchQuotaRows));
    const watchIntervalInput = $("#watchInterval");
    if (watchIntervalInput) watchIntervalInput.addEventListener("input", syncIntervalPresets);
    $$("[data-interval-preset]").forEach((chip) => {
      chip.addEventListener("click", () => {
        const input = $("#watchInterval");
        if (!input) return;
        input.value = chip.getAttribute("data-interval-preset") || "";
        syncIntervalPresets();
      });
    });
    syncWatchQuotaRows();
    syncIntervalPresets();

    function resetWatchFormMode() {
      editingRuleId = null;
      watchForm.reset();
      if (watchFormTitle) watchFormTitle.textContent = "新增订阅规则";
      const submit = $("#watchSubmit");
      if (submit) submit.textContent = "保存订阅规则";
      if (watchCancelEdit) watchCancelEdit.hidden = true;
      clearTemplateErrors(watchTemplateParams);
      updateWatchTemplateUi();
      syncWatchQuotaRows();
      syncIntervalPresets();
    }

    $$("[data-watch-edit]").forEach((button) => {
      button.addEventListener("click", () => {
        editingRuleId = button.getAttribute("data-watch-edit");
        const nameInput = $("#watchName");
        const keywordInput = $("#watchKeyword");
        const intervalInput = $("#watchInterval");
        const maxNotesInput = $("#watchMaxNotes");
        if (nameInput) nameInput.value = button.getAttribute("data-watch-name") || "";
        if (keywordInput) keywordInput.value = button.getAttribute("data-watch-keyword") || "";
        if (intervalInput) intervalInput.value = button.getAttribute("data-watch-interval") || "1440";
        if (maxNotesInput) maxNotesInput.value = button.getAttribute("data-watch-max-notes") || "30";
        const maxPerNoteInput = $("#watchMaxCommentsPerNote");
        if (maxPerNoteInput) {
          maxPerNoteInput.value = button.getAttribute("data-watch-max-comments-per-note") || "30";
        }
        const maxTotalInput = $("#watchMaxTotalComments");
        if (maxTotalInput) {
          maxTotalInput.value = button.getAttribute("data-watch-max-total-comments") || "500";
        }
        let quotas = {};
        try {
          quotas = JSON.parse(button.getAttribute("data-watch-quotas") || "{}") || {};
        } catch (error) {
          quotas = {};
        }
        $$("[data-watch-quota-platform]").forEach((el) => {
          const platformId = el.getAttribute("data-watch-quota-platform");
          const field = el.getAttribute("data-watch-quota-field");
          const platformQuota = quotas[platformId] || {};
          const value = platformQuota[field];
          el.value = value === null || value === undefined ? "" : value;
        });
        if ($("#watchDemo")) $("#watchDemo").checked = button.getAttribute("data-watch-demo") === "1";
        if ($("#watchEnabled")) $("#watchEnabled").checked = button.getAttribute("data-watch-enabled") === "1";
        const platforms = (button.getAttribute("data-watch-platforms") || "")
          .split(",")
          .map((item) => item.trim())
          .filter(Boolean);
        $$("[data-watch-platform]").forEach((el) => {
          el.checked = platforms.includes(el.value);
        });
        const templateId = button.getAttribute("data-watch-template-id") || "pain_point";
        let templateParams = {};
        try {
          templateParams = JSON.parse(button.getAttribute("data-watch-template-params") || "{}") || {};
        } catch (error) {
          templateParams = {};
        }
        if (watchTemplateSelect) {
          const hasOption = Array.from(watchTemplateSelect.options).some(
            (option) => option.value === templateId
          );
          watchTemplateSelect.value = hasOption ? templateId : "pain_point";
        }
        clearTemplateErrors(watchTemplateParams);
        updateWatchTemplateUi();
        fillWatchTemplateParams(currentWatchTemplateId(), templateParams);
        if (watchFormTitle) watchFormTitle.textContent = "编辑订阅规则";
        const submit = $("#watchSubmit");
        if (submit) submit.textContent = "保存修改";
        if (watchCancelEdit) watchCancelEdit.hidden = false;
        syncWatchQuotaRows();
        syncIntervalPresets();
        if (watchFormCard) {
          watchFormCard.open = true;
          watchFormCard.scrollIntoView({ behavior: "smooth", block: "start" });
        } else {
          watchForm.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        if (keywordInput) keywordInput.focus();
      });
    });

    if (watchCancelEdit) {
      watchCancelEdit.addEventListener("click", resetWatchFormMode);
    }

    function validateWatchRanges() {
      const problems = [];
      [
        ["#watchInterval", "运行间隔（分钟）", 5, 43200, false],
        ["#watchMaxNotes", "笔记上限", 1, 100, false],
        ["#watchMaxCommentsPerNote", "单篇评论上限", 0, 100, false],
        ["#watchMaxTotalComments", "总评论上限", 0, 2000, false],
      ].forEach(([selector, label, min, max, allowDecimal]) => {
        const problem = checkRangeField($(selector), label, min, max, { allowDecimal });
        if (problem) problems.push(problem);
      });
      const quotaRules = {
        max_notes: ["笔记上限", 1, 100, false],
        max_comments_per_note: ["单篇评论上限", 0, 100, false],
        min_quality_score: ["质量分门槛", 0, 100, true],
      };
      $$("[data-watch-quota-platform]").forEach((input) => {
        const row = input.closest(".quota-row");
        if (row && row.hidden) return;
        const field = input.getAttribute("data-watch-quota-field");
        const rule = quotaRules[field];
        if (!rule) return;
        const platformName = (
          (row && row.querySelector(".quota-platform") ? row.querySelector(".quota-platform").textContent : "")
          || input.getAttribute("data-watch-quota-platform")
          || ""
        ).trim();
        const [label, min, max, allowDecimal] = rule;
        const problem = checkRangeField(input, `${platformName}的${label}`, min, max, { allowDecimal });
        if (problem) problems.push(problem);
      });
      return problems;
    }

    watchForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorBox = $("#watchError");
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = "";
      }
      const templateId = currentWatchTemplateId();
      clearTemplateErrors(watchTemplateParams);
      const collectedTemplate = collectTemplateParams(watchTemplateParams, templateId);
      if (collectedTemplate.errors.length) {
        const message = collectedTemplate.errors.map((item) => item.message).join("；");
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        return;
      }
      const rangeProblems = validateWatchRanges();
      if (rangeProblems.length) {
        const message = rangeProblems.map((item) => item.message).join("；");
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        const target = rangeProblems[0].el;
        if (target && target.focus) target.focus();
        return;
      }
      const button = $("#watchSubmit");
      const original = button ? button.textContent : "保存订阅规则";
      if (button) {
        button.disabled = true;
        button.textContent = "正在保存…";
      }
      const payload = {
        name: ($("#watchName") ? $("#watchName").value : "").trim(),
        keyword: ($("#watchKeyword") ? $("#watchKeyword").value : "").trim(),
        interval_minutes: readNumber("#watchInterval", 1440),
        max_notes: readNumber("#watchMaxNotes", 30),
        max_comments_per_note: readNumber("#watchMaxCommentsPerNote", 30),
        max_total_comments: readNumber("#watchMaxTotalComments", 500),
        platforms: $$("[data-watch-platform]:checked").map((el) => el.value),
        demo: Boolean($("#watchDemo") && $("#watchDemo").checked),
        enabled: Boolean($("#watchEnabled") && $("#watchEnabled").checked),
        template_id: templateId,
        template_params: collectedTemplate.params || {},
      };
      const platformQuotas = {};
      $$("[data-watch-quota-platform]").forEach((el) => {
        const raw = String(el.value || "").trim();
        if (!raw) return;
        const value = Number(raw);
        if (!Number.isFinite(value)) return;
        const platformId = el.getAttribute("data-watch-quota-platform");
        const field = el.getAttribute("data-watch-quota-field");
        if (!platformQuotas[platformId]) platformQuotas[platformId] = {};
        platformQuotas[platformId][field] = field === "min_quality_score" ? value : Math.round(value);
      });
      payload.platform_quotas = platformQuotas;
      const isEdit = Boolean(editingRuleId);
      try {
        await api(isEdit ? `/api/watch-rules/${encodeURIComponent(editingRuleId)}` : "/api/watch-rules", {
          method: isEdit ? "PUT" : "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast(isEdit ? "订阅规则已更新" : "订阅规则已保存", "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        const serverMessages = applyServerTemplateErrors(watchTemplateParams, templateId, error);
        const message = serverMessages.length ? serverMessages.join("；") : errorMessage(error);
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        if (button) {
          button.disabled = false;
          button.textContent = original;
        }
      }
    });
  }

  $$("[data-watch-run]").forEach((button) => {
    button.addEventListener("click", async () => {
      const ruleId = button.getAttribute("data-watch-run");
      const original = button.textContent;
      button.disabled = true;
      button.textContent = "正在启动…";
      try {
        const result = await api(`/api/watch-rules/${encodeURIComponent(ruleId)}/run`, { method: "POST" });
        toast("订阅任务已启动", "ok");
        window.location.href = `/tasks/${encodeURIComponent(result.task_id)}`;
      } catch (error) {
        toast(error.message, "error");
        button.disabled = false;
        button.textContent = original;
      }
    });
  });

  $$("[data-watch-toggle]").forEach((button) => {
    button.addEventListener("click", async () => {
      const ruleId = button.getAttribute("data-watch-toggle");
      const enabled = button.getAttribute("data-watch-enabled") === "1";
      try {
        await api(`/api/watch-rules/${encodeURIComponent(ruleId)}/toggle`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !enabled }),
        });
        toast(enabled ? "订阅规则已暂停" : "订阅规则已启用", "ok");
        window.setTimeout(() => window.location.reload(), 300);
      } catch (error) {
        toast(error.message, "error");
      }
    });
  });

  $$("[data-watch-delete]").forEach((button) => {
    button.addEventListener("click", async () => {
      const ruleId = button.getAttribute("data-watch-delete");
      if (!window.confirm("确认删除该订阅规则？已生成的任务与报告不受影响。")) return;
      try {
        await api(`/api/watch-rules/${encodeURIComponent(ruleId)}`, { method: "DELETE" });
        toast("订阅规则已删除", "ok");
        window.setTimeout(() => window.location.reload(), 300);
      } catch (error) {
        toast(error.message, "error");
      }
    });
  });

  /* ---------- llm settings ---------- */

  const llmForm = $("#llmForm");
  if (llmForm) {
    llmForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorBox = $("#llmError");
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = "";
      }
      const button = $("#llmSubmit");
      const original = button ? button.textContent : "保存模型与预算";
      const readText = (selector) => {
        const el = document.querySelector(selector);
        return el ? String(el.value).trim() : "";
      };
      const readNumber = (selector, label) => {
        const raw = readText(selector);
        const value = Number(raw);
        if (!raw || !Number.isFinite(value)) {
          throw new Error(`${label}需要填写有效数字`);
        }
        return value;
      };
      const readOptionalNumber = (selector, label) => {
        const raw = readText(selector);
        if (!raw) return null;
        const value = Number(raw);
        if (!Number.isFinite(value) || value < 0) {
          throw new Error(`${label}需要填写不小于 0 的数字，或留空`);
        }
        return value;
      };
      let payload;
      try {
        payload = {
          primary_model: readText("#llmPrimaryModel"),
          fallback_enabled: Boolean($("#llmFallbackEnabled") && $("#llmFallbackEnabled").checked),
          fallback_model: readText("#llmFallbackModel"),
          timeout_s: readNumber("#llmTimeout", "请求超时"),
          max_retries: readNumber("#llmMaxRetries", "最大重试次数"),
          input_token_budget: readNumber("#llmInputBudget", "输入 token 预算"),
          output_token_budget: readNumber("#llmOutputBudget", "输出 token 预算"),
          max_calls: readNumber("#llmMaxCalls", "最大调用次数"),
          max_extract_chunks: readNumber("#llmMaxChunks", "抽取分块上限"),
          chunk_token_budget: readNumber("#llmChunkBudget", "单块 token 预算"),
          max_note_chars: readNumber("#llmMaxNoteChars", "单条笔记最大字符"),
          corpus_max_comments_per_note: readNumber("#llmMaxCommentsPerNote", "单篇笔记最多带入评论"),
          max_repairs: readNumber("#llmMaxRepairs", "最大修复次数"),
          min_evidence_keep_ratio: readNumber("#llmMinEvidence", "最小证据保留比例"),
          temperature: {
            extract: readNumber("#llmTempExtract", "抽取温度"),
            cluster: readNumber("#llmTempCluster", "聚类温度"),
            report: readNumber("#llmTempReport", "报告温度"),
          },
          stage_max_tokens: {
            extract: readNumber("#llmMaxExtract", "抽取阶段最大输出"),
            cluster: readNumber("#llmMaxCluster", "聚类阶段最大输出"),
            report: readNumber("#llmMaxReport", "报告阶段最大输出"),
            repair: readNumber("#llmMaxRepair", "修复阶段最大输出"),
          },
          pricing_currency: readText("#llmPricingCurrency") || "CNY",
          pricing_source: readText("#llmPricingSource") || "custom",
          pricing_input_per_million: readOptionalNumber("#llmPriceInput", "输入单价"),
          pricing_output_per_million: readOptionalNumber("#llmPriceOutput", "输出单价"),
          analysis_default_mode: readText("#llmAnalysisDefaultMode") || "balanced",
          analysis_manual_override_enabled: Boolean($("#llmManualOverrideEnabled") && $("#llmManualOverrideEnabled").checked),
        };
      } catch (error) {
        if (errorBox) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
        }
        toast(error.message, "error");
        return;
      }
      if (button) {
        button.disabled = true;
        button.textContent = "正在保存…";
      }
      try {
        await api("/api/settings/llm", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast("模型与预算配置已保存", "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        if (errorBox) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
        }
        toast(error.message, "error");
        if (button) {
          button.disabled = false;
          button.textContent = original;
        }
      }
    });
  }

  /* ---------- llm api keys ---------- */

  const llmKeysForm = $("#llmKeysForm");
  if (llmKeysForm) {
    llmKeysForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorBox = $("#llmKeysError");
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = "";
      }
      const payload = {
        primary_key: ($("#llmKeyPrimary") ? $("#llmKeyPrimary").value : "").trim(),
        fallback_key: ($("#llmKeyFallback") ? $("#llmKeyFallback").value : "").trim(),
        clear_primary: Boolean($("#llmClearPrimary") && $("#llmClearPrimary").checked),
        clear_fallback: Boolean($("#llmClearFallback") && $("#llmClearFallback").checked),
      };
      if (!payload.primary_key && !payload.fallback_key && !payload.clear_primary && !payload.clear_fallback) {
        const message = "请填写新的 API Key 或勾选清除已保存的 Key";
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        return;
      }
      const button = $("#llmKeysSubmit");
      const original = button ? button.textContent : "保存 API Key";
      if (button) {
        button.disabled = true;
        button.textContent = "正在保存…";
      }
      try {
        await api("/api/settings/llm-keys", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast("模型 API Key 已保存并即时生效", "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        if (errorBox) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
        }
        toast(error.message, "error");
        if (button) {
          button.disabled = false;
          button.textContent = original;
        }
      }
    });
  }

  /* ---------- web supplement settings ---------- */

  const webSupplementForm = $("#webSupplementForm");
  if (webSupplementForm) {
    webSupplementForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorBox = $("#webSupplementError");
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = "";
      }
      const readNumber = (selector, label) => {
        const el = document.querySelector(selector);
        const raw = el ? String(el.value).trim() : "";
        const value = Number(raw);
        if (!raw || !Number.isFinite(value)) {
          throw new Error(`${label}需要填写有效数字`);
        }
        return value;
      };
      let payload;
      try {
        const templates = {};
        $$("[data-web-template]").forEach((input) => {
          const templateId = input.getAttribute("data-web-template");
          if (templateId) templates[templateId] = Boolean(input.checked);
        });
        payload = {
          enabled: Boolean($("#webEnabled") && $("#webEnabled").checked),
          max_queries_per_task: readNumber("#webMaxQueries", "单任务查询上限"),
          max_fetch_per_task: readNumber("#webMaxFetch", "单任务抓取上限"),
          daily_budget_cny: readNumber("#webDailyBudget", "日预算上限"),
          task_budget_s: readNumber("#webTaskBudget", "单任务外部调用时长上限"),
          default_count: readNumber("#webDefaultCount", "每次搜索默认返回条数"),
          min_rerank_score: readNumber("#webMinRerank", "最低相关分数"),
          min_authority: readNumber("#webMinAuthority", "普通来源最低权威度"),
          authoritative_authority: readNumber("#webAuthAuthority", "官方与行业报告最低权威度"),
          templates,
        };
      } catch (error) {
        if (errorBox) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
        }
        toast(error.message, "error");
        return;
      }
      const button = $("#webSupplementSubmit");
      const original = button ? button.textContent : "保存网页搜索配置";
      if (button) {
        button.disabled = true;
        button.textContent = "正在保存…";
      }
      try {
        await api("/api/settings/web-supplement", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast("网页搜索与抓取配置已保存并即时生效", "ok");
        window.setTimeout(() => window.location.reload(), 350);
      } catch (error) {
        if (errorBox) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
        }
        toast(error.message, "error");
        if (button) {
          button.disabled = false;
          button.textContent = original;
        }
      }
    });
  }

  /* ---------- golden set eval ---------- */

  const goldenForm = $("#goldenForm");
  if (goldenForm) {
    goldenForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorBox = $("#goldenError");
      if (errorBox) {
        errorBox.hidden = true;
        errorBox.textContent = "";
      }
      const keyword = ($("#goldenKeyword") ? $("#goldenKeyword").value : "").trim();
      const title = ($("#goldenTitle") ? $("#goldenTitle").value : "").trim();
      if (!keyword || !title) {
        const message = "请填写研究关键词与标准痛点标题";
        if (errorBox) {
          errorBox.textContent = message;
          errorBox.hidden = false;
        }
        toast(message, "error");
        return;
      }
      const aliases = ($("#goldenAliases") ? $("#goldenAliases").value : "")
        .split(/[,，、\n]/)
        .map((item) => item.trim())
        .filter((item) => item && item !== title);
      const button = $("#goldenSubmit");
      const original = button ? button.textContent : "保存到黄金集";
      if (button) {
        button.disabled = true;
        button.textContent = "保存中…";
      }
      try {
        await api("/api/golden-set", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ keyword, title, aliases }),
        });
        toast("黄金集条目已保存", "ok");
        window.setTimeout(() => window.location.reload(), 300);
      } catch (error) {
        if (errorBox) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
        }
        toast(error.message, "error");
        if (button) {
          button.disabled = false;
          button.textContent = original;
        }
      }
    });
  }

  $$("[data-delete-golden]").forEach((button) => {
    button.addEventListener("click", async () => {
      const itemId = button.getAttribute("data-delete-golden");
      if (!window.confirm("确认从黄金集删除该标准痛点？")) return;
      try {
        await api(`/api/golden-set/${encodeURIComponent(itemId)}`, { method: "DELETE" });
        toast("黄金集条目已删除", "ok");
        window.setTimeout(() => window.location.reload(), 300);
      } catch (error) {
        toast(error.message, "error");
      }
    });
  });

  $$("[data-report-golden]").forEach((button) => {
    button.addEventListener("click", async () => {
      const taskId = button.getAttribute("data-report-golden");
      if (!window.confirm("把该报告的痛点标题加入当前关键词的黄金集？已存在的标题会跳过，不覆盖已有别名。")) return;
      const original = button.textContent;
      button.disabled = true;
      button.textContent = "导入中…";
      try {
        const result = await api(
          `/api/golden-set/from-report/${encodeURIComponent(taskId)}`,
          { method: "POST" }
        );
        toast(`已加入 ${result.added} 条（跳过 ${result.skipped} 条），正在打开效果评估`, "ok");
        window.setTimeout(() => {
          window.location.href = `/eval?keyword=${encodeURIComponent(result.keyword || "")}`;
        }, 500);
      } catch (error) {
        toast(error.message, "error");
        button.disabled = false;
        button.textContent = original;
      }
    });
  });

  /* ---------- data purge ---------- */

  async function runPurge(dryRun) {
    const daysInput = $("#purgeDays");
    const resultBox = $("#purgeResult");
    const days = Number.parseInt(daysInput ? daysInput.value : "7", 10);
    if (Number.isNaN(days) || days < 0) {
      toast("请输入有效的保留天数", "error");
      return;
    }
    if (!dryRun && !window.confirm(`确认清理 ${days} 天前的终态任务与报告文件？此操作不可恢复。`)) return;
    try {
      const result = await api("/api/data/purge", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ days, dry_run: dryRun }),
      });
      if (resultBox) {
        resultBox.hidden = false;
        resultBox.textContent = JSON.stringify(result, null, 2);
      }
      toast(dryRun ? "已完成清理预览" : `已清理 ${result.tasks_deleted || 0} 个任务`, "ok");
    } catch (error) {
      toast(error.message, "error");
    }
  }

  const purgePreview = $("#purgePreview");
  if (purgePreview) purgePreview.addEventListener("click", () => runPurge(true));
  const purgeExecute = $("#purgeExecute");
  if (purgeExecute) purgeExecute.addEventListener("click", () => runPurge(false));

  /* ---------- compare swap ---------- */

  const compareSwap = $("#compareSwap");
  if (compareSwap) {
    compareSwap.addEventListener("click", () => {
      const left = $("#compareLeft");
      const right = $("#compareRight");
      if (!left || !right) return;
      const temp = left.value;
      left.value = right.value;
      right.value = temp;
      const form = compareSwap.closest("form");
      if (form) form.submit();
    });
  }

  /* ---------- evidence target highlight ---------- */

  (function highlightEvidenceTarget() {
    if (!$(".source-item")) return;
    const params = new URLSearchParams(window.location.search);
    const raw = params.get("highlight") || (window.location.hash ? window.location.hash.slice(1) : "");
    if (!raw) return;
    const targetId = raw.replace(/^#/, "");
    let target = document.getElementById(targetId);
    if (!target) {
      const commentId = targetId.replace(/^comment-/, "");
      target = document.querySelector(`[data-comment-id="${CSS.escape(commentId)}"]`);
    }
    if (!target) return;
    let node = target;
    while (node) {
      if (node.tagName === "DETAILS") node.open = true;
      node = node.parentElement;
    }
    target.classList.add("is-target");
    window.setTimeout(() => target.scrollIntoView({ behavior: "smooth", block: "center" }), 80);
  })();

  /* ---------- company facts verification panel ---------- */

  (function initCompanyFactsPanel() {
    const panel = $("[data-company-facts]");
    if (!panel) return;
    const taskId = panel.getAttribute("data-task-id") || "";
    const messageEl = $("[data-company-facts-message]", panel);
    const statusLabel = $("[data-cf-status-label]", panel);
    const statusPill = $("[data-cf-status-pill]", panel);

    function setMessage(text, tone) {
      if (messageEl) {
        messageEl.textContent = text || "";
        messageEl.dataset.tone = tone || "";
      }
      if (text) toast(text, tone || "ok");
    }

    function fieldValue(name) {
      const node = panel.querySelector(`[name="${name}"]`);
      return node ? String(node.value || "").trim() : "";
    }

    function splitCells(line, count) {
      return String(line || "")
        .split("|")
        .map((part) => part.trim())
        .concat(Array(Math.max(0, count)).fill(""))
        .slice(0, count);
    }

    function parseLineObjects(name, count, mapper) {
      const node = panel.querySelector(`[name="${name}"]`);
      if (!node) return [];
      return String(node.value || "")
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter(Boolean)
        .map((line) => mapper(splitCells(line, count)))
        .filter(Boolean);
    }

    function collectPayload() {
      return {
        company_name: fieldValue("company_name"),
        unified_social_credit_code: fieldValue("unified_social_credit_code"),
        legal_representative: fieldValue("legal_representative"),
        registered_capital: fieldValue("registered_capital"),
        paid_in_capital: fieldValue("paid_in_capital"),
        establishment_date: fieldValue("establishment_date"),
        business_status: fieldValue("business_status"),
        company_type: fieldValue("company_type"),
        registration_authority: fieldValue("registration_authority"),
        registered_address: fieldValue("registered_address"),
        business_scope: fieldValue("business_scope"),
        social_insurance_count: fieldValue("social_insurance_count"),
        shareholders: parseLineObjects("shareholders_text", 5, (cells) => {
          if (!cells[0]) return null;
          return {
            name: cells[0],
            ratio: cells[1],
            subscribed_capital: cells[2],
            paid_in_capital: cells[3],
            source_url: cells[4],
          };
        }),
        key_personnel: parseLineObjects("key_personnel_text", 2, (cells) => {
          if (!cells[0]) return null;
          return { name: cells[0], position: cells[1] };
        }),
        risk_items: parseLineObjects("risk_items_text", 4, (cells) => {
          if (!cells[0] && !cells[1]) return null;
          return {
            type: cells[0] || "待核实信号",
            title: cells[1] || cells[0],
            date: cells[2],
            status: "人工填写，待核验",
            source_url: cells[3],
          };
        }),
        verification_status: fieldValue("verification_status") || "user_verified",
        query_mode: fieldValue("query_mode") || "manual",
      };
    }

    function refreshStatus(companyFacts) {
      if (!companyFacts || typeof companyFacts !== "object") return;
      if (statusLabel) statusLabel.textContent = companyFacts.verification_status_label || "待核验";
      if (statusPill) {
        statusPill.className = `status-pill tone-${companyFacts.has_verified_business_info ? "ok" : "amber"}`;
      }
    }

    async function saveFacts() {
      const result = await api(`/api/tasks/${encodeURIComponent(taskId)}/company-facts`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectPayload()),
      });
      refreshStatus(result.company_facts);
      return result;
    }

    const saveBtn = $("[data-company-facts-save]", panel);
    if (saveBtn) {
      saveBtn.addEventListener("click", async () => {
        saveBtn.disabled = true;
        try {
          const result = await saveFacts();
          setMessage(result.message || "工商信息已保存", "ok");
        } catch (error) {
          setMessage(error.message || "保存工商信息失败", "error");
        } finally {
          saveBtn.disabled = false;
        }
      });
    }

    const regenerateBtn = $("[data-company-facts-regenerate]", panel);
    if (regenerateBtn) {
      regenerateBtn.addEventListener("click", async () => {
        regenerateBtn.disabled = true;
        try {
          await saveFacts();
          await api(`/api/tasks/${encodeURIComponent(taskId)}/report`, { method: "POST" });
          setMessage("已提交保存并生成新报告版本，正在刷新…", "ok");
          window.setTimeout(() => window.location.reload(), 900);
        } catch (error) {
          setMessage(error.message || "生成新报告失败", "error");
          regenerateBtn.disabled = false;
        }
      });
    }

    const searchBtn = $("[data-company-facts-search]", panel);
    if (searchBtn) {
      searchBtn.addEventListener("click", async () => {
        searchBtn.disabled = true;
        setMessage("正在通过公开网页搜索工商信息候选…", "ok");
        try {
          const result = await api(`/api/tasks/${encodeURIComponent(taskId)}/company-facts/search`, {
            method: "POST",
          });
          refreshStatus(result.company_facts);
          setMessage(result.message || "已获取公开候选，请核对官方公示", "ok");
          window.setTimeout(() => window.location.reload(), 900);
        } catch (error) {
          const data = error.data || {};
          refreshStatus(data.company_facts);
          setMessage(error.message || "搜索工商信息失败", "error");
          searchBtn.disabled = false;
        }
      });
    }
  })();
})();
