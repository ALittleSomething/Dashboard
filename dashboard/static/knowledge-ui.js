/* Knowledge page: browse/search vault, read notes, review proposals.
   All note text is escaped before the tiny Markdown pass — note
   content is untrusted and must never inject HTML. */
(function () {
  "use strict";
  var state = { folder: "", notes: [], proposal: null };
  var $ = function (id) { return document.getElementById(id); };
  var csrf = document.querySelector('meta[name="csrf-token"]').content;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;",
               '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function md(text) {
    var lines = esc(text).split("\n"), out = [], inCode = false, inList = false;
    lines.forEach(function (line) {
      if (line.trim().indexOf("```") === 0) {
        out.push(inCode ? "</pre>" : "<pre>"); inCode = !inCode; return;
      }
      if (inCode) { out.push(line); return; }
      var h = line.match(/^(#{1,3})\s+(.*)$/);
      var li = line.match(/^\s*[-*]\s+(.*)$/);
      if (li && !inList) { out.push("<ul>"); inList = true; }
      if (!li && inList) { out.push("</ul>"); inList = false; }
      var inline = function (s) {
        return s.replace(/`([^`]+)`/g, "<code>$1</code>")
                .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      };
      if (h) out.push("<h" + h[1].length + ">" + inline(h[2]) + "</h" + h[1].length + ">");
      else if (li) out.push("<li>" + inline(li[1]) + "</li>");
      else if (line.trim()) out.push("<p>" + inline(line) + "</p>");
    });
    if (inList) out.push("</ul>");
    if (inCode) out.push("</pre>");
    return out.join("\n");
  }
  function fail(e) { $("k-error").textContent = e.message || String(e); }
  function get(url) {
    return fetch(url, { credentials: "same-origin" }).then(function (r) {
      return r.json().then(function (d) {
        if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
        return d;
      });
    });
  }

  function renderFolders(folders) {
    var sel = document.querySelector('#k-search select[name="folder"]');
    sel.innerHTML = '<option value="">All folders</option>' + folders.map(
      function (f) { return '<option value="' + esc(f.name) + '">' + esc(f.name) + "</option>"; }).join("");
    $("k-folders").innerHTML = folders.map(function (f) {
      return '<button type="button" class="k-chip' +
        (state.folder === f.name ? " active" : "") +
        '" data-folder="' + esc(f.name) + '">' + esc(f.name) +
        ' <span class="n">' + f.count + "</span></button>";
    }).join("");
    Array.prototype.forEach.call($("k-folders").children, function (b) {
      b.onclick = function () {
        state.folder = state.folder === b.dataset.folder ? "" : b.dataset.folder;
        load();
      };
    });
  }
  function renderNotes(notes, label) {
    $("k-notes-count").textContent = label || (notes.length + " notes");
    $("k-notes").innerHTML = notes.length ? notes.map(function (n) {
      return '<button type="button" class="k-item" data-path="' + esc(n.path) + '">' +
        '<span class="t">' + esc(n.title) + "</span>" +
        '<span class="m">' + esc(n.path) +
        (n.snippet ? " — " + esc(n.snippet) : "") + "</span></button>";
    }).join("") : '<p class="hint">No notes here yet.</p>';
    Array.prototype.forEach.call($("k-notes").children, function (b) {
      if (b.dataset && b.dataset.path) b.onclick = function () { openNote(b.dataset.path); };
    });
  }
  function renderProposals(proposals) {
    var pending = proposals.filter(function (p) { return p.status === "pending"; }).length;
    $("k-proposals-count").textContent = pending + " awaiting review";
    $("k-pending").textContent = pending ? pending + " proposal(s) to review" : "";
    $("k-proposals").innerHTML = proposals.length ? proposals.map(function (p) {
      return '<button type="button" class="k-item" data-name="' + esc(p.name) +
        '" data-status="' + esc(p.status) + '">' +
        '<span class="t">' + esc(p.title) +
        '<span class="k-badge ' + esc(p.status) + '">' + esc(p.status) + "</span></span>" +
        '<span class="m">→ ' + esc(p.target_folder || "inbox") + " · by " +
        esc(p.proposed_by || "agent") + " · " + esc(p.modified) + "</span></button>";
    }).join("") : '<p class="hint">Inbox empty. Agent proposals land here for review.</p>';
    Array.prototype.forEach.call($("k-proposals").children, function (b) {
      if (b.dataset && b.dataset.name)
        b.onclick = function () { openProposal(b.dataset.name, b.dataset.status); };
    });
  }
  function showReader(title, pathLabel, body) {
    $("k-reader-path").textContent = pathLabel;
    $("k-reader").innerHTML = md(body || ("# " + title));
  }
  function openNote(path) {
    state.proposal = null; $("k-review").hidden = true;
    get("/knowledge/note?path=" + encodeURIComponent(path)).then(function (n) {
      showReader(n.title, n.path, n.body);
    }).catch(fail);
  }
  function openProposal(name, status) {
    get("/knowledge/proposal?name=" + encodeURIComponent(name) +
        "&status=" + encodeURIComponent(status)).then(function (p) {
      state.proposal = p;
      showReader(p.title, "proposal · " + p.name, p.body);
      $("k-review").hidden = p.status !== "pending";
    }).catch(fail);
  }
  function load() {
    get("/knowledge/data").then(function (d) {
      renderFolders(d.folders);
      renderNotes(state.folder
        ? d.notes.filter(function (n) { return n.folder === state.folder; })
        : d.notes);
      renderProposals(d.proposals);
      $("k-error").textContent = "";
    }).catch(fail);
  }
  $("k-search").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var q = ev.target.q.value.trim(), folder = ev.target.folder.value;
    if (!q) { load(); return; }
    get("/knowledge/search?q=" + encodeURIComponent(q) +
        (folder ? "&folder=" + encodeURIComponent(folder) : ""))
      .then(function (d) {
        renderNotes(d.results, d.results.length + " result(s) for “" + q + "”");
      }).catch(fail);
  });
  $("k-clear").onclick = function () {
    document.querySelector('#k-search input[name="q"]').value = "";
    state.folder = ""; load();
  };
  Array.prototype.forEach.call($("k-review").querySelectorAll("button"), function (b) {
    b.onclick = function () {
      if (!state.proposal) return;
      var body = new FormData();
      body.append("csrf_token", csrf);
      body.append("name", state.proposal.name);
      body.append("action", b.dataset.action);
      fetch("/knowledge/proposal/review", {
        method: "POST", credentials: "same-origin", body: body
      }).then(function (r) {
        return r.json().then(function (d) {
          if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
          $("k-review").hidden = true; state.proposal = null; load();
        });
      }).catch(fail);
    };
  });
  load();
})();
