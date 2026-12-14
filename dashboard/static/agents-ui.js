/* Agents UI client — modular, removable with the /agents page.
   Efficient polling: 5s, ETag/304, paused while tab hidden,
   countdowns tick locally. All rendering via textContent/DOM
   (no innerHTML with server data). */
(function () {
  "use strict";
  var POLL_MS = 5000;
  var etag = null, timer = null, data = null, selected = "JARVIS";
  var $ = function (id) { return document.getElementById(id); };
  var esc = function (v) { return v == null ? "—" : String(v); };

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function ago(iso) {
    if (!iso) return "never";
    var s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
    if (s < 60) return Math.floor(s) + "s ago";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }
  function countdown(iso) {
    if (!iso) return "";
    var s = Math.floor((Date.parse(iso) - Date.now()) / 1000);
    if (s <= 0) return "reset due";
    var d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600),
        m = Math.floor(s % 3600 / 60);
    return "resets in " + (d ? d + "d " : "") + h + "h " + m + "m";
  }
  var STATUS_ICON = { running: "\u25cf", completed: "\u2713",
    awaiting_approval: "!", failed: "\u2715", expired: "\u25cb",
    pending: "\u25f7", online: "\u2713", working: "\u25cf",
    standby: "\u25f7", off: "\u25cb", planned: "\u25cb" };
  function quotaAlert(q) {
    if (!q || !q.alert_level || q.alert_level === "ok") return "";
    return " \u26a0 quota " + q.alert_level +
      (q.alert_level === "critical" ? " \u2014 reserve for urgent fixes"
       : q.alert_level === "warning" ? " \u2014 batch small tasks" : "");
  }
  function badge(status) {
    var map = { running: "b-green", completed: "b-green",
      awaiting_approval: "b-amber", failed: "b-red",
      expired: "b-neutral", pending: "b-accent" };
    var b = el("span", "badge " + (map[status] || "b-neutral"));
    b.append(el("span", null, STATUS_ICON[status] || "\u25cb"),
             document.createTextNode(status.replace(/_/g, " ")));
    return b;
  }

  function renderStats() {
    var box = $("aui-stats"); box.textContent = "";
    Object.keys(data.counts).forEach(function (status) {
      var card = el("div", "aui-stat" +
        (status === "awaiting_approval" && data.counts[status]
          ? " attention" : "") +
        (status === "failed" && data.counts[status] ? " failed" : ""));
      var label = el("span");
      label.append(el("span", null, STATUS_ICON[status] || "\u25cb"),
        document.createTextNode(status.replace(/_/g, " ")));
      card.append(el("b", null, data.counts[status]), label);
      box.append(card);
    });
  }

  function renderMap() {
    var byId = {};
    data.nodes.forEach(function (n) { byId[n.id] = n; });
    var svg = $("aui-edges"); svg.textContent = "";
    data.edges.forEach(function (e) {
      var a = byId[e.from], b = byId[e.to];
      if (!a || !b) return;
      var line = document.createElementNS(
        "http://www.w3.org/2000/svg", "line");
      line.setAttribute("x1", a.x); line.setAttribute("y1", a.y);
      line.setAttribute("x2", b.x); line.setAttribute("y2", b.y);
      var active = [a, b].some(function (n) {
        return n.counts && n.counts.running; });
      line.setAttribute("class", "aui-edge" + (active ? " active" : ""));
      svg.append(line);
    });
    var box = $("aui-nodes"); box.textContent = "";
    data.nodes.forEach(function (n) {
      var btn = el("button", "aui-node" +
        (n.id === selected ? " selected" : ""));
      btn.type = "button";
      btn.style.left = n.x + "%"; btn.style.top = n.y + "%";
      btn.setAttribute("aria-pressed", n.id === selected);
      var name = el("span", "name");
      name.append(el("span", "aui-dot " + n.status),
                  document.createTextNode(n.label));
      btn.append(name, el("div", "role", n.role));
      var pill = el("span", "aui-node-status " + n.status);
      pill.append(el("span", null, STATUS_ICON[n.status] || "\u25cb"),
                  document.createTextNode(n.status));
      btn.append(pill);
      var running = n.counts && n.counts.running;
      var queued = n.counts && n.counts.pending;
      if (running || queued) {
        btn.append(el("div", "meta",
          (running ? running + " running" : "") +
          (running && queued ? " · " : "") +
          (queued ? queued + " queued" : "")));
      } else if (n.last_activity_at) {
        btn.append(el("div", "meta", ago(n.last_activity_at)));
      }
      if (n.quota && n.quota.percent_remaining != null) {
        var bar = el("div", "aui-quota " +
          (n.quota.alert_level || "")), fill = el("i");
        fill.style.width = n.quota.percent_remaining + "%";
        bar.append(fill); btn.append(bar,
          el("div", "meta", Math.round(n.quota.percent_remaining) +
             "% quota · " + countdown(n.quota.reset_at) +
             quotaAlert(n.quota)));
      }
      btn.addEventListener("click", function () {
        selected = n.id; renderMap(); renderDetail();
      });
      box.append(btn);
    });
  }

  function renderDetail() {
    var n = data.nodes.filter(function (x) {
      return x.id === selected; })[0];
    var box = $("aui-detail"); box.textContent = "";
    if (!n) return;
    var bits = [["Node", n.label], ["Status", n.status],
      ["Role", n.role],
      ["Last claim", n.last_claim_at ? ago(n.last_claim_at) : "—"],
      ["Last activity", n.last_activity_at
        ? ago(n.last_activity_at) : "—"]];
    if (n.quota) {
      bits.push(["Quota", n.quota.percent_remaining == null ? "—"
        : Math.round(n.quota.percent_remaining) + "% remaining" +
          quotaAlert(n.quota)],
        ["Quota reset", n.quota.reset_at
          ? countdown(n.quota.reset_at) : "—"]);
    }
    bits.forEach(function (pair) {
      var s = el("span");
      s.append(el("b", null, pair[0] + ": "),
               document.createTextNode(esc(pair[1])));
      box.append(s);
    });
  }

  function renderJobs() {
    $("aui-jobs-count").textContent =
      data.jobs.length + " shown";
    var box = $("aui-jobs"); box.textContent = "";
    if (!data.jobs.length) {
      box.append(el("p", "empty", "No jobs match these filters."));
      return;
    }
    data.jobs.forEach(function (job) {
      var row = el("div", "aui-job");
      var grow = el("div", "grow");
      grow.append(el("div", "title",
        "#" + job.id + " " + job.type + " → " + job.agent),
        el("div", "sub", "created " + ago(job.created_at) +
          " · attempts " + job.attempts +
          (job.claimed_by ? " · claimed by " + job.claimed_by +
            " " + ago(job.claimed_at) : "") +
          " · expires " + ago(job.expires_at).replace(" ago", "") +
          (job.timeout_seconds ? " · timeout " +
            Math.round(job.timeout_seconds / 60) + "m" : "") +
          (job.screenshot ? " · screenshot " + job.screenshot.status +
            (job.screenshot.status === "stored" &&
             job.screenshot.seconds_until_expiry != null
              ? ", auto-deletes in " +
                Math.ceil(job.screenshot.seconds_until_expiry / 3600) + "h"
              : "") : "")));
      row.append(badge(job.status), grow);
      if (job.status === "awaiting_approval") {
        var btn = el("button", "aui-approve", "Approve");
        btn.type = "button";
        btn.addEventListener("click", function () { approve(job, btn); });
        row.append(btn);
      }
      box.append(row);
    });
  }

  function renderApprovals() {
    var box = $("aui-approvals"); box.textContent = "";
    data.jobs.filter(function (j) {
      return j.status === "awaiting_approval";
    }).slice(0, 3).forEach(function (job) {
      var card = el("div", "aui-approval-card");
      card.append(
        el("div", "t", "! Approval needed"),
        el("div", "s", "#" + job.id + " " + job.type + " \u2192 " +
           job.agent + " \u00b7 created " + ago(job.created_at)));
      var btn = el("button", "aui-approve", "Approve");
      btn.type = "button";
      btn.addEventListener("click", function () { approve(job, btn); });
      card.append(btn);
      box.append(card);
    });
  }

  function renderAgentList() {
    var box = $("aui-agent-list"); box.textContent = "";
    data.nodes.forEach(function (n) {
      var row = el("button", "aui-agent-row" +
        (n.id === selected ? " selected" : ""));
      row.type = "button";
      row.setAttribute("aria-pressed", n.id === selected);
      var grow = el("span", "grow");
      grow.append(el("div", "nm", n.label),
                  el("div", "rl", n.role));
      var pill = el("span", "aui-node-status " + n.status);
      pill.append(el("span", null, STATUS_ICON[n.status] || "\u25cb"),
                  document.createTextNode(n.status));
      row.append(el("span", "aui-dot " + n.status), grow, pill);
      row.addEventListener("click", function () {
        selected = n.id; renderMap(); renderDetail(); renderAgentList();
      });
      box.append(row);
    });
  }

  function fmtS(v) {
    if (v == null) return "\u2014";
    return v < 90 ? v + "s" : Math.round(v / 60) + "m";
  }
  function renderMetrics() {
    var m = data.metrics || {};
    var box = $("aui-metrics"); box.textContent = "";
    [["Success rate", m.success_rate == null ? "\u2014"
        : m.success_rate + "%"],
     ["Throughput /h", m.throughput_per_hour == null ? "\u2014"
        : m.throughput_per_hour],
     ["Latency p50", fmtS(m.latency_p50_s)],
     ["Latency p95", fmtS(m.latency_p95_s)],
     ["Completed 24h", m.completed_24h || 0],
     ["Total jobs", m.total || 0]].forEach(function (pair) {
      var card = el("div", "aui-metric");
      card.append(el("b", null, pair[1]), el("span", null, pair[0]));
      box.append(card);
    });
    var tele = $("aui-telemetry"); tele.textContent = "";
    var any = false;
    Object.keys(data.quota || {}).forEach(function (agent) {
      var q = data.quota[agent];
      if (!q || q.percent_remaining == null) return;
      any = true;
      var wrap = el("div", "aui-tele");
      var row = el("div", "row");
      row.append(el("span", null, agent + "-AG quota"),
        el("span", null, Math.round(q.percent_remaining) + "% \u00b7 " +
           countdown(q.reset_at) + quotaAlert(q)));
      var bar = el("div", "bar " + (q.alert_level || "")), fill = el("i");
      fill.style.width = q.percent_remaining + "%";
      bar.append(fill); wrap.append(row, bar); tele.append(wrap);
    });
    if (!any) tele.append(el("p", "empty", "No quota readings yet."));
    var bt = $("aui-by-type"); bt.textContent = "";
    (data.by_type || []).forEach(function (t) {
      var row = el("div", "aui-type-row");
      row.append(el("span", null, t.type),
        el("span", null, t.total + " \u00b7 \u2713 " +
           (t.completed || 0) + " \u00b7 \u2715 " + (t.failed || 0)));
      bt.append(row);
    });
    if (!(data.by_type || []).length)
      bt.append(el("p", "empty", "No jobs yet."));
  }

  function renderHeatmap() {
    var box = $("aui-heatmap"); box.textContent = "";
    var h = data.heatmap || { cells: [], max: 0 };
    var days = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
    (h.cells || []).forEach(function (rowCells, dow) {
      var row = el("div", "aui-heat-row");
      row.append(el("span", "dow", days[dow]));
      rowCells.forEach(function (c, hr) {
        var cell = el("span", "aui-heat-cell");
        if (c && h.max) {
          var a = 0.18 + 0.82 * (c / h.max);
          cell.style.background = "rgba(129,140,248," + a + ")";
          if (c === h.max)
            cell.style.boxShadow = "0 0 8px rgba(167,139,250,.8)";
        }
        cell.title = days[dow] + " " + hr + ":00 UTC \u00b7 " + c +
          " job" + (c === 1 ? "" : "s");
        row.append(cell);
      });
      box.append(row);
    });
  }

  function renderSparks() {
    var box = $("aui-sparks"); box.textContent = "";
    var defs = [["Created", "created", "#a78bfa"],
                ["Completed", "completed", "#4ade80"],
                ["Failed", "failed", "#fb7185"]];
    defs.forEach(function (def) {
      var vals = (data.series || {})[def[1]] || [];
      var max = Math.max.apply(null, vals.concat([1]));
      var wrap = el("div", "aui-spark");
      var row = el("div", "row");
      row.append(el("span", null, def[0] + " \u00b7 24h"),
        el("span", null, vals.reduce(function (a, b) { return a + b; }, 0) +
           " total"));
      var svg = document.createElementNS(
        "http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 230 36");
      svg.setAttribute("preserveAspectRatio", "none");
      svg.setAttribute("aria-hidden", "true");
      var pts = vals.map(function (v, i) {
        return (i * 10) + "," + (34 - 30 * v / max);
      }).join(" ");
      var line = document.createElementNS(
        "http://www.w3.org/2000/svg", "polyline");
      line.setAttribute("points", pts);
      line.setAttribute("fill", "none");
      line.setAttribute("stroke", def[2]);
      line.setAttribute("stroke-width", "2");
      svg.append(line);
      wrap.append(row, svg);
      box.append(wrap);
    });
  }

  function renderTimeline() {
    var box = $("aui-timeline"); box.textContent = "";
    if (!data.timeline.length) {
      box.append(el("li", null, "No job activity yet."));
      return;
    }
    data.timeline.forEach(function (ev) {
      var li = el("li");
      li.append(el("span", "dot"),
        el("div", null, "#" + ev.job_id + " " + ev.type + " · " +
           ev.event_type + " by " + esc(ev.actor)),
        el("div", "when", ago(ev.created_at) + " · " + ev.created_at));
      box.append(li);
    });
  }

  function fillFilters() {
    var form = $("aui-filters");
    [["agent", data.agents], ["status", data.job_statuses],
     ["type", data.job_types]].forEach(function (pair) {
      var select = form.elements[pair[0]], current = select.value;
      select.textContent = "";
      select.append(new Option("All", ""));
      pair[1].forEach(function (v) {
        select.append(new Option(v.replace(/_/g, " "), v)); });
      select.value = current;
    });
  }

  function render() {
    renderStats(); renderMap(); renderDetail();
    renderJobs(); renderApprovals(); renderTimeline(); fillFilters();
    renderAgentList(); renderMetrics(); renderHeatmap(); renderSparks();
    var live = $("aui-live");
    live.classList.remove("paused");
    live.lastChild.textContent = "Live";
    $("aui-updated").textContent = "Updated " + ago(data.generated_at);
    $("aui-error").textContent = "";
  }

  function approve(job, btn) {
    btn.disabled = true; btn.textContent = "Approving…";
    var csrf = document.querySelector(
      'meta[name="csrf-token"]').content;
    var body = new FormData();
    body.append("csrf_token", csrf);
    fetch("/agents/jobs/" + job.id + "/approve", {
      method: "POST", body: body
    }).then(function (r) {
      if (!r.ok) throw new Error("approve failed (" + r.status + ")");
      etag = null; return load();
    }).catch(function (err) {
      btn.disabled = false; btn.textContent = "Approve";
      $("aui-error").textContent = err.message;
    });
  }

  function load() {
    var params = new URLSearchParams(
      new FormData($("aui-filters")));
    var headers = {};
    if (etag) headers["If-None-Match"] = '"' + etag + '"';
    return fetch("/agents/data?" + params, { headers: headers })
      .then(function (r) {
        if (r.status === 304) return null;
        if (!r.ok) throw new Error("load failed (" + r.status + ")");
        etag = (r.headers.get("ETag") || "").replace(/"/g, "") || null;
        return r.json();
      })
      .then(function (fresh) {
        if (fresh) { data = fresh; render(); }
        else if (data) { renderDetail(); }
      })
      .catch(function (err) {
        $("aui-error").textContent = err.message;
        var live = $("aui-live");
        live.classList.add("paused");
        live.lastChild.textContent = "Paused";
      });
  }

  function schedule() {
    clearTimeout(timer);
    if (!document.hidden) timer = setTimeout(function () {
      load().then(schedule);
    }, POLL_MS);
  }
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) clearTimeout(timer);
    else load().then(schedule);
  });
  $("aui-filters").addEventListener("submit", function (ev) {
    ev.preventDefault(); etag = null; load();
  });
  setInterval(function () {  // local countdowns/ages, no network
    if (data && !document.hidden) { renderMap(); renderDetail(); }
  }, 60000);
  load().then(schedule);
})();
