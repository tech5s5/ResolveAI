(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const state = {
    accessToken: localStorage.getItem("resolveai_access_token") || "",
    refreshToken: localStorage.getItem("resolveai_refresh_token") || "",
    me: null,
    activePage: "overview",
    selectedConvId: null,
    selectedCustomerId: null,
    sseSource: null,
  };

  function showToast(msg) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.add("is-visible");
    setTimeout(() => el.classList.remove("is-visible"), 3800);
  }

  function esc(str) {
    const d = document.createElement("div");
    d.textContent = str == null ? "" : String(str);
    return d.innerHTML;
  }

  async function api(path, options = {}, retryRefresh = true) {
    const headers = { ...(options.headers || {}) };
    if (state.accessToken) headers.Authorization = `Bearer ${state.accessToken}`;
    const res = await fetch(path, { ...options, headers });

    if (res.status === 401 && retryRefresh && state.refreshToken && !path.includes("/auth/")) {
      const refreshed = await tryRefreshToken();
      if (refreshed) return api(path, options, false);
    }

    if (!res.ok) {
      let detail = res.statusText;
      try {
        const body = await res.json();
        detail = body.detail || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  async function tryRefreshToken() {
    try {
      const res = await fetch("/api/v1/auth/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: state.refreshToken }),
      });
      if (!res.ok) return false;
      const data = await res.json();
      setSessionTokens(data.access_token, data.refresh_token);
      return true;
    } catch (_) {
      return false;
    }
  }

  function setSessionTokens(access, refresh) {
    state.accessToken = access || "";
    state.refreshToken = refresh || "";
    localStorage.setItem("resolveai_access_token", state.accessToken);
    localStorage.setItem("resolveai_refresh_token", state.refreshToken);
  }

  function clearSession() {
    setSessionTokens("", "");
    state.me = null;
    if (state.sseSource) {
      state.sseSource.close();
      state.sseSource = null;
    }
    $("#sidebar")?.classList.remove("is-open");
    $("#appShell").hidden = true;
    $("#authScreen").hidden = false;
  }

  // ---------- Theme ----------
  const savedTheme = localStorage.getItem("resolveai_theme") || "dark";
  document.documentElement.setAttribute("data-theme", savedTheme);
  $("#themeToggle").addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("resolveai_theme", next);
  });

  // ---------- Auth Forms ----------
  $$(".auth-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".auth-tab").forEach((b) => b.classList.remove("is-active"));
      btn.classList.add("is-active");
      const mode = btn.dataset.authMode;
      $("#loginForm").hidden = mode !== "login";
      $("#registerForm").hidden = mode !== "register";
      $("#inviteForm").hidden = mode !== "invite";
      $("#resetForm").hidden = mode !== "reset";
      $("#authNotice").hidden = true;
    });
  });

  $("#loginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const data = await api("/api/v1/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: $("#loginEmail").value,
          password: $("#loginPassword").value,
        }),
      });
      setSessionTokens(data.access_token, data.refresh_token);
      await bootAuthenticatedApp();
    } catch (err) {
      showToast(`Login failed: ${err.message}`);
    }
  });

  $("#registerForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const data = await api("/api/v1/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          organization_name: $("#regOrgName").value,
          full_name: $("#regFullName").value,
          email: $("#regEmail").value,
          password: $("#regPassword").value,
        }),
      });
      setSessionTokens(data.access_token, data.refresh_token);
      showToast("Organization created");
      await bootAuthenticatedApp();
    } catch (err) {
      showToast(`Registration failed: ${err.message}`);
    }
  });

  $("#inviteForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const data = await api("/api/v1/organizations/invitations/accept", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          token: $("#invToken").value,
          full_name: $("#invName").value,
          password: $("#invPassword").value,
        }),
      });
      setSessionTokens(data.access_token, data.refresh_token);
      showToast("Joined organization");
      await bootAuthenticatedApp();
    } catch (err) {
      showToast(`Invite failed: ${err.message}`);
    }
  });

  $("#resetForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const data = await api("/api/v1/auth/password-reset/request", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: $("#resetEmail").value }),
      });
      $("#resetConfirmBox").hidden = false;
      const notice = $("#authNotice");
      notice.hidden = false;
      notice.textContent = data.dev_reset_token
        ? `Dev reset token: ${data.dev_reset_token}`
        : "If that email exists, a reset token has been dispatched.";
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#confirmResetBtn").addEventListener("click", async () => {
    try {
      await api("/api/v1/auth/password-reset/confirm", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          token: $("#resetTokenInput").value,
          new_password: $("#resetNewPassword").value,
        }),
      });
      showToast("Password updated. Please sign in.");
      $$(".auth-tab")[0].click();
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#logoutBtn").addEventListener("click", async () => {
    try {
      await api("/api/v1/auth/logout", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: state.refreshToken }),
      });
    } catch (_) {}
    clearSession();
  });

  // ---------- App Boot & Navigation ----------
  async function bootAuthenticatedApp() {
    if (!state.accessToken) return clearSession();
    try {
      const me = await api("/api/v1/auth/me");
      state.me = me;
      $("#authScreen").hidden = true;
      $("#appShell").hidden = false;
      $("#sidebarUserName").textContent = me.full_name;
      $("#sidebarUserRole").textContent = me.role;

      const switcher = $("#orgSwitcher");
      switcher.innerHTML = (me.organizations || [])
        .map((o) => `<option value="${esc(o.id)}" ${o.id === me.organization_id ? "selected" : ""}>${esc(o.name)} (${esc(o.role)})</option>`)
        .join("");

      connectLiveSSE();
      loadPage(state.activePage);
    } catch (_) {
      clearSession();
    }
  }

  $("#orgSwitcher").addEventListener("change", async (e) => {
    try {
      const data = await api("/api/v1/auth/switch-organization", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ organization_id: e.target.value }),
      });
      setSessionTokens(data.access_token, data.refresh_token);
      await bootAuthenticatedApp();
      showToast(`Switched to ${data.organization.name}`);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#mobileMenuBtn").addEventListener("click", () => $("#sidebar").classList.toggle("is-open"));

  $$(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".nav-item").forEach((b) => b.classList.remove("is-active"));
      btn.classList.add("is-active");
      $$(".page").forEach((p) => p.classList.remove("is-active"));
      state.activePage = btn.dataset.page;
      $(`#page-${state.activePage}`).classList.add("is-active");
      $("#pageTitle").textContent = btn.textContent.replace(/\d+$/, "").trim();
      $("#sidebar").classList.remove("is-open");
      loadPage(state.activePage);
    });
  });

  function connectLiveSSE() {
    if (state.sseSource) state.sseSource.close();
    if (!state.accessToken) return;
    const pulseEl = $("#livePulse");
    const es = new EventSource(`/api/v1/events/stream?token=${encodeURIComponent(state.accessToken)}`);
    es.onopen = () => {
      if (pulseEl) pulseEl.innerHTML = `<span class="dot"></span> Live SSE`;
    };
    es.onerror = () => {
      if (pulseEl) pulseEl.innerHTML = `<span class="dot" style="background:var(--warning);"></span> Reconnecting...`;
    };
    es.addEventListener("pulse", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        $("#navApprovalBadge").textContent = d.pending_approvals ?? 0;
        if (pulseEl) pulseEl.innerHTML = `<span class="dot"></span> Live SSE`;
      } catch (_) {}
    });
    state.sseSource = es;
  }

  async function loadPage(page) {
    if (page === "overview") return loadOverview();
    if (page === "inbox") return loadConversations();
    if (page === "customers") return loadCustomers();
    if (page === "agents") return loadAgents();
    if (page === "knowledge") return loadKnowledgeBase();
    if (page === "approvals") return loadApprovals();
    if (page === "integrations") return loadIntegrations();
    if (page === "evaluations") return loadEvaluations();
    if (page === "observability") return loadObservability();
    if (page === "analytics") return loadAnalyticsAndVoice();
    if (page === "team") return loadTeam();
    if (page === "settings") return loadOrgSettings();
  }

  // ---------- 1. Overview ----------
  async function loadOverview(dateFrom = "", dateTo = "") {
    try {
      const qs = new URLSearchParams();
      if (dateFrom) qs.set("date_from", dateFrom);
      if (dateTo) qs.set("date_to", dateTo);
      const data = await api(`/api/v1/analytics/overview?${qs.toString()}`);
      $("#navApprovalBadge").textContent = data.pending_approvals;
      const tiles = [
        ["Active Conversations", data.active_conversations],
        ["Total Conversations", data.total_conversations],
        ["Resolved", data.resolved_conversations],
        ["Escalated", data.escalated_conversations],
        ["Pending Approvals", data.pending_approvals],
        ["Active AI Agents", data.active_ai_agents],
        ["Failed Executions", data.failed_agent_executions],
        ["Avg Latency", `${Math.round(data.avg_response_latency_ms)} ms`],
        ["Tokens Used", data.token_consumption.toLocaleString()],
        ["Est. AI Cost", `$${data.estimated_ai_cost_usd.toFixed(4)}`],
        ["Customer Satisfaction", data.customer_satisfaction != null ? `${data.customer_satisfaction}/5` : "N/A"],
      ];
      $("#overviewKpis").innerHTML = tiles
        .map(([k, v]) => `<div class="kpi-tile"><div class="kpi-label">${esc(k)}</div><div class="kpi-value">${esc(v)}</div></div>`)
        .join("");

      const trends = data.resolution_trends || [];
      $("#trendChartWrap").innerHTML = trends.length
        ? renderBarChartSVG(trends)
        : `<p class="muted">No conversation trend data yet. Start a conversation in Inbox to populate real metrics.</p>`;

      const channels = Object.entries(data.channel_breakdown || {});
      $("#channelChartWrap").innerHTML = channels.length
        ? channels
            .map(([ch, cnt]) => `<div class="kpi-tile" style="margin-bottom:8px;"><div class="kpi-label">${esc(ch)}</div><div class="kpi-value">${cnt}</div></div>`)
            .join("")
        : `<p class="muted">No channel activity recorded yet.</p>`;
    } catch (err) {
      if (String(err.message || "").includes("Missing required permission")) {
        $("#overviewKpis").innerHTML = `<div class="kpi-tile"><div class="kpi-label">Access Scope</div><div class="kpi-value" style="font-size:1rem;">Role-Restricted Overview</div></div>`;
        $("#trendChartWrap").innerHTML = `<p class="muted">Analytics overview requires supervisor or admin permissions. Use Inbox or Customers from the sidebar.</p>`;
        $("#channelChartWrap").innerHTML = `<p class="muted">Role: ${esc(state.me?.role || "support_agent")}</p>`;
        return;
      }
      showToast(err.message);
    }
  }
  $("#refreshOverviewBtn").addEventListener("click", () => loadOverview());

  function renderBarChartSVG(trends) {
    const maxVal = Math.max(1, ...trends.map((t) => t.total));
    const w = 440;
    const h = 180;
    const barW = Math.max(18, Math.floor((w - 40) / trends.length) - 8);
    const bars = trends
      .map((t, i) => {
        const x = 24 + i * (barW + 8);
        const bh = Math.round((t.total / maxVal) * 120);
        const rh = Math.round((t.resolved / maxVal) * 120);
        return `
          <rect x="${x}" y="${145 - bh}" width="${barW}" height="${bh}" rx="4" fill="rgba(99,102,241,0.35)" />
          <rect x="${x}" y="${145 - rh}" width="${barW}" height="${rh}" rx="4" fill="#10b981" />
          <text x="${x + barW / 2}" y="164" text-anchor="middle" font-size="10" fill="currentColor">${esc(t.date.slice(5))}</text>
        `;
      })
      .join("");
    return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="190" style="color:var(--text-dim);">${bars}</svg>`;
  }

  // ---------- 2. Inbox ----------
  async function loadConversations() {
    try {
      const qs = new URLSearchParams();
      if ($("#inboxSearch").value) qs.set("q", $("#inboxSearch").value);
      if ($("#inboxStatusFilter").value) qs.set("status", $("#inboxStatusFilter").value);
      if ($("#inboxChannelFilter").value) qs.set("channel", $("#inboxChannelFilter").value);
      const rows = await api(`/api/v1/conversations?${qs.toString()}`);
      const list = $("#conversationList");
      if (!rows.length) {
        list.innerHTML = `<p class="muted">No conversations match current filters.</p>`;
        return;
      }
      list.innerHTML = rows
        .map(
          (c) => `
          <div class="conv-item ${c.id === state.selectedConvId ? "is-selected" : ""}" data-id="${esc(c.id)}">
            <div style="display:flex;justify-content:space-between;">
              <strong>${esc(c.customer_name)}</strong>
              <span class="pill">${esc(c.status)}</span>
            </div>
            <div class="muted" style="margin-top:4px;">${esc(c.subject || c.thread_id)}</div>
            <div class="muted" style="font-size:0.72rem;margin-top:4px;">${esc(c.channel)}</div>
          </div>`
        )
        .join("");
      $$(".conv-item", list).forEach((el) => el.addEventListener("click", () => openConversation(el.dataset.id)));
    } catch (err) {
      showToast(err.message);
    }
  }
  $("#inboxSearch").addEventListener("input", loadConversations);
  $("#inboxStatusFilter").addEventListener("change", loadConversations);
  $("#inboxChannelFilter").addEventListener("change", loadConversations);

  $("#newConvBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/v1/conversations", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ subject: "Support Conversation", channel: "web" }),
      });
      await loadConversations();
      await openConversation(res.conversation_id);
    } catch (err) {
      showToast(err.message);
    }
  });

  async function openConversation(convId) {
    state.selectedConvId = convId;
    try {
      const d = await api(`/api/v1/conversations/${convId}`);
      $("#convDetailTitle").textContent = d.subject || d.thread_id;
      $("#convDetailMeta").textContent = `Channel: ${d.channel} · Status: ${d.status} · Takeover: ${d.human_takeover ? "Human" : "AI"}`;
      $("#convActions").hidden = false;
      $("#toggleTakeoverBtn").textContent = d.human_takeover ? "Resume AI" : "Human Takeover";

      const msgBox = $("#convMessages");
      msgBox.innerHTML = (d.messages || [])
        .map((m) => `<div class="msg msg-${esc(m.sender_type)}">${esc(m.content)}</div>`)
        .join("") || `<p class="muted">No messages yet. Send a message below.</p>`;
      msgBox.scrollTop = msgBox.scrollHeight;

      const side = $("#convCustomerContext");
      const custHtml = d.customer
        ? `<div><strong>${esc(d.customer.name)}</strong><div class="muted">${esc(d.customer.email)}</div><h4 style="margin:12px 0 6px;">Orders (${d.customer.orders.length})</h4>${d.customer.orders.map((o) => `<div class="muted">#${o.id} ${esc(o.product_name)} ($${o.amount}) - ${esc(o.status)}</div>`).join("")}<h4 style="margin:12px 0 6px;">Memories (${d.customer.memories.length})</h4>${d.customer.memories.map((m) => `<div class="muted">• ${esc(m.summary)}</div>`).join("")}</div>`
        : `<p class="muted">No linked customer record.</p>`;
      const execHtml = `<h4 style="margin:14px 0 6px;">Agent Execution Trace (${d.executions.length})</h4>` +
        (d.executions.map((e) => `<div class="muted" style="margin-bottom:6px;">[${esc(e.status)}] ${esc(e.agent_name)} (${Math.round(e.latency_ms)}ms, ${e.total_tokens} tok)</div>`).join("") || `<p class="muted">None</p>`);
      side.innerHTML = custHtml + execHtml;
      loadConversations();
    } catch (err) {
      showToast(err.message);
    }
  }

  $("#convReplyForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedConvId) return showToast("Select a conversation first");
    const content = $("#convReplyInput").value.trim();
    if (!content) return;
    $("#convReplyInput").value = "";
    try {
      await api(`/api/v1/conversations/${state.selectedConvId}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content, sender_type: $("#replySenderMode").value }),
      });
      await openConversation(state.selectedConvId);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#toggleTakeoverBtn").addEventListener("click", async () => {
    if (!state.selectedConvId) return;
    const isResuming = $("#toggleTakeoverBtn").textContent.includes("Resume");
    await api(`/api/v1/conversations/${state.selectedConvId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ human_takeover: !isResuming }),
    });
    openConversation(state.selectedConvId);
  });

  $("#resolveConvBtn").addEventListener("click", async () => {
    if (!state.selectedConvId) return;
    await api(`/api/v1/conversations/${state.selectedConvId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: "resolved" }),
    });
    openConversation(state.selectedConvId);
  });

  // ---------- 3. Customers ----------
  $("#addCustomerToggle").addEventListener("click", () => {
    $("#addCustomerForm").hidden = !$("#addCustomerForm").hidden;
  });
  $("#addCustomerForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/v1/customers", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: $("#custName").value,
          email: $("#custEmail").value,
          phone: $("#custPhone").value || null,
        }),
      });
      $("#addCustomerForm").reset();
      $("#addCustomerForm").hidden = true;
      loadCustomers();
    } catch (err) {
      showToast(err.message);
    }
  });

  async function loadCustomers() {
    try {
      const q = encodeURIComponent($("#customerSearch").value || "");
      const rows = await api(`/api/v1/customers?q=${q}`);
      $("#customersTable tbody").innerHTML = rows
        .map((c) => `<tr data-id="${c.id}" style="cursor:pointer;"><td>${c.id}</td><td>${esc(c.name)}</td><td>${esc(c.email)}</td><td>${esc(c.phone || "—")}</td></tr>`)
        .join("");
      $$("#customersTable tbody tr").forEach((tr) => tr.addEventListener("click", () => loadCustomerDetail(tr.dataset.id)));
    } catch (err) {
      showToast(err.message);
    }
  }
  $("#customerSearch").addEventListener("input", loadCustomers);

  async function loadCustomerDetail(custId) {
    state.selectedCustomerId = custId;
    try {
      const c = await api(`/api/v1/customers/${custId}`);
      $("#customerDetailBody").innerHTML = `
        <div><strong>${esc(c.name)}</strong> (${esc(c.email)})</div>
        <h4 style="margin:12px 0 6px;">Persistent Memories</h4>
        <form id="addMemForm" class="inline-form">
          <input type="text" id="memSummary" placeholder="Memory summary..." required />
          <select id="memType"><option value="preference">Preference</option><option value="issue">Issue</option><option value="resolution">Resolution</option><option value="fact">Fact</option></select>
          <button type="submit" class="btn btn-primary btn-sm">Add Memory</button>
        </form>
        ${(c.memories || []).map((m) => `<div class="agent-card" style="margin-bottom:8px;"><div><strong>[${esc(m.memory_type)}]</strong> ${esc(m.summary)}</div><button class="btn btn-reject btn-sm del-mem" data-mid="${esc(m.id)}" style="margin-top:6px;">Delete</button></div>`).join("") || `<p class="muted">No memories stored.</p>`}
      `;
      $("#addMemForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        await api(`/api/v1/customers/${custId}/memories`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            memory_type: $("#memType").value,
            content: $("#memSummary").value,
            summary: $("#memSummary").value,
          }),
        });
        loadCustomerDetail(custId);
      });
      $$(".del-mem").forEach((b) =>
        b.addEventListener("click", async () => {
          await api(`/api/v1/customers/${custId}/memories/${b.dataset.mid}`, { method: "DELETE" });
          loadCustomerDetail(custId);
        })
      );
    } catch (err) {
      showToast(err.message);
    }
  }

  // ---------- 4. AI Agents ----------
  async function loadAgents() {
    try {
      const [agents, execs] = await Promise.all([api("/api/v1/agents"), api("/api/v1/agents/executions")]);
      $("#agentsGrid").innerHTML = agents
        .map(
          (a) => `
          <div class="agent-card">
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <strong>${esc(a.name)}</strong>
              <span class="pill ${a.enabled ? "pill-success" : "pill-danger"}">${a.enabled ? "Enabled" : "Disabled"}</span>
            </div>
            <div class="muted" style="margin:6px 0;">${esc(a.description)}</div>
            <div class="muted" style="font-size:0.75rem;">Model: ${esc(a.model_name)}</div>
            <button class="btn btn-ghost btn-sm toggle-agent" data-id="${esc(a.id)}" data-enabled="${a.enabled}" style="margin-top:8px;">${a.enabled ? "Disable" : "Enable"}</button>
          </div>`
        )
        .join("");
      $$(".toggle-agent").forEach((btn) =>
        btn.addEventListener("click", async () => {
          await api(`/api/v1/agents/${btn.dataset.id}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: btn.dataset.enabled !== "true" }),
          });
          loadAgents();
        })
      );

      $("#executionsTable tbody").innerHTML = execs
        .map((e) => `<tr><td>${esc(e.created_at.slice(0, 19))}</td><td>${esc(e.agent_name)}</td><td><span class="pill">${esc(e.status)}</span></td><td>${Math.round(e.latency_ms)}ms</td><td>${e.total_tokens}</td><td>$${e.estimated_cost_usd.toFixed(5)}</td><td>${esc(e.output_summary.slice(0, 120))}</td></tr>`)
        .join("");
    } catch (err) {
      showToast(err.message);
    }
  }
  $("#refreshAgentsBtn").addEventListener("click", loadAgents);

  // ---------- 5. Knowledge Base ----------
  async function loadKnowledgeBase() {
    try {
      const [kbs, docs] = await Promise.all([api("/api/v1/knowledge-bases"), api("/api/v1/knowledge-bases/documents")]);
      $("#kbSelect").innerHTML = kbs.map((k) => `<option value="${esc(k.id)}">${esc(k.name)} (${k.document_count} docs)</option>`).join("");
      $("#docsTable tbody").innerHTML = docs
        .map((d) => `<tr><td>${esc(d.title)}</td><td>${esc(d.category)}</td><td>${d.chunk_count}</td><td><button class="btn btn-reject btn-sm del-doc" data-id="${esc(d.id)}">Delete</button></td></tr>`)
        .join("");
      $$(".del-doc").forEach((b) =>
        b.addEventListener("click", async () => {
          await api(`/api/v1/knowledge-bases/documents/${b.dataset.id}`, { method: "DELETE" });
          loadKnowledgeBase();
        })
      );
    } catch (err) {
      showToast(err.message);
    }
  }

  $("#ingestDocForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/v1/knowledge-bases/documents", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          knowledge_base_id: $("#kbSelect").value || null,
          title: $("#docTitle").value,
          category: $("#docCategory").value,
          intent: $("#docIntent").value,
          content: $("#docContent").value,
        }),
      });
      $("#docTitle").value = "";
      $("#docContent").value = "";
      showToast("Document indexed for tenant");
      loadKnowledgeBase();
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#ragTestForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await api("/api/v1/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: $("#ragQueryInput").value,
          mode: $("#ragMode").value,
          use_reranker: $("#ragReranker").checked,
        }),
      });
      const box = $("#ragResultBox");
      box.hidden = false;
      box.textContent = `${res.answer}\n\nLatency: ${Math.round(res.latency.total_ms)}ms | Citations: ${res.citations.map((c) => c.chunk_id).join(", ")}`;
    } catch (err) {
      showToast(err.message);
    }
  });

  // ---------- 6. Approvals ----------
  async function loadApprovals() {
    try {
      const st = $("#approvalStatusFilter").value;
      const rows = await api(`/api/v1/approvals${st ? `?status=${encodeURIComponent(st)}` : ""}`);
      $("#approvalsTable tbody").innerHTML = rows
        .map(
          (a) => `
          <tr>
            <td><code>${esc(a.id.slice(0, 8))}</code></td>
            <td>${esc(a.action_type)}</td>
            <td>${a.order_id ? `Order #${a.order_id}` : esc(a.payload_preview?.tool_name || "—")}</td>
            <td>$${Number(a.amount || 0).toFixed(2)}</td>
            <td><span class="pill">${esc(a.status)}</span></td>
            <td>${esc(a.reason)} <div class="muted">${esc(JSON.stringify(a.payload_preview))}</div></td>
            <td>${esc(a.expires_at.slice(0, 16))}</td>
            <td>${
              a.status === "pending"
                ? `<button class="btn btn-approve btn-sm decide-appr" data-id="${esc(a.id)}" data-ok="true">Approve</button> <button class="btn btn-reject btn-sm decide-appr" data-id="${esc(a.id)}" data-ok="false">Reject</button>`
                : esc(a.decision_reason || a.status)
            }</td>
          </tr>`
        )
        .join("");
      $$(".decide-appr").forEach((btn) =>
        btn.addEventListener("click", async () => {
          try {
            const approved = btn.dataset.ok === "true";
            await api(`/api/v1/approvals/${btn.dataset.id}`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ approved, reason: approved ? "Approved in Approval Center" : "Rejected in Approval Center" }),
            });
            showToast(approved ? "Approved and executed" : "Rejected");
            loadApprovals();
          } catch (err) {
            showToast(err.message);
          }
        })
      );
    } catch (err) {
      showToast(err.message);
    }
  }
  $("#approvalStatusFilter").addEventListener("change", loadApprovals);
  $("#refreshApprovalsBtn").addEventListener("click", loadApprovals);

  // ---------- 7. Integrations ----------
  async function loadIntegrations() {
    try {
      const [ints, logs] = await Promise.all([api("/api/v1/integrations"), api("/api/v1/integrations/logs")]);
      $("#integrationsList").innerHTML = ints
        .map(
          (i) => `
          <div class="agent-card" style="margin-bottom:8px;">
            <strong>${esc(i.name)}</strong> (${esc(i.connector_type)})
            <div class="muted">Tools: ${esc(i.tools_schema.map((t) => t.name).join(", "))}</div>
          </div>`
        )
        .join("") || `<p class="muted">No integrations registered yet.</p>`;
      $("#toolLogsTable tbody").innerHTML = logs
        .map((l) => `<tr><td>${esc(l.tool_name)}</td><td><span class="pill">${esc(l.status)}</span></td><td>${Math.round(l.latency_ms)}ms</td><td>${esc(l.created_at.slice(0, 19))}</td></tr>`)
        .join("");
    } catch (err) {
      showToast(err.message);
    }
  }

  $("#addIntegrationForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const schema = JSON.parse($("#intSchema").value || "[]");
      const reqApp = $("#intApprovalTools").value.split(",").map((s) => s.trim()).filter(Boolean);
      await api("/api/v1/integrations", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: $("#intName").value,
          connector_type: $("#intType").value,
          endpoint_url: $("#intUrl").value,
          tools_schema: schema,
          requires_approval_tools: reqApp,
        }),
      });
      showToast("MCP Integration registered");
      loadIntegrations();
    } catch (err) {
      showToast(err.message);
    }
  });

  // ---------- 8. Evaluations ----------
  async function loadEvaluations() {
    try {
      const [datasets, runs] = await Promise.all([api("/api/v1/evaluations/datasets"), api("/api/v1/evaluations/runs")]);
      $("#evalDatasetSelect").innerHTML = `<option value="">Built-in Regression Baseline</option>` +
        datasets.map((d) => `<option value="${esc(d.id)}">${esc(d.name)} (${d.item_count} cases)</option>`).join("");
      $("#evalRunsTable tbody").innerHTML = runs
        .map(
          (r) => `
          <tr>
            <td>${esc(r.name)}</td>
            <td>${esc(r.prompt_version)}</td>
            <td>${esc(r.model_name)}</td>
            <td>${(r.avg_correctness * 100).toFixed(0)}%</td>
            <td>${(r.avg_groundedness * 100).toFixed(0)}%</td>
            <td>${(r.hallucination_rate * 100).toFixed(0)}%</td>
            <td>${(r.task_completion_rate * 100).toFixed(0)}%</td>
            <td><button class="btn btn-ghost btn-sm inspect-run" data-id="${esc(r.id)}">Inspect</button></td>
          </tr>`
        )
        .join("");
      $$(".inspect-run").forEach((b) =>
        b.addEventListener("click", async () => {
          const results = await api(`/api/v1/evaluations/runs/${b.dataset.id}/results`);
          $("#evalResultsBox").innerHTML = results
            .map((res) => `<div class="agent-card" style="margin-bottom:8px;"><strong>${esc(res.scenario_name)}</strong>: correctness=${res.answer_correctness}, grounded=${res.groundedness}, hallucination_risk=${res.hallucination_risk}</div>`)
            .join("");
        })
      );
    } catch (err) {
      showToast(err.message);
    }
  }

  $("#createDatasetForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/v1/evaluations/datasets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: $("#evalDsName").value, items: JSON.parse($("#evalDsItems").value || "[]") }),
      });
      showToast("Dataset saved");
      loadEvaluations();
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#runEvalForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/v1/evaluations/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          dataset_id: $("#evalDatasetSelect").value || null,
          name: $("#evalRunName").value,
          prompt_version: $("#evalPromptVer").value,
        }),
      });
      showToast("Evaluation completed");
      loadEvaluations();
    } catch (err) {
      showToast(err.message);
    }
  });

  // ---------- 9. Observability ----------
  async function loadObservability() {
    try {
      const [obs, audits] = await Promise.all([api("/api/v1/observability/summary"), api("/api/v1/organizations/current/audit-logs")]);
      const kpis = [
        ["OTel Status", obs.otel_enabled ? "Enabled" : "Disabled"],
        ["Total Executions", obs.total_executions],
        ["Error Rate", `${(obs.error_rate * 100).toFixed(1)}%`],
        ["Avg Agent Latency", `${Math.round(obs.avg_agent_latency_ms)} ms`],
        ["Avg Tool Latency", `${Math.round(obs.avg_tool_latency_ms)} ms`],
        ["Est. AI Cost", `$${obs.estimated_cost_usd.toFixed(5)}`],
      ];
      $("#obsKpis").innerHTML = kpis.map(([k, v]) => `<div class="kpi-tile"><div class="kpi-label">${esc(k)}</div><div class="kpi-value">${esc(v)}</div></div>`).join("");
      $("#spansTable tbody").innerHTML = (obs.recent_spans || [])
        .map((s) => `<tr><td>${esc(s.name)}</td><td><code>${esc(s.trace_id.slice(0, 14))}</code></td><td>${esc(JSON.stringify(s.attributes))}</td></tr>`)
        .join("");
      $("#auditTable tbody").innerHTML = audits
        .map((a) => `<tr><td>${esc(a.created_at.slice(0, 19))}</td><td>${esc(a.actor_email)}</td><td>${esc(a.action)}</td><td>${esc(a.resource_type)}</td></tr>`)
        .join("");
    } catch (err) {
      showToast(err.message);
    }
  }

  // ---------- 10. Analytics & Voice ----------
  async function loadAnalyticsAndVoice() {
    try {
      const sessions = await api("/api/v1/voice/sessions");
      $("#voiceSessionsTable tbody").innerHTML = sessions
        .map((s) => `<tr><td><code>${esc(s.id.slice(0, 8))}</code></td><td>${esc(s.provider)}</td><td>${s.duration_seconds.toFixed(1)}s</td><td>${esc(s.status)}</td><td>${s.transcript.length}</td></tr>`)
        .join("");
    } catch (err) {
      showToast(err.message);
    }
  }
  $("#applyAnalyticsBtn").addEventListener("click", () => {
    loadOverview($("#analyticsFrom").value, $("#analyticsTo").value);
    showToast("Date filter applied to Overview analytics");
  });
  $("#voiceTurnForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await api("/api/v1/voice/turn", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          transcript_text: $("#voiceTranscriptInput").value,
          escalate: $("#voiceEscalateCheck").checked,
        }),
      });
      const box = $("#voiceReplyBox");
      box.hidden = false;
      box.textContent = `AI Spoken Reply: ${res.reply_text}\nTTS Provider: ${res.tts.provider} (${res.tts.mime_type})`;
      loadAnalyticsAndVoice();
    } catch (err) {
      showToast(err.message);
    }
  });

  // ---------- 11. Team ----------
  async function loadTeam() {
    try {
      const members = await api("/api/v1/organizations/current/members");
      $("#membersTable tbody").innerHTML = members
        .map(
          (m) => `
          <tr>
            <td>${esc(m.full_name)}</td>
            <td>${esc(m.email)}</td>
            <td>
              <select class="role-sel" data-uid="${esc(m.user_id)}">
                <option value="support_agent" ${m.role === "support_agent" ? "selected" : ""}>Support Agent</option>
                <option value="supervisor" ${m.role === "supervisor" ? "selected" : ""}>Supervisor</option>
                <option value="org_admin" ${m.role === "org_admin" ? "selected" : ""}>Org Admin</option>
              </select>
            </td>
            <td><button class="btn btn-reject btn-sm rm-member" data-uid="${esc(m.user_id)}">Remove</button></td>
          </tr>`
        )
        .join("");
      $$(".role-sel").forEach((sel) =>
        sel.addEventListener("change", async () => {
          try {
            await api(`/api/v1/organizations/current/members/${sel.dataset.uid}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ role_name: sel.value }),
            });
            showToast("Role updated");
          } catch (err) {
            showToast(err.message);
          }
        })
      );
      $$(".rm-member").forEach((btn) =>
        btn.addEventListener("click", async () => {
          try {
            await api(`/api/v1/organizations/current/members/${btn.dataset.uid}`, { method: "DELETE" });
            loadTeam();
          } catch (err) {
            showToast(err.message);
          }
        })
      );
    } catch (err) {
      showToast(err.message);
    }
  }

  $("#inviteMemberForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await api("/api/v1/organizations/current/invitations", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: $("#inviteEmail").value, role_name: $("#inviteRole").value }),
      });
      const out = $("#inviteTokenOut");
      out.hidden = false;
      out.textContent = `Invite created for ${res.email} (${res.role}). Token: ${res.invite_token}`;
    } catch (err) {
      showToast(err.message);
    }
  });

  // ---------- 12. Settings ----------
  async function loadOrgSettings() {
    try {
      const org = await api("/api/v1/organizations/current");
      $("#setOrgName").value = org.name;
      $("#setRefundCap").value = org.refund_approval_cap;
      $("#setRetentionDays").value = org.retention_days;
      $("#setTokenLimit").value = org.monthly_token_limit;
      $("#setConvLimit").value = org.monthly_conversation_limit;
    } catch (err) {
      showToast(err.message);
    }
  }

  $("#orgSettingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/v1/organizations/current", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: $("#setOrgName").value,
          refund_approval_cap: Number($("#setRefundCap").value),
          retention_days: Number($("#setRetentionDays").value),
          monthly_token_limit: Number($("#setTokenLimit").value),
          monthly_conversation_limit: Number($("#setConvLimit").value),
        }),
      });
      showToast("Organization settings saved");
    } catch (err) {
      showToast(err.message);
    }
  });

  // Boot
  if (state.accessToken) bootAuthenticatedApp();
})();
