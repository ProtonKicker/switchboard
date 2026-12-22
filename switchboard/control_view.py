"""Control Panel: the human-facing counterpart to the `switchboard` CLI.

One self-contained HTML page (inline CSS/JS only, Tailwind + Google Fonts as
the sole external assets) with the same visual language as the viewing
dashboard. Every action calls the sanitized /api/control/* endpoints; provider
API keys are shown only as environment-variable *names* and status.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from switchboard.ui_assets import (
    _CSS,
    SHARED_HEAD,
    SHARED_JS_HELPERS,
    TOAST_HTML,
    render_nav,
)

_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
    __HEAD__
</head>
<body class="flex min-h-screen bg-white text-[#111111] selection:bg-purple-100 selection:text-purple-900 font-sans">

    __TOAST__
    __NAV__

    <!-- Confirmation modal -->
    <div id="confirm-modal" class="fixed inset-0 z-40 hidden items-center justify-center bg-black/40">
        <div class="corner-frame bg-white p-6 w-full max-w-md space-y-4">
            <div class="text-[11px] font-mono uppercase tracking-wider text-[#B91C1C]">CONFIRM CHANGE</div>
            <div id="confirm-summary" class="text-[13px] leading-relaxed"></div>
            <div class="flex justify-end gap-2 pt-2">
                <button type="button" onclick="closeConfirm()" class="h-8 px-3 border border-[#EBEBEB] rounded text-[12px] hover:bg-neutral-50">Cancel</button>
                <button id="confirm-ok" type="button" class="h-8 px-3 bg-[#111111] text-white rounded text-[12px]">Confirm</button>
            </div>
        </div>
    </div>

    <main class="flex-1 px-6 lg:px-8 py-6 max-w-[1600px] w-full mx-auto space-y-10 pb-24">

        <section class="space-y-4">
            <div class="flex items-center justify-between">
                <h1 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                    <span class="text-neutral-400 font-normal tracking-tighter">//</span> Control Panel
                </h1>
                <div class="flex items-center gap-3">
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-400" id="clock"></span>
                    <button id="refresh-btn" onclick="loadData()" class="h-8 px-3 flex items-center gap-1.5 border border-[#EBEBEB] hover:border-neutral-300 hover:bg-neutral-50 rounded text-[12px] font-medium bg-white">Refresh</button>
                </div>
            </div>
            <div class="corner-frame p-5 grid grid-cols-1 md:grid-cols-3 gap-6 text-[12px] font-mono">
                <div><div class="text-[10px] uppercase tracking-wider text-neutral-400">CONFIG FILE</div><div id="cfg-path" class="mt-1 truncate">—</div></div>
                <div><div class="text-[10px] uppercase tracking-wider text-neutral-400">AUTH MODE</div><div id="cfg-auth" class="mt-1">—</div></div>
                <div><div class="text-[10px] uppercase tracking-wider text-neutral-400">SPEND CAP</div><div id="cfg-cap" class="mt-1">—</div></div>
            </div>
        </section>

        <!-- Provider pool -->
        <section class="space-y-4">
            <div class="flex items-center justify-between">
                <h2 class="text-[17px] font-semibold tracking-tight flex items-center gap-2">
                    <span class="text-neutral-400 font-normal tracking-tighter">//</span> Providers
                </h2>
                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">key values never shown</span>
            </div>
            <div class="corner-frame overflow-x-auto">
                <table class="w-full text-left text-[12px]">
                    <thead class="bg-neutral-50 text-[10px] font-mono uppercase tracking-wider text-neutral-500">
                        <tr>
                            <th class="px-3 py-2">Name</th><th class="px-3 py-2">Kind</th>
                            <th class="px-3 py-2">Endpoint</th><th class="px-3 py-2">Tier</th>
                            <th class="px-3 py-2">Key source (status)</th><th class="px-3 py-2">Output</th>
                            <th class="px-3 py-2 text-right">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="providers-tbody" class="divide-y divide-[#EBEBEB]"></tbody>
                </table>
            </div>
        </section>

        <!-- Add provider -->
        <section class="space-y-4">
            <h2 class="text-[17px] font-semibold tracking-tight flex items-center gap-2">
                <span class="text-neutral-400 font-normal tracking-tighter">//</span> Add provider
            </h2>
            <form id="add-provider-form" onsubmit="submitProvider(event)" class="corner-frame p-5 grid grid-cols-1 md:grid-cols-3 gap-4 text-[12px]">
                <label class="space-y-1"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Name</span><input name="name" required class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                <label class="space-y-1"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Kind</span><select name="kind" onchange="toggleKind()" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"><option value="remote">remote</option><option value="local">local</option><option value="exec">exec (CLI agent)</option></select></label>
                <label class="space-y-1"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Cost tier</span><select name="cost_tier" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"><option value="free">free</option><option value="cheap">cheap</option><option value="mid">mid</option><option value="premium">premium</option></select></label>
                <label class="space-y-1" data-kind="http"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Base URL</span><input name="base_url" placeholder="https://api.example/v1" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                <label class="space-y-1" data-kind="exec"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Command (argv JSON list)</span><input name="command" placeholder='["cli", "-p", "{prompt}"]' class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                <label class="space-y-1" data-kind="exec"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Models command (argv JSON list)</span><input name="models_command" placeholder='["cli", "--list"]' class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                <label class="space-y-1" data-kind="http"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Key env var name</span><input name="key_env" placeholder="EXAMPLE_API_KEY" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                <label class="space-y-1" data-kind="exec"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Output format</span><select name="output" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"><option value="text">text</option><option value="json">json</option><option value="ndjson">ndjson</option></select></label>
                <label class="space-y-1" data-kind="exec"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Thinking</span><select name="thinking" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"><option value="strip">strip</option><option value="error">error</option></select></label>
                <label class="space-y-1" data-kind="exec"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Answer delimiter</span><input name="answer_delimiter" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                <label class="space-y-1" data-kind="exec"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Env allowlist (comma-separated names)</span><input name="env_allowlist" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                <label class="space-y-1 md:col-span-3"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Models (comma-separated: name[,capability,...]; one per line)</span><textarea name="models" required rows="2" placeholder="my-model,text,default" class="w-full px-2 py-1.5 border border-[#EBEBEB] rounded font-mono"></textarea></label>
                <div class="md:col-span-3 flex justify-end"><button type="submit" class="h-8 px-4 bg-[#111111] text-white rounded text-[12px]">Add provider</button></div>
            </form>
        </section>

        <!-- Models -->
        <section class="space-y-4">
            <h2 class="text-[17px] font-semibold tracking-tight flex items-center gap-2">
                <span class="text-neutral-400 font-normal tracking-tighter">//</span> Models
            </h2>
            <div class="corner-frame overflow-x-auto">
                <table class="w-full text-left text-[12px]">
                    <thead class="bg-neutral-50 text-[10px] font-mono uppercase tracking-wider text-neutral-500">
                        <tr>
                            <th class="px-3 py-2">Provider</th><th class="px-3 py-2">Model</th>
                            <th class="px-3 py-2">Enabled</th><th class="px-3 py-2">Tier</th>
                            <th class="px-3 py-2">Context window</th><th class="px-3 py-2">Rank</th>
                            <th class="px-3 py-2">Capabilities</th><th class="px-3 py-2 text-right">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="models-tbody" class="divide-y divide-[#EBEBEB]"></tbody>
                </table>
            </div>
        </section>

        <!-- Free models sync -->
        <section class="space-y-4">
            <h2 class="text-[17px] font-semibold tracking-tight flex items-center gap-2">
                <span class="text-neutral-400 font-normal tracking-tighter">//</span> Free model sync
            </h2>
            <div class="corner-frame p-5 space-y-4 text-[12px]">
                <div class="flex flex-wrap items-center gap-5 font-mono">
                    <label class="flex items-center gap-2"><input id="sync-disable-missing" type="checkbox"> disable vanished models</label>
                    <label class="flex items-center gap-2"><input id="sync-include-all" type="checkbox"> include all listed ids</label>
                    <button type="button" onclick="previewSync()" class="h-8 px-3 border border-[#EBEBEB] rounded hover:bg-neutral-50">Preview diff</button>
                </div>
                <pre id="sync-plan" class="hidden text-[11px] font-mono bg-neutral-50 p-3 rounded overflow-x-auto"></pre>
            </div>
        </section>

        <!-- Settings & prices -->
        <section class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div class="space-y-4">
                <h2 class="text-[17px] font-semibold tracking-tight flex items-center gap-2">
                    <span class="text-neutral-400 font-normal tracking-tighter">//</span> Settings
                </h2>
                <form onsubmit="submitSettings(event)" class="corner-frame p-5 space-y-3 text-[12px]">
                    <div class="grid grid-cols-2 gap-3">
                        <label class="space-y-1"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Spend ceiling (USD)</span><input id="set-ceiling" type="number" step="0.01" min="0.01" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                        <label class="space-y-1"><span class="text-[10px] font-mono uppercase tracking-wider text-neutral-500">Window (seconds)</span><input id="set-window" type="number" step="1" min="1" class="w-full h-8 px-2 border border-[#EBEBEB] rounded font-mono"></label>
                    </div>
                    <label class="flex items-center gap-2 font-mono"><input id="set-pinning" type="checkbox"> allow exact model pinning</label>
                    <label class="flex items-center gap-2 font-mono"><input id="set-expose" type="checkbox"> expose /v1/models pool</label>
                    <div class="flex justify-end"><button type="submit" class="h-8 px-4 bg-[#111111] text-white rounded text-[12px]">Save settings</button></div>
                </form>
            </div>
            <div class="space-y-4">
                <h2 class="text-[17px] font-semibold tracking-tight flex items-center gap-2">
                    <span class="text-neutral-400 font-normal tracking-tighter">//</span> Price overrides
                </h2>
                <div class="corner-frame p-5 space-y-3 text-[12px]">
                    <div class="grid grid-cols-3 gap-3">
                        <input id="price-model" placeholder="model id" class="h-8 px-2 border border-[#EBEBEB] rounded font-mono">
                        <input id="price-in" type="number" step="0.01" placeholder="USD in / Mtok" class="h-8 px-2 border border-[#EBEBEB] rounded font-mono">
                        <input id="price-out" type="number" step="0.01" placeholder="USD out / Mtok" class="h-8 px-2 border border-[#EBEBEB] rounded font-mono">
                    </div>
                    <div class="flex gap-2 justify-end">
                        <button type="button" onclick="clearPrice()" class="h-8 px-3 border border-[#EBEBEB] rounded">Clear</button>
                        <button type="button" onclick="savePrice()" class="h-8 px-3 bg-[#111111] text-white rounded">Save</button>
                    </div>
                    <div class="text-[11px] font-mono text-neutral-400 pt-2">Diagnostics</div>
                    <div class="flex gap-2">
                        <button type="button" onclick="runDiagnostic('probe')" class="h-8 px-3 border border-[#EBEBEB] rounded">Probe providers</button>
                        <button type="button" onclick="runDiagnostic('capabilities')" class="h-8 px-3 border border-[#EBEBEB] rounded">Capability plan</button>
                    </div>
                    <pre id="diagnostic-output" class="hidden text-[11px] font-mono bg-neutral-50 p-3 rounded overflow-x-auto"></pre>
                </div>
            </div>
        </section>

        <!-- User keys -->
        <section id="keys-section" class="space-y-4 hidden">
            <h2 class="text-[17px] font-semibold tracking-tight flex items-center gap-2">
                <span class="text-neutral-400 font-normal tracking-tighter">//</span> User API keys
            </h2>
            <div class="corner-frame p-5 space-y-3 text-[12px]">
                <div class="flex gap-2">
                    <input id="new-key-user" placeholder="user id (e.g. alice)" class="h-8 px-2 border border-[#EBEBEB] rounded font-mono">
                    <button type="button" onclick="issueKey()" class="h-8 px-3 bg-[#111111] text-white rounded">Issue key</button>
                </div>
                <div id="issued-key" class="hidden text-[11px] font-mono text-[#B91C1C] break-all"></div>
                <div class="overflow-x-auto"><table class="w-full text-left text-[12px]">
                    <thead class="bg-neutral-50 text-[10px] font-mono uppercase tracking-wider text-neutral-500">
                        <tr><th class="px-3 py-2">Key ID</th><th class="px-3 py-2">User</th><th class="px-3 py-2">Revoked</th><th class="px-3 py-2 text-right">Actions</th></tr>
                    </thead><tbody id="keys-tbody" class="divide-y divide-[#EBEBEB]"></tbody>
                </table></div>
            </div>
        </section>

        <footer class="text-center text-[10.5px] font-mono uppercase tracking-wider text-neutral-400 pt-2">
            self-hosted · every action mirrors the switchboard CLI · no secrets rendered
        </footer>
    </main>

    <script>
    const CONTROL_DATA = __DATA__;
    (function () {
      var state = CONTROL_DATA;
      var QS = window.location.search;

      __SHARED_JS__

      function api(method, path, body) {
        var opts = { method: method, cache: "no-store" };
        if (body !== undefined) {
          opts.headers = { "Content-Type": "application/json" };
          opts.body = JSON.stringify(body);
        }
        return fetch(path + QS, opts).then(function (resp) {
          return resp.text().then(function (text) {
            var parsed = null;
            try { parsed = JSON.parse(text); } catch (e) {}
            if (!resp.ok) {
              var msg = parsed && parsed.error ? parsed.error.message : ("HTTP " + resp.status);
              showToast(msg);
              throw new Error(msg);
            }
            return parsed;
          });
        });
      }

      var pendingConfirm = null;
      function confirmAction(action, target, params, execute) {
        api("POST", "/api/control/preview", { action: action, target: target, params: params || {} })
          .then(function (preview) {
            pendingConfirm = { preview_id: preview.preview_id, execute: function () { execute(preview.preview_id); } };
            document.getElementById("confirm-summary").textContent = preview.summary;
            var modal = document.getElementById("confirm-modal");
            modal.classList.remove("hidden");
            modal.classList.add("flex");
          })
          .catch(function () {});
      }
      function closeConfirm() {
        pendingConfirm = null;
        var modal = document.getElementById("confirm-modal");
        modal.classList.add("hidden");
        modal.classList.remove("flex");
      }
      window.closeConfirm = closeConfirm;
      document.getElementById("confirm-ok").addEventListener("click", function () {
        var action = pendingConfirm;
        closeConfirm();
        if (action) { action.execute(); }
      });

      function toggleKind() {
        var kind = document.querySelector("[name=kind]").value;
        document.querySelectorAll("[data-kind]").forEach(function (node) {
          node.style.display = node.getAttribute("data-kind") === kind ? "" : "none";
        });
      }
      window.toggleKind = toggleKind;

      function keyLabel(status) {
        if (!status) { return "—"; }
        if (status.source === "not_used") { return "not used"; }
        var name = status.name ? status.name + " · " : "";
        var stateText = status.configured ? "set" : "missing";
        return status.source + (name ? " (" + name + stateText + ")" : " (" + stateText + ")");
      }

      function renderProviders() {
        var tbody = document.getElementById("providers-tbody");
        tbody.innerHTML = (state.providers || []).map(function (p) {
          return "<tr>" +
            "<td class='px-3 py-2 font-medium'>" + esc(p.name) + "</td>" +
            "<td class='px-3 py-2 font-mono text-neutral-500'>" + esc(p.kind) + "</td>" +
            "<td class='px-3 py-2 font-mono text-neutral-500'>" + esc(p.endpoint || "—") + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + esc(p.cost_tier) + "</td>" +
            "<td class='px-3 py-2 font-mono text-neutral-500'>" + esc(keyLabel(p.key_status)) + "</td>" +
            "<td class='px-3 py-2 font-mono text-neutral-500'>" + esc(p.output) + " · " + esc(p.thinking) + "</td>" +
            "<td class='px-3 py-2 text-right whitespace-nowrap'>" +
              "<button type='button' onclick=\"editProvider('" + esc(p.name) + "')\" class='px-2 py-1 border border-[#EBEBEB] rounded text-[11px] hover:bg-neutral-50'>Edit</button> " +
              "<button type='button' onclick=\"deleteProvider('" + esc(p.name) + "')\" class='px-2 py-1 border border-[#F5D3D3] text-[#B91C1C] rounded text-[11px] hover:bg-[#FDF3F3]'>Delete</button>" +
            "</td></tr>";
        }).join("") || "<tr><td colspan='7' class='py-6 px-3 text-neutral-400 font-mono'>no providers configured</td></tr>";
      }

      function renderModels() {
        var tbody = document.getElementById("models-tbody");
        var rows = [];
        (state.providers || []).forEach(function (p) {
          (p.models || []).forEach(function (m) {
            rows.push({ provider: p.name, model: m });
          });
        });
        tbody.innerHTML = rows.map(function (row) {
          var p = row.provider, m = row.model;
          var key = esc(p) + "/" + esc(m.name);
          return "<tr>" +
            "<td class='px-3 py-2 font-mono text-neutral-500'>" + esc(p) + "</td>" +
            "<td class='px-3 py-2 font-medium'>" + esc(m.name) + "</td>" +
            "<td class='px-3 py-2'><input type='checkbox' " + (m.enabled ? "checked" : "") +
              " onchange=\"patchModel('" + esc(p) + "','" + esc(m.name) + "',{enabled:this.checked})\"></td>" +
            "<td class='px-3 py-2'><select onchange=\"patchModel('" + esc(p) + "','" + esc(m.name) + "',{cost_tier:this.value})\" class='h-7 px-1 border border-[#EBEBEB] rounded font-mono text-[11px]'>" +
              ["free","cheap","mid","premium"].map(function (t) {
                return "<option value='" + t + "' " + (m.cost_tier === t ? "selected" : "") + ">" + t + "</option>";
              }).join("") + "</select></td>" +
            "<td class='px-3 py-2'><input type='number' min='1' value='" + (m.context_window || "") + "' placeholder='unbounded' " +
              "onchange=\"patchModel('" + esc(p) + "','" + esc(m.name) + "',{context_window:this.value?Number(this.value):null})\" class='w-28 h-7 px-1 border border-[#EBEBEB] rounded font-mono text-[11px]'></td>" +
            "<td class='px-3 py-2'><input type='number' min='0' value='" + (m.rank || 0) + "' " +
              "onchange=\"patchModel('" + esc(p) + "','" + esc(m.name) + "',{rank:Number(this.value)})\" class='w-16 h-7 px-1 border border-[#EBEBEB] rounded font-mono text-[11px]'></td>" +
            "<td class='px-3 py-2 font-mono text-[11px] text-neutral-500'>" + esc((m.capabilities || []).join(", ")) + "</td>" +
            "<td class='px-3 py-2 text-right whitespace-nowrap'>" +
              "<button type='button' onclick=\"editCapabilities('" + esc(p) + "','" + esc(m.name) + "')\" class='px-2 py-1 border border-[#EBEBEB] rounded text-[11px]'>Capabilities</button> " +
              "<button type='button' onclick=\"deleteModel('" + esc(p) + "','" + esc(m.name) + "')\" class='px-2 py-1 border border-[#F5D3D3] text-[#B91C1C] rounded text-[11px]'>Delete</button></td>" +
            "</tr>";
        }).join("") || "<tr><td colspan='8' class='py-6 px-3 text-neutral-400 font-mono'>no models configured</td></tr>";
      }

      function renderSettings() {
        var s = state.settings || {};
        document.getElementById("cfg-path").textContent = state.config_path || "—";
        document.getElementById("cfg-auth").textContent = state.auth_mode || "—";
        document.getElementById("cfg-cap").textContent = "$" + (s.ceiling_usd || 0) + " / " + (s.window_s || 0) + "s";
        document.getElementById("set-ceiling").value = s.ceiling_usd || 5;
        document.getElementById("set-window").value = s.window_s || 3600;
        document.getElementById("set-pinning").checked = !!s.allow_model_pinning;
        document.getElementById("set-expose").checked = s.expose_models !== false;
        var keysSection = document.getElementById("keys-section");
        if (state.auth_mode === "keys") {
          keysSection.classList.remove("hidden");
          loadKeys();
        } else {
          keysSection.classList.add("hidden");
        }
      }

      function loadData() {
        api("GET", "/control/data").then(function (next) {
          state = next;
          renderProviders();
          renderModels();
          renderSettings();
          showToast("Loaded");
        }).catch(function () {});
      }

      function patchModel(provider, model, fields) {
        api("PATCH", "/api/providers/" + encodeURIComponent(provider) + "/models/" + encodeURIComponent(model), fields)
          .then(function () { showToast("Saved " + provider + "/" + model); })
          .catch(function () { loadData(); });
      }
      window.patchModel = patchModel;

      function editProvider(name) {
        var provider = (state.providers || []).find(function (item) { return item.name === name; });
        if (!provider) { return; }
        var tier = window.prompt("Cost tier: free, cheap, mid, or premium", provider.cost_tier);
        if (tier === null) { return; }
        var fields = { cost_tier: tier.trim() };
        if (provider.kind !== "exec") {
          var currentName = provider.key_status && provider.key_status.name || "";
          var keyEnv = window.prompt("Provider key environment variable name (blank clears it)", currentName);
          if (keyEnv === null) { return; }
          fields.key_env = keyEnv.trim() || null;
        }
        api("PATCH", "/api/control/providers/" + encodeURIComponent(name), fields)
          .then(function () { showToast("Updated " + name); loadData(); })
          .catch(function () {});
      }
      window.editProvider = editProvider;

      function editCapabilities(provider, model) {
        var row = (state.providers || []).find(function (item) { return item.name === provider; });
        var entry = row && (row.models || []).find(function (item) { return item.name === model; });
        if (!entry) { return; }
        var value = window.prompt("Capabilities, separated by commas", (entry.capabilities || []).join(","));
        if (value === null) { return; }
        var capabilities = value.split(",").map(function (item) { return item.trim(); }).filter(Boolean);
        patchModel(provider, model, { capabilities: capabilities });
      }
      window.editCapabilities = editCapabilities;

      function deleteProvider(name) {
        confirmAction("remove_provider", name, {}, function (preview_id) {
          api("DELETE", "/api/control/providers/" + encodeURIComponent(name) + "?preview_id=" + encodeURIComponent(preview_id))
            .then(function () { showToast("Deleted " + name); loadData(); })
            .catch(function () {});
        });
      }
      window.deleteProvider = deleteProvider;

      function deleteModel(provider, model) {
        confirmAction("remove_model", provider + "/" + model, {}, function (preview_id) {
          api("DELETE", "/api/control/providers/" + encodeURIComponent(provider) + "/models/" + encodeURIComponent(model) + "?preview_id=" + encodeURIComponent(preview_id))
            .then(function () { showToast("Deleted " + model); loadData(); })
            .catch(function () {});
        });
      }
      window.deleteModel = deleteModel;

      function submitProvider(event) {
        event.preventDefault();
        var form = event.target;
        var body = {
          name: form.name.value.trim(),
          kind: form.kind.value,
          cost_tier: form.cost_tier.value,
          models: form.models.value.split("\\n").map(function (line) {
            var parts = line.split(",").map(function (p) { return p.trim(); }).filter(Boolean);
            return { name: parts[0], capabilities: parts.slice(1).length ? parts.slice(1) : ["default"] };
          }).filter(function (m) { return m.name; })
        };
        if (body.kind === "exec") {
          body.command = JSON.parse(form.command.value || "[]");
          if (form.models_command.value.trim()) { body.models_command = JSON.parse(form.models_command.value); }
          body.output = form.output.value;
          body.thinking = form.thinking.value;
          if (form.answer_delimiter.value.trim()) { body.answer_delimiter = form.answer_delimiter.value; }
          if (form.env_allowlist.value.trim()) {
            body.env_allowlist = form.env_allowlist.value.split(",").map(function (s) { return s.trim(); }).filter(Boolean);
          }
        } else {
          body.base_url = form.base_url.value.trim();
          if (form.key_env.value.trim()) { body.key_env = form.key_env.value.trim(); }
        }
        api("POST", "/api/control/providers", body)
          .then(function () { form.reset(); toggleKind(); showToast("Provider added"); loadData(); })
          .catch(function () {});
      }
      window.submitProvider = submitProvider;

      function previewSync() {
        var body = {
          disable_missing: document.getElementById("sync-disable-missing").checked,
          include_all: document.getElementById("sync-include-all").checked
        };
        api("POST", "/api/control/sync-free/preview", body).then(function (plan) {
          var node = document.getElementById("sync-plan");
          node.textContent = JSON.stringify(plan, null, 2);
          node.classList.remove("hidden");
          confirmAction("sync_free_apply", "", body, function (preview_id) {
            api("POST", "/api/control/sync-free/apply", { preview_id: preview_id })
              .then(function () { showToast("Free models synced"); loadData(); })
              .catch(function () {});
          });
        }).catch(function () {});
      }
      window.previewSync = previewSync;

      function submitSettings(event) {
        event.preventDefault();
        api("PATCH", "/api/control/settings", {
          spend_caps: {
            ceiling_usd: Number(document.getElementById("set-ceiling").value),
            window_s: Number(document.getElementById("set-window").value)
          },
          allow_model_pinning: document.getElementById("set-pinning").checked,
          expose_models: document.getElementById("set-expose").checked
        }).then(function () { showToast("Settings saved"); loadData(); })
          .catch(function () {});
      }
      window.submitSettings = submitSettings;

      function savePrice() {
        var model = document.getElementById("price-model").value.trim();
        if (!model) { showToast("model id required"); return; }
        api("POST", "/dashboard/prices", {
          model: model,
          "in": Number(document.getElementById("price-in").value || 0),
          "out": Number(document.getElementById("price-out").value || 0)
        }).then(function () { showToast("Price saved for " + model); }).catch(function () {});
      }
      window.savePrice = savePrice;

      function clearPrice() {
        var model = document.getElementById("price-model").value.trim();
        if (!model) { showToast("model id required"); return; }
        api("DELETE", "/api/control/prices/" + encodeURIComponent(model))
          .then(function () { showToast("Price override cleared"); }).catch(function () {});
      }
      window.clearPrice = clearPrice;

      function runDiagnostic(kind) {
        api("POST", "/api/control/" + kind, {}).then(function (result) {
          var node = document.getElementById("diagnostic-output");
          node.textContent = JSON.stringify(result, null, 2);
          node.classList.remove("hidden");
          showToast("Diagnostic complete");
        }).catch(function () {});
      }
      window.runDiagnostic = runDiagnostic;

      function loadKeys() {
        api("GET", "/api/control/keys").then(function (doc) {
          document.getElementById("keys-tbody").innerHTML = (doc.keys || []).map(function (k) {
            return "<tr><td class='px-3 py-2 font-mono'>" + esc(k.key_id) + "</td>" +
              "<td class='px-3 py-2 font-mono'>" + esc(k.user_id) + "</td>" +
              "<td class='px-3 py-2 font-mono'>" + (k.revoked ? "yes" : "no") + "</td>" +
              "<td class='px-3 py-2 text-right'>" + (k.revoked ? "" :
                "<button type='button' onclick=\"revokeKey('" + esc(k.key_id) + "')\" class='px-2 py-1 border border-[#F5D3D3] text-[#B91C1C] rounded text-[11px]'>Revoke</button>") +
              "</td></tr>";
          }).join("");
        }).catch(function () {});
      }

      function issueKey() {
        var user = document.getElementById("new-key-user").value.trim();
        if (!user) { showToast("user id required"); return; }
        api("POST", "/api/control/keys", { user_id: user }).then(function (doc) {
          var node = document.getElementById("issued-key");
          node.textContent = "Copy now (shown once): " + doc.key;
          node.classList.remove("hidden");
          loadKeys();
        }).catch(function () {});
      }
      window.issueKey = issueKey;

      function revokeKey(keyId) {
        confirmAction("keys_revoke", keyId, {}, function (preview_id) {
          api("DELETE", "/api/control/keys/" + encodeURIComponent(keyId) + "?preview_id=" + encodeURIComponent(preview_id))
            .then(function () { showToast("Revoked " + keyId); loadKeys(); })
            .catch(function () {});
        });
      }
      window.revokeKey = revokeKey;

      toggleKind();
      renderProviders();
      renderModels();
      renderSettings();
      loadData();
    })();
    </script>
</body>
</html>
"""


def render_control_html(data: Mapping[str, Any], host: str = "") -> str:
    """Render the self-contained Control Panel HTML page."""
    replacements = {
        "__HEAD__": SHARED_HEAD,
        "__CSS__": _CSS,
        "__TOAST__": TOAST_HTML,
        "__NAV__": render_nav("control"),
        "__SHARED_JS__": SHARED_JS_HELPERS,
        "__DATA__": json.dumps(data).replace("<", "\\u003c"),
    }
    html = _TEMPLATE
    for token, value in replacements.items():
        html = html.replace(token, value)
    return html
