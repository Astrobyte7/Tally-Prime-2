/* TallySync front-end: navigation, table search/sort, live status, Sync Now. */
(function () {
  "use strict";

  var body = document.body;
  var csrf = body.getAttribute("data-csrf");
  var statusUrl = body.getAttribute("data-status-url");
  var syncUrl = body.getAttribute("data-sync-url");

  /* ---------- print ---------- */
  document.querySelectorAll(".js-print").forEach(function (btn) {
    btn.addEventListener("click", function () { window.print(); });
  });

  /* ---------- user menu: close when clicking elsewhere ---------- */
  document.addEventListener("click", function (e) {
    document.querySelectorAll("details.user-menu[open]").forEach(function (d) {
      if (!d.contains(e.target)) d.removeAttribute("open");
    });
  });

  /* ---------- mobile navigation ---------- */
  var toggle = document.getElementById("navToggle");
  var backdrop = document.getElementById("backdrop");
  if (toggle) toggle.addEventListener("click", function () { body.classList.toggle("nav-open"); });
  if (backdrop) backdrop.addEventListener("click", function () { body.classList.remove("nav-open"); });

  /* ---------- table search ---------- */
  document.querySelectorAll(".table-search").forEach(function (input) {
    var table = document.getElementById(input.getAttribute("data-target"));
    var box = input.closest(".search-box");
    var counter = box ? box.querySelector(".row-count") : null;
    if (!table) return;
    var rows = Array.prototype.slice.call(table.tBodies[0].rows);
    var total = rows.length;
    input.addEventListener("input", function () {
      var q = input.value.trim().toLowerCase();
      var shown = 0;
      rows.forEach(function (row) {
        var match = !q || row.textContent.toLowerCase().indexOf(q) !== -1;
        row.style.display = match ? "" : "none";
        if (match) shown++;
      });
      if (counter) counter.textContent = q ? shown + " of " + total + " records" : total + " records";
    });
  });

  /* ---------- table sort ---------- */
  document.querySelectorAll(".data-table").forEach(function (table) {
    if (!table.tHead || table.classList.contains("log-table") || table.classList.contains("no-sort")) return;
    var headers = table.tHead.rows[0].cells;
    Array.prototype.forEach.call(headers, function (th, index) {
      function sort() {
        var type = th.getAttribute("data-type") || "text";
        var dir = th.getAttribute("data-sort-dir") === "asc" ? "desc" : "asc";
        Array.prototype.forEach.call(headers, function (h) { h.removeAttribute("data-sort-dir"); });
        th.setAttribute("data-sort-dir", dir);
        var tbody = table.tBodies[0];
        var rows = Array.prototype.slice.call(tbody.rows);
        var numeric = type === "money" || type === "balance" || type === "qty";
        rows.sort(function (a, b) {
          var x = a.cells[index].getAttribute("data-sort") || "";
          var y = b.cells[index].getAttribute("data-sort") || "";
          var result;
          if (numeric) result = (parseFloat(x) || 0) - (parseFloat(y) || 0);
          else result = x.localeCompare(y, undefined, { numeric: true, sensitivity: "base" });
          return dir === "asc" ? result : -result;
        });
        rows.forEach(function (r) { tbody.appendChild(r); });
      }
      th.addEventListener("click", sort);
      th.addEventListener("keydown", function (e) { if (e.key === "Enter") sort(); });
    });
  });

  /* ---------- live status (one entry per department) ---------- */
  var pill = document.getElementById("statusPill");
  var syncPage = document.getElementById("syncPage");
  var currentDept = body.getAttribute("data-dept");

  function setBool(el, value) {
    el.setAttribute("data-state", value ? "on" : "off");
    var text = el.getAttribute(value ? "data-on" : "data-off");
    if (text) el.textContent = text;
  }

  function applyDept(root, d) {
    root.querySelectorAll("[data-status]").forEach(function (el) {
      var key = el.getAttribute("data-status");
      if (d[key] !== undefined && d[key] !== null) el.textContent = d[key];
    });
    root.querySelectorAll("[data-status-badge]").forEach(function (el) {
      setBool(el, !!d[el.getAttribute("data-status-badge")]);
    });
    root.querySelectorAll("[data-status-bool]").forEach(function (el) {
      setBool(el, !!d[el.getAttribute("data-status-bool")]);
    });
    var btn = root.querySelector(".sync-btn");
    if (btn && !btn.getAttribute("data-busy-local")) {
      btn.disabled = !!d.sync_requested;
      btn.textContent = d.sync_requested ? "Sync pending…" : "Sync now";
      var msg = root.querySelector(".sync-msg");
      if (msg && d.sync_requested) {
        msg.textContent = d.connector_online ? "Waiting for the connector to finish…"
          : "Connector offline. Sync will run when it reconnects.";
      } else if (msg && msg.getAttribute("data-waiting")) {
        msg.removeAttribute("data-waiting");
        msg.textContent = "Last sync " + d.last_sync_status + ".";
      }
    }
  }

  function renderLogs(logs) {
    var tbody = document.getElementById("logBody");
    if (!tbody || !logs) return;
    tbody.textContent = "";
    if (!logs.length) {
      var c = tbody.insertRow().insertCell();
      c.colSpan = 5; c.className = "muted"; c.textContent = "No log entries yet.";
      return;
    }
    logs.forEach(function (log) {
      var tr = tbody.insertRow();
      function cell(label, text, cls) {
        var td = tr.insertCell(); td.setAttribute("data-label", label);
        if (cls) td.className = cls;
        if (text !== null) td.textContent = text;
        return td;
      }
      cell("Time", log.time, "nowrap");
      cell("Department", log.dept);
      var l = cell("Level", null);
      var span = document.createElement("span");
      span.className = "level level-" + log.level; span.textContent = log.level;
      l.appendChild(span);
      cell("Source", log.source);
      cell("Message", log.message);
    });
  }

  function applyStatus(data) {
    var byKey = {};
    (data.departments || []).forEach(function (d) { byKey[d.key] = d; });
    document.querySelectorAll("[data-dept-dot]").forEach(function (dot) {
      var d = byKey[dot.getAttribute("data-dept-dot")];
      if (d) dot.setAttribute("data-state", d.connected ? "on" : (d.connector_online ? "warn" : "off"));
    });
    document.querySelectorAll("[data-dept-box]").forEach(function (box) {
      var d = byKey[box.getAttribute("data-dept-box")];
      if (d) applyDept(box, d);
    });
    if (pill) {
      var label = pill.querySelector(".label");
      var d = currentDept ? byKey[currentDept] : null;
      if (d) {
        pill.setAttribute("data-state", d.connected ? "on" : "off");
        label.textContent = d.connected ? "Connected" : (d.connector_online ? "Tally not open" : "Not connected");
        pill.title = d.label + " - last sync: " + d.last_sync_display;
      } else {
        var all = data.connected_count === data.total;
        pill.setAttribute("data-state", all ? "on" : (data.connected_count ? "warn" : "off"));
        label.textContent = data.connected_count + " of " + data.total + " connected";
      }
    }
    if (data.logs) renderLogs(data.logs);
  }

  var polling = false;
  function poll() {
    if (!statusUrl || !pill || polling) return;
    polling = true;
    fetch(statusUrl + (syncPage ? "?logs=1" : ""), { credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (r) {
        if (r.status === 401) { window.location.reload(); throw new Error("logged out"); }
        return r.json();
      })
      .then(applyStatus)
      .catch(function () { if (pill) pill.setAttribute("data-state", "unknown"); })
      .then(function () { polling = false; });
  }

  if (pill) {
    poll();
    setInterval(poll, syncPage ? 10000 : 30000);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) poll(); });
  }

  /* ---------- Sync Now (per department) ---------- */
  document.querySelectorAll(".sync-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var box = btn.closest("[data-dept-box]");
      var msg = box ? box.querySelector(".sync-msg") : null;
      btn.disabled = true;
      btn.textContent = "Requesting…";
      btn.setAttribute("data-busy-local", "1");
      var form = new FormData();
      form.append("src", btn.getAttribute("data-src"));
      fetch(syncUrl, {
        method: "POST", credentials: "same-origin", body: form,
        headers: { "X-CSRF-Token": csrf, "X-Requested-With": "fetch", "Accept": "application/json" }
      })
        .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
        .then(function (data) {
          if (msg) { msg.textContent = data.message; msg.setAttribute("data-waiting", "1"); }
          btn.textContent = "Sync pending…";
        })
        .catch(function (err) {
          btn.disabled = false;
          btn.textContent = "Sync now";
          if (msg) msg.textContent = "Could not request sync (" + err.message + "). Try again.";
        })
        .then(function () { btn.removeAttribute("data-busy-local"); setTimeout(poll, 1500); });
    });
  });
})();
