"""Viewing dashboard: usage, health, and call history."""

from __future__ import annotations

import json
from collections.abc import Mapping
from html import escape
from typing import Any

from switchboard.dashboard_data import (
    _all_model_rows,
    _breaker_rows,
    _class_rows,
    _fmt_tok,
    _model_rows,
)
from switchboard.ui_assets import (
    _CSS,
    SHARED_HEAD,
    SHARED_JS_HELPERS,
    TOAST_HTML,
    render_nav,
)

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
    __HEAD__
</head>
<body class="flex min-h-screen bg-white text-[#111111] selection:bg-purple-100 selection:text-purple-900 font-sans">

    __TOAST__
    __NAV__

    <!-- Main Dashboard Area -->
    <div class="flex-1 flex flex-col min-w-0 bg-white">

        <!-- Main Scrollable Content -->
        <main class="flex-1 px-6 lg:px-8 py-6 max-w-[1600px] w-full mx-auto space-y-10 pb-24">

            <!-- SECTION 1: OVERVIEW -->
            <section class="space-y-4">
                <div class="flex flex-wrap items-center justify-between gap-4">
                    <h1 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Overview
                    </h1>
                    <div class="flex items-center gap-3">
                        <div class="text-[11px] font-mono uppercase tracking-wider text-neutral-400">
                            LIVE · 24H WINDOW
                        </div>
                        <button id="refresh-btn" onclick="refreshDashboard()" class="h-8 px-3 flex items-center gap-1.5 border border-[#EBEBEB] hover:border-neutral-300 hover:bg-neutral-50 rounded text-[12px] font-medium text-[#111111] transition-colors bg-white">
                            <svg id="refresh-icon" class="transition-transform duration-500" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                                <path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/>
                            </svg>
                            <span>Refresh</span>
                        </button>
                    </div>
                </div>

                <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-4">

                    <!-- Total Tokens -->
                    <div class="corner-frame p-5 flex flex-col justify-between min-h-[215px]">
                        <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                        <div>
                            <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                                <span class="w-3.5 h-3.5 rounded-full bg-purple-100 text-brandPurple flex items-center justify-center text-[9px]">✦</span>
                                <span>TOTAL TOKENS · 24H</span>
                            </div>
                            <div id="tokens-24h" class="text-[34px] font-bold tracking-tight text-[#111111] mt-1 leading-none">—</div>
                            <div id="tokens-split" class="text-[11px] font-mono text-neutral-400 mt-1.5">in — · out —</div>
                        </div>
                        <div class="mt-6">
                            <div id="tokens-chart" class="h-16 flex items-end gap-[3px] border-b border-[#EBEBEB] pb-[1px]"></div>
                            <div class="flex items-center justify-between text-[10px] font-mono text-neutral-400 uppercase mt-2">
                                <span>-24H</span><span>NOW</span>
                            </div>
                        </div>
                    </div>

                    <!-- Total Runs -->
                    <div class="corner-frame p-5 flex flex-col justify-between min-h-[215px]">
                        <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                        <div>
                            <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                                <span class="text-brandOrange text-[11px]">▷</span>
                                <span>TOTAL RUNS · 24H</span>
                            </div>
                            <div class="text-[34px] font-bold tracking-tight text-[#111111] mt-1 leading-none" id="req-24h">__REQ_24H__</div>
                            <div class="text-[11px] font-mono text-neutral-400 mt-1.5"><span>1H:&nbsp;</span><span id="req-1h">__REQ_1H__</span></div>
                        </div>
                        <div class="mt-6">
                            <div id="runs-chart" class="h-16 flex items-end gap-[3px] border-b border-[#EBEBEB] pb-[1px]"></div>
                            <div class="flex items-center justify-between text-[10px] font-mono text-neutral-400 uppercase mt-2">
                                <span>-24H</span><span>NOW</span>
                            </div>
                        </div>
                    </div>

                    <!-- Spend Today (CNY) -->
                    <div class="corner-frame p-5 flex flex-col justify-between min-h-[215px]">
                        <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                        <div>
                            <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                                <span class="text-brandTeal text-[11px]">◍</span>
                                <span>SPEND TODAY</span>
                            </div>
                            <div class="text-[34px] font-bold tracking-tight text-[#111111] mt-1 leading-none" id="spend-today">__SPEND__</div>
                            <div id="spend-note" class="text-[11px] font-mono text-neutral-400 mt-1.5">CNY estimated · ceiling ¥— / 24h</div>
                        </div>
                        <div class="mt-6">
                            <div id="limit-spend-blocks" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div class="flex items-center justify-between text-[10px] font-mono text-neutral-400 uppercase mt-2">
                                <span id="spend-pct">0%</span><span>CEILING</span>
                            </div>
                        </div>
                    </div>

                    <!-- Success Rate -->
                    <div class="corner-frame p-5 flex flex-col justify-between min-h-[215px]">
                        <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                        <div>
                            <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                                <span class="w-3.5 h-3.5 rounded-full bg-green-100 text-brandGreen flex items-center justify-center text-[9px]">✓</span>
                                <span>SUCCESS RATE</span>
                            </div>
                            <div id="success-rate" class="text-[34px] font-bold tracking-tight text-[#111111] mt-1 leading-none">—</div>
                            <div class="text-[11px] font-mono text-neutral-400 mt-1.5 uppercase" id="auth-mode">__AUTH_MODE__</div>
                        </div>
                        <div class="mt-6">
                            <div id="limit-success-blocks" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div class="flex items-center justify-between text-[10px] font-mono text-neutral-400 uppercase mt-2">
                                <span id="success-pct">0%</span><span>OK</span>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- Usage limits strip (real metrics) -->
                <div class="corner-frame p-5 space-y-6">
                    <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                    <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                        <svg class="text-teal-400" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/>
                        </svg>
                        <span>USAGE SIGNALS</span>
                    </div>
                    <div class="grid grid-cols-1 md:grid-cols-4 gap-6">
                        <div class="space-y-2">
                            <div class="flex items-baseline justify-between">
                                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">TODAY · VS CEILING</span>
                                <span id="limit-spend-pct" class="text-[13px] font-mono font-bold text-[#111111]">0%</span>
                            </div>
                            <div id="limit-spend-blocks2" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div id="limit-spend-note" class="text-[11px] font-mono text-neutral-400">ceiling ¥— / 24h</div>
                        </div>
                        <div class="space-y-2">
                            <div class="flex items-baseline justify-between">
                                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">LAST HOUR · SHARE</span>
                                <span id="limit-1h-pct" class="text-[13px] font-mono font-bold text-[#111111]">0%</span>
                            </div>
                            <div id="limit-1h-blocks" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div class="text-[11px] font-mono text-neutral-400">requests in the most recent hour</div>
                        </div>
                        <div class="space-y-2">
                            <div class="flex items-baseline justify-between">
                                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">SUCCESS RATE</span>
                                <span id="limit-success-pct2" class="text-[13px] font-mono font-bold text-[#111111]">0%</span>
                            </div>
                            <div id="limit-success-blocks2" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div id="limit-success-note" class="text-[11px] font-mono text-neutral-400">ok / total, last 24h</div>
                        </div>
                        <div class="space-y-2">
                            <div class="flex items-baseline justify-between">
                                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">POOL CONTEXT</span>
                                <span id="pool-ctx" class="text-[13px] font-mono font-bold text-[#111111]">__POOL_CTX__</span>
                            </div>
                            <div id="pool-ctx-note" class="text-[11px] font-mono text-neutral-400">largest size most of the pool can serve</div>
                        </div>
                    </div>
                </div>

                <!-- Outcomes + latency (24h) -->
                <div class="corner-frame p-5 space-y-4">
                    <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                    <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                        <span class="text-brandPurple text-[11px]">◈</span>
                        <span>OUTCOMES &amp; LATENCY · 24H</span>
                    </div>
                    <div id="outcomes-panel" class="flex flex-wrap gap-3 text-[12px] font-mono"></div>
                    <div class="grid grid-cols-1 md:grid-cols-2 gap-6">
                        <div>
                            <div class="text-[10.5px] font-mono uppercase tracking-wider text-neutral-400 mb-2">OVERALL LATENCY</div>
                            <div id="latency-overall" class="text-[12px] font-mono text-[#111111]">—</div>
                        </div>
                        <div>
                            <div class="text-[10.5px] font-mono uppercase tracking-wider text-neutral-400 mb-2">BY REQUEST CLASS</div>
                            <div id="latency-by-class" class="grid grid-cols-2 gap-1.5 text-[11px] font-mono"></div>
                        </div>
                    </div>
                </div>
            </section>

            <!-- SECTION 2: BREAKERS -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Providers
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">per upstream</span>
                </div>
                <div id="breaker-grid" class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3"></div>
            </section>

            <!-- Provider lane health from /health -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Lanes
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">per provider</span>
                </div>
                <div class="overflow-x-auto border border-[#EBEBEB] rounded">
                    <table class="w-full text-left text-[12px]">
                        <thead class="bg-neutral-50 text-[10px] font-mono uppercase tracking-wider text-neutral-500">
                            <tr><th class="px-3 py-2">Lane</th><th class="px-3 py-2">State</th><th class="px-3 py-2">Healthy models</th><th class="px-3 py-2">Retry</th></tr>
                        </thead>
                        <tbody id="lanes-tbody" class="divide-y divide-[#EBEBEB]"></tbody>
                    </table>
                </div>
            </section>

            <!-- Request classes -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Request classes
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">all time</span>
                </div>
                <div class="corner-frame overflow-x-auto">
                    <table class="w-full text-left text-[12px]">
                        <thead class="bg-neutral-50 text-[10px] font-mono uppercase tracking-wider text-neutral-500">
                            <tr><th class="px-3 py-2">Class</th><th class="px-3 py-2 text-right">Requests</th></tr>
                        </thead>
                        <tbody id="classes-tbody" class="divide-y divide-[#EBEBEB]"></tbody>
                    </table>
                </div>
            </section>

            <!-- SECTION 3: USAGE BREAKDOWN -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Usage breakdown
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">full configured pool</span>
                </div>

                <div class="corner-frame">
                    <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                    <table class="w-full border-collapse text-left">
                        <thead>
                            <tr class="border-b border-[#EBEBEB] text-[10.5px] font-mono uppercase tracking-wider text-neutral-500">
                                <th class="py-3 px-4 font-medium w-[34%] border-r border-[#EBEBEB]">MODEL / PROVIDER</th>
                                <th class="py-3 px-4 font-medium text-right w-[9%]">REQUESTS</th>
                                <th class="py-3 px-4 font-medium text-right w-[9%] border-r border-[#EBEBEB]">TOKENS</th>
                                <th class="py-3 px-4 font-medium w-[48%]">SHARE OF USAGE</th>
                            </tr>
                        </thead>
                        <tbody id="breakdown-tbody" class="divide-y divide-[#EBEBEB] text-[12.5px]"></tbody>
                    </table>
                </div>
            </section>

            <!-- Recent errors -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Recent errors
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">last 24h · sanitized</span>
                </div>
                <div class="corner-frame overflow-x-auto">
                    <table class="w-full text-left text-[12px]">
                        <thead class="bg-neutral-50 text-[10px] font-mono uppercase tracking-wider text-neutral-500">
                            <tr><th class="px-3 py-2">Time</th><th class="px-3 py-2">Provider / Model</th><th class="px-3 py-2">Upstream</th><th class="px-3 py-2">Detail</th></tr>
                        </thead>
                        <tbody id="errors-tbody" class="divide-y divide-[#EBEBEB]"></tbody>
                    </table>
                </div>
            </section>

            <!-- SECTION 4: CALL HISTORY -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Call history
                    </h2>
                    <div class="flex items-center gap-3">
                        <div id="history-filter" class="flex items-center gap-1.5 text-[10.5px] font-mono"></div>
                        <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">last <span id="history-total">—</span> requests</span>
                    </div>
                </div>

                <div class="corner-frame">
                    <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                    <table class="w-full border-collapse text-left">
                        <thead>
                            <tr class="border-b border-[#EBEBEB] text-[10.5px] font-mono uppercase tracking-wider text-neutral-500">
                                <th class="py-3 px-4 font-medium">TIME</th>
                                <th class="py-3 px-4 font-medium">PROVIDER</th>
                                <th class="py-3 px-4 font-medium">CLASS</th>
                                <th class="py-3 px-4 font-medium text-right">INPUT ALL</th>
                                <th class="py-3 px-4 font-medium text-right">OUTPUT TOKENS</th>
                                <th class="py-3 px-4 font-medium text-right">TIMING</th>
                                <th class="py-3 px-4 font-medium">MODEL</th>
                                <th class="py-3 px-4 font-medium">STATUS</th>
                                <th class="py-3 px-4 font-medium text-right">COST</th>
                            </tr>
                        </thead>
                        <tbody id="logs-tbody" class="divide-y divide-[#EBEBEB] text-[12.5px]"></tbody>
                    </table>
                </div>

                <div class="flex flex-wrap items-center justify-between gap-4 pt-1">
                    <div class="flex items-center gap-3 text-[12px] font-mono text-neutral-500">
                        <div><span class="text-neutral-400">//</span> Showing <strong id="showing-count" class="text-[#111111] font-semibold">10</strong> items</div>
                        <div class="flex items-center gap-2 ml-2">
                            <span>per page:</span>
                            <select id="per-page-select" onchange="updatePageSize(this.value)" class="h-7 px-2 border border-[#EBEBEB] rounded bg-white text-[#111111] font-mono text-[12px] focus:outline-none focus:border-neutral-400 cursor-pointer">
                                <option value="10" selected>10</option>
                                <option value="25">25</option>
                                <option value="50">50</option>
                            </select>
                        </div>
                    </div>
                    <div class="flex items-center gap-2">
                        <button id="prev-btn" onclick="changePage(-1)" disabled class="h-8 px-3 border border-[#EBEBEB] rounded text-[12px] font-medium text-neutral-400 bg-white flex items-center gap-1 disabled:cursor-not-allowed">
                            <span>&lsaquo;</span><span>Newer</span>
                        </button>
                        <button id="next-btn" onclick="changePage(1)" class="h-8 px-3 border border-[#EBEBEB] hover:border-neutral-300 hover:bg-neutral-50 rounded text-[12px] font-medium text-[#111111] bg-white flex items-center gap-1 transition-colors">
                            <span>Older</span><span>&rsaquo;</span>
                        </button>
                    </div>
                </div>
            </section>

            <footer class="text-center text-[10.5px] font-mono uppercase tracking-wider text-neutral-400 pt-2">
                self-hosted · live refresh every 5s · no secrets rendered
            </footer>
        </main>
    </div>

    <script>
    const DASHBOARD_DATA = __DATA__;
    (function () {
      var data = DASHBOARD_DATA;
      var RATE = Number(data.usd_to_cny) || 7.2;
      var CEILING = Number(data.ceiling_usd) || 50;
      var total = data.requests_last_24h || 0;
      window.SB_RATE = Number(data.usd_to_cny) || 7.2;

      __SHARED_JS__

      // ---- Overview numbers ----
      function renderOverview(data) {
      total = data.requests_last_24h || 0;
      setText("req-24h", String(total));
      setText("req-1h", String(data.requests_last_1h));
      setText("tokens-24h", fmtTok(data.tokens_total_24h));
      setText("tokens-split", "in " + fmtTok(data.tokens_in_24h) + " \u00b7 out " + fmtTok(data.tokens_out_24h));
      setText("spend-today", fmtMoney(data.spend_today));
      setText("spend-note", "CNY estimated · ceiling ¥" + Math.round(CEILING * RATE) + " / 24h");
      setText("auth-mode", data.auth_mode);
      var poolCtx = data.pool_context || {};
      setText("pool-ctx", poolCtx.window ? fmtTok(poolCtx.window) : "unbounded");
      setText("pool-ctx-note", (poolCtx.declared || 0) + "/" + (poolCtx.models || 0) + " models declared");

      var series = data.series_24h || [];
      var okCount = 0, allCount = 0;
      series.forEach(function (b) { allCount += b.requests; okCount += Math.round(b.requests * b.success_rate); });
      var successRate = allCount ? okCount / allCount : 0;
      setText("success-rate", allCount ? Math.round(successRate * 100) + "%" : "—");

      function renderDailyChart(containerId, values, activeColor) {
        var container = document.getElementById(containerId);
        if (!container) { return; }
        container.innerHTML = "";
        var max = Math.max.apply(null, values.concat([1]));
        values.forEach(function (v) {
          var bar = document.createElement("div");
          bar.style.height = Math.max(2, (v / max) * 100) + "%";
          bar.className = "flex-1 transition-all duration-150 " + activeColor + " hover:opacity-80 cursor-pointer";
          container.appendChild(bar);
        });
      }
      renderDailyChart("tokens-chart", series.map(function (b) { return b.requests; }), "bg-[#8E6FF7]");
      renderDailyChart("runs-chart", series.map(function (b) { return b.requests; }), "bg-[#E99F61]");

      function renderLimitSegments(containerId, filledCount, fillColor) {
        var container = document.getElementById(containerId);
        if (!container) { return; }
        container.style.gridTemplateColumns = "repeat(21, minmax(0, 1fr))";
        container.innerHTML = "";
        for (var i = 0; i < 21; i++) {
          var seg = document.createElement("div");
          seg.className = "h-full rounded-[1px] " + (i < filledCount ? fillColor : "bg-[#F0F0F2]");
          container.appendChild(seg);
        }
      }

      var spendPct = Math.min(100, ((Number(data.spend_today) || 0) / CEILING) * 100);
      var spendBlocks = Math.round(spendPct / 100 * 21);
      renderLimitSegments("limit-spend-blocks", spendBlocks, "bg-[#E99F61]");
      renderLimitSegments("limit-spend-blocks2", spendBlocks, "bg-[#E99F61]");
      setText("spend-pct", Math.round(spendPct) + "%");
      setText("limit-spend-pct", Math.round(spendPct) + "%");
      setText("limit-spend-note", "ceiling ¥" + Math.round(CEILING * RATE) + " / 24h");

      var oneHShare = total ? Math.min(100, (data.requests_last_1h / total) * 100) : 0;
      renderLimitSegments("limit-1h-blocks", Math.round(oneHShare / 100 * 21), "bg-[#8E6FF7]");
      setText("limit-1h-pct", Math.round(oneHShare) + "%");

      var successBlocks = Math.round(successRate * 21);
      renderLimitSegments("limit-success-blocks", successBlocks, "bg-[#37A96D]");
      renderLimitSegments("limit-success-blocks2", successBlocks, "bg-[#37A96D]");
      setText("success-pct", Math.round(successRate * 100) + "%");
      setText("limit-success-pct2", Math.round(successRate * 100) + "%");
      setText("limit-success-note", Math.round(successRate * 100) + "% ok / total, last 24h");
      }

      // ---- Outcomes, latency, classes and errors ----
      function renderOutcomesAndLatency(data) {
        var panel = document.getElementById("outcomes-panel");
        if (panel) {
          var outcomes = data.outcomes_24h || {};
          panel.innerHTML = Object.keys(outcomes).map(function (key) {
            var color = key === "ok" ? "text-[#2F9E66] bg-[#EDF9F2] border-[#C6EED8]"
              : key === "error" ? "text-[#B91C1C] bg-[#FDF3F3] border-[#F5D3D3]"
              : "text-neutral-600 bg-neutral-50 border-[#EBEBEB]";
            return "<span class='px-2.5 py-1 rounded-[2px] border " + color + "'>" +
              esc(key) + " · " + Number(outcomes[key]).toLocaleString("en-US") + "</span>";
          }).join("") || "<span class='text-neutral-400'>no requests in 24h</span>";
        }
        var overall = data.latency_overall || {};
        setText("latency-overall", overall.n
          ? "p50 " + fmtMs(overall.p50) + " · p95 " + fmtMs(overall.p95) + " · p99 " + fmtMs(overall.p99) + " (" + overall.n + ")"
          : "—");
        var byClass = document.getElementById("latency-by-class");
        if (byClass) {
          var lat = data.latency_by_class || {};
          byClass.innerHTML = Object.keys(lat).map(function (key) {
            var item = lat[key];
            return "<div class='flex items-center justify-between gap-2 text-neutral-500'>" +
              "<span>" + esc(key) + "</span><span class='text-[#111111]'>" +
              (item.n ? "p50 " + fmtMs(item.p50) + " / p95 " + fmtMs(item.p95) : "—") +
              "</span></div>";
          }).join("");
        }
      }

      function renderClasses(data) {
        var tbody = document.getElementById("classes-tbody");
        if (!tbody) { return; }
        tbody.innerHTML = (data.classes || []).map(function (entry) {
          return "<tr><td class='px-3 py-2 font-mono'>" + esc(entry["class"]) + "</td>" +
            "<td class='px-3 py-2 text-right font-mono'>" + Number(entry.requests || 0).toLocaleString("en-US") + "</td></tr>";
        }).join("");
      }

      function renderErrors(data) {
        var tbody = document.getElementById("errors-tbody");
        if (!tbody) { return; }
        var errors = data.recent_errors || [];
        tbody.innerHTML = errors.length ? errors.map(function (r) {
          var d = new Date(r.ts * 1000);
          var time = String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0") +
            " " + String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
          return "<tr><td class='px-3 py-2 font-mono whitespace-nowrap'>" + esc(time) + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + esc(r.provider || "—") + " / " + esc(r.model) + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + (r.upstream_status ? esc(r.upstream_status) : "—") + "</td>" +
            "<td class='px-3 py-2 font-mono text-neutral-500 max-w-[460px] truncate' title='" + esc(r.error_body || "") + "'>" +
              esc(r.error_body || "upstream error") + "</td></tr>";
        }).join("") : "<tr><td colspan='4' class='py-6 px-3 text-neutral-400 font-mono'>no errors in the last 24h</td></tr>";
      }

      // ---- Breakers (binary status: available / not available) ----
      function renderBreakers(data) {
        var grid = document.getElementById("breaker-grid");
        if (!grid) { return; }
        grid.innerHTML = (data.breakers || []).map(function (b) {
          var down = Boolean(b.all_quarantined) || String(b.state).toLowerCase() === "open";
          var label = down ? "not available" : "available";
          var pill = down ? "text-[#B91C1C] bg-[#FDF3F3] border-[#F5D3D3]"
            : "text-[#2F9E66] bg-[#EDF9F2] border-[#C6EED8]";
          var dot = down ? "bg-[#B91C1C]" : "bg-brandGreen";
          var total = b.models_total || 0;
          var routable = b.models_routable || 0;
          var countLabel = total ? " \u00b7 " + routable + "/" + total + " models" : "";
          var isCli = String(b.kind || "").toLowerCase() === "exec";
          var target = (isCli ? "CLI" : "HTTP") + (b.endpoint ? " \u00b7 " + b.endpoint : "");
          return "<div class='corner-frame p-3 flex items-center gap-2 text-[12px]'>" +
            "<span class='w-1.5 h-1.5 rounded-full " + dot + "'></span>" +
            "<span class='flex-1 min-w-0'>" +
              "<span class='block font-medium'>" + esc(providerLabel(b.provider)) + countLabel + "</span>" +
              "<span class='block text-[10px] font-mono uppercase tracking-wider text-neutral-400'>" + esc(target) + "</span>" +
            "</span>" +
            "<span class='text-[10px] font-mono uppercase tracking-wider px-2 py-0.5 rounded-[2px] border " + pill + "'>" + esc(label) + "</span></div>";
        }).join("");
      }

      function renderLanes(data) {
        var tbody = document.getElementById("lanes-tbody");
        if (!tbody) { return; }
        tbody.innerHTML = (data.lanes || []).map(function (lane) {
          var retry = Number(lane.retry_in_s) || 0;
          return "<tr><td class='px-3 py-2 font-medium'>" + esc(lane.name) + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + esc(lane.state) + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + esc(lane.healthy_models) + "/" + esc(lane.total_models) + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + (retry > 0 ? esc(retry) + "s" : "—") + "</td></tr>";
        }).join("");
      }

      // ---- Usage breakdown (full pool, grouped by provider) ----
      function renderBreakdown(data) {
        var tbody = document.getElementById("breakdown-tbody");
        if (!tbody) { return; }
        var pool = data.all_models || [];
        var poolTotal = pool.reduce(function (a, m) { return a + (m.requests || 0); }, 0);
        var providerColor = { "nvidia-nim": "bg-[#8E6FF7]", "meridian": "bg-[#5DD1B8]" };
        var groups = {};
        pool.forEach(function (m) {
          (groups[m.provider] = groups[m.provider] || []).push(m);
        });
        var html = "";
        Object.keys(groups).sort().forEach(function (prov) {
          var items = groups[prov].slice().sort(function (a, b) { return (b.requests || 0) - (a.requests || 0); });
          var gRequests = items.reduce(function (a, m) { return a + (m.requests || 0); }, 0);
          var gTokens = items.reduce(function (a, m) { return a + (m.tokens || 0); }, 0);
          var gPct = poolTotal ? (gRequests / poolTotal) * 100 : 0;
          var color = providerColor[prov] || "bg-[#94A3B8]";
          html += "<tr class='hover:bg-neutral-50/70 transition-colors'>" +
            "<td class='py-3 px-4 border-r border-[#EBEBEB]'>" +
              "<div class='flex items-center gap-2 font-mono text-[11px] font-semibold tracking-wider text-[#111111]'>" +
                "<span class='w-2 h-2 rounded-[1px] " + color + "'></span><span>" + esc(providerLabel(prov)).toUpperCase() + "</span>" +
              "</div></td>" +
            "<td class='py-3 px-4 text-right font-mono text-[12px] text-neutral-500'>" + gRequests.toLocaleString("en-US") + "</td>" +
            "<td class='py-3 px-4 text-right font-mono text-[12px] text-neutral-500 border-r border-[#EBEBEB]'>" + fmtTok(gTokens) + "</td>" +
            "<td class='py-3 px-4'><div class='flex items-center justify-between gap-4'>" +
              "<div class='flex-1'></div>" +
              "<span class='font-mono text-[12px] font-bold text-[#111111] w-12 text-right'>" + gPct.toFixed(1) + "%</span>" +
            "</div></td></tr>";
          items.forEach(function (m) {
            var pct = poolTotal ? ((m.requests || 0) / poolTotal) * 100 : 0;
            var filled = Math.min(36, Math.round(pct / 100 * 36));
            var segs = "";
            for (var i = 0; i < 36; i++) {
              segs += "<span class='h-[6px] flex-1 rounded-[1px] " + (i < filled ? color : "bg-[#F2F2F4]") + "'></span>";
            }
            var tier = m.tier || "";
            var availTag = m.enabled === false
              ? "<span class='ml-1 text-[9.5px] uppercase tracking-wider text-[#B91C1C]'>not available</span>"
              : "";
            html += "<tr class='hover:bg-neutral-50/70 transition-colors'>" +
              "<td class='py-3 px-4 border-r border-[#EBEBEB]'>" +
                "<div class='font-medium text-[#111111]'>" + esc(m.model) + availTag + "</div>" +
                "<div class='text-[10.5px] font-mono uppercase tracking-wider text-neutral-400 mt-0.5'>" + esc(providerLabel(prov)) + " · " + esc(tier) + " · r" + (m.rank || 0) + " · " + esc(m.health || "unknown") + " · ok " + Math.round((m.success_rate || 0) * 100) + "% · p50 " + fmtMs((m.latency_ms || {}).p50 || 0) + " / p95 " + fmtMs((m.latency_ms || {}).p95 || 0) + " / p99 " + fmtMs((m.latency_ms || {}).p99 || 0) + " · in " + fmtTok(m.tokens_in || 0) + " / out " + fmtTok(m.tokens_out || 0) + " · " + fmtMoney(m.spend_usd || 0) + " · ctx " + (m.context_window ? fmtTok(m.context_window) : "unbounded") + " · " + esc((m.capabilities || []).join(",")) + "</div>" +
              "</td>" +
              "<td class='py-3 px-4 text-right font-mono text-[12px] font-semibold text-[#111111]'>" + (m.requests || 0).toLocaleString("en-US") + "</td>" +
              "<td class='py-3 px-4 text-right font-mono text-[12px] font-semibold text-[#111111] border-r border-[#EBEBEB]'>" + fmtTok(m.tokens || 0) + "</td>" +
              "<td class='py-3 px-4'><div class='flex items-center justify-between gap-4'>" +
                "<div class='flex items-center gap-[2px] flex-1 max-w-[540px]'>" + segs + "</div>" +
                "<span class='font-mono text-[12px] font-semibold text-[#111111] w-12 text-right'>" + (pct > 0 && pct < 0.05 ? "<0.1%" : pct.toFixed(1) + "%") + "</span>" +
              "</div></td></tr>";
          });
        });
        tbody.innerHTML = html || "<tr><td colspan='4' class='py-6 px-4 text-neutral-400 font-mono text-[12px]'>no models configured</td></tr>";
      }

      // ---- Call history: server-backed pagination over the full log ----
      var historyPage = 1;
      var historySize = 10;
      var historyTotal = 0;
      var historyFilter = "all";
      var historyRows = [];

      function fmtLogRow(r) {
        var d = new Date(r.ts * 1000);
        var time = String(d.getMonth() + 1).padStart(2, "0") + "-" +
          String(d.getDate()).padStart(2, "0") + " " +
          String(d.getHours()).padStart(2, "0") + ":" +
          String(d.getMinutes()).padStart(2, "0");
        return {
          time: time,
          inputAll: fmtTok(r.tokens_in),
          output: fmtTok(r.tokens_out),
          timing: fmtMs(r.latency_ms),
          provider: r.provider || "—",
          klass: r.klass || "—",
          model: r.model,
          status: r.outcome,
          statusTitle: r.error_body || (r.upstream_status ? "HTTP " + r.upstream_status : ""),
          cost: fmtMoney(r.spend_usd)
        };
      }

      function renderHistoryFilters() {
        var host = document.getElementById("history-filter");
        if (!host) { return; }
        var options = ["all", "ok", "error", "denied", "client_disconnect"];
        host.innerHTML = options.map(function (key) {
          var active = historyFilter === key;
          return "<button type='button' data-filter='" + key + "' onclick=\"setHistoryFilter('" + key + "')\" " +
            "class='px-2 py-0.5 rounded-[2px] border cursor-pointer " +
            (active ? "text-white bg-[#111111] border-[#111111]" : "text-neutral-500 bg-white border-[#EBEBEB] hover:border-neutral-300") +
            "'>" + esc(key === "all" ? "all" : key) + "</button>";
        }).join("");
      }

      function renderHistoryRows(rows) {
        var tbody = document.getElementById("logs-tbody");
        if (!tbody) { return; }
        tbody.innerHTML = "";
        var visible = historyFilter === "all" ? rows : rows.filter(function (r) { return r.outcome === historyFilter; });
        visible.forEach(function (r) {
          var log = fmtLogRow(r);
          var ok = log.status === "ok";
          var tr = document.createElement("tr");
          tr.className = "hover:bg-neutral-50/80 transition-colors";
          tr.innerHTML =
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] whitespace-nowrap font-mono'>" + log.time + "</td>" +
            "<td class='py-3.5 px-4 text-[12px] text-neutral-500 whitespace-nowrap font-mono'>" + esc(log.provider) + "</td>" +
            "<td class='py-3.5 px-4 text-[12px] text-neutral-500 whitespace-nowrap font-mono'>" + esc(log.klass) + "</td>" +
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] text-right whitespace-nowrap font-mono'>" + log.inputAll + "</td>" +
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] text-right whitespace-nowrap font-mono'>" + log.output + "</td>" +
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] text-right whitespace-nowrap font-mono'>" + log.timing + "</td>" +
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] whitespace-nowrap font-medium max-w-[300px] truncate' title='" + esc(log.model) + "'>" + esc(log.model) + "</td>" +
            "<td class='py-3.5 px-4 whitespace-nowrap'><span title='" + esc(log.statusTitle) + "' class='inline-flex items-center px-2.5 py-0.5 text-[10.5px] font-mono font-medium tracking-wider uppercase rounded-[2px] border " +
              (ok ? "text-[#2F9E66] bg-[#EDF9F2] border-[#C6EED8]" : "text-[#B91C1C] bg-[#FDF3F3] border-[#F5D3D3]") + "'>" + esc(log.status) + "</span></td>" +
            "<td class='py-3.5 px-4 font-mono text-[12px] text-[#111111] text-right whitespace-nowrap'>" + log.cost + "</td>";
          tbody.appendChild(tr);
        });
        setText("showing-count", String(visible.length));
        setText("history-total", String(historyTotal));
      }

      function updateNav() {
        var prevBtn = document.getElementById("prev-btn");
        var nextBtn = document.getElementById("next-btn");
        var maxPage = Math.max(1, Math.ceil(historyTotal / historySize));
        if (historyPage > maxPage) { historyPage = maxPage; }
        var atFirst = historyPage <= 1;
        var atLast = historyPage >= maxPage;
        if (prevBtn) {
          prevBtn.disabled = atFirst;
          prevBtn.className = "h-8 px-3 border border-[#EBEBEB] rounded text-[12px] font-medium " +
            (atFirst ? "text-neutral-400 bg-white cursor-not-allowed" : "text-[#111111] bg-white hover:border-neutral-300 hover:bg-neutral-50 cursor-pointer transition-colors") +
            " flex items-center gap-1";
        }
        if (nextBtn) {
          nextBtn.disabled = atLast;
          nextBtn.className = "h-8 px-3 border border-[#EBEBEB] rounded text-[12px] font-medium " +
            (atLast ? "text-neutral-400 bg-white cursor-not-allowed" : "text-[#111111] bg-white hover:border-neutral-300 hover:bg-neutral-50 cursor-pointer transition-colors") +
            " flex items-center gap-1";
        }
      }

      function fetchHistory(page, size) {
        var offset = Math.max(0, (page - 1) * size);
        fetch("/dashboard/history?offset=" + offset + "&limit=" + size + window.location.search, { cache: "no-store" })
          .then(function (resp) { return resp.ok ? resp.json() : null; })
          .then(function (pg) {
            if (!pg) { return; }
            historyTotal = Number(pg.total) || 0;
            historyPage = page;
            historySize = size;
            historyRows = pg.requests || [];
            renderHistoryRows(historyRows);
            updateNav();
          })
          .catch(function () {});
      }

      function changePage(delta) {
        var maxPage = Math.max(1, Math.ceil(historyTotal / historySize));
        var next = Math.min(Math.max(1, historyPage + delta), maxPage);
        fetchHistory(next, historySize);
      }
      function updatePageSize(val) {
        historySize = parseInt(val, 10) || 10;
        fetchHistory(1, historySize);
      }
      window.changePage = changePage;
      window.updatePageSize = updatePageSize;
      window.setHistoryFilter = function (key) {
        historyFilter = key;
        renderHistoryFilters();
        renderHistoryRows(historyRows);
      };

      function render(next) {
        data = next;
        RATE = Number(data.usd_to_cny) || 7.2;
        window.SB_RATE = RATE;
        CEILING = Number(data.ceiling_usd) || 50;
        renderOverview(data);
        renderOutcomesAndLatency(data);
        renderClasses(data);
        renderErrors(data);
        renderBreakers(data);
        renderLanes(data);
        renderBreakdown(data);
        renderHistoryFilters();
        fetchHistory(historyPage, historySize);
      }
      render(DASHBOARD_DATA);

      // ---- Live refresh: poll stats so provider/model edits appear without a reload ----
      var lastBlob = JSON.stringify(DASHBOARD_DATA);
      function poll() {
        fetch("/dashboard/stats" + window.location.search, { cache: "no-store" })
          .then(function (resp) { return resp.ok ? resp.json() : null; })
          .then(function (next) {
            if (!next) { return; }
            var blob = JSON.stringify(next);
            if (blob === lastBlob) { return; }
            lastBlob = blob;
            render(next);
          })
          .catch(function () {});
      }
      setInterval(poll, 5000);

      window.refreshDashboard = refreshDashboard;
    })();
    </script>
</body>
</html>
"""


def render_dashboard_html(data: Mapping[str, Any], host: str = "") -> str:
    """Render the single self-contained HTML page for a snapshot."""
    models = data.get("models") or []
    classes = data.get("classes") or []
    breakers = data.get("breakers") or []
    pool_ctx = data.get("pool_context") or {}
    replacements = {
        "__HEAD__": SHARED_HEAD,
        "__CSS__": _CSS,
        "__TOAST__": TOAST_HTML,
        "__NAV__": render_nav("view"),
        "__SHARED_JS__": SHARED_JS_HELPERS,
        "__HOST__": escape(host),
        "__REQ_1H__": str(data.get("requests_last_1h", 0)),
        "__REQ_24H__": str(data.get("requests_last_24h", 0)),
        "__MODELS_ROWS__": "\n".join(_model_rows(models)),
        "__ALL_MODELS_ROWS__": "\n".join(_all_model_rows(data.get("all_models") or []))
        or "<div class='empty'>no models configured</div>",
        "__CLASSES_ROWS__": "\n".join(_class_rows(classes)),
        "__BREAKERS_ROWS__": "\n".join(_breaker_rows(breakers)),
        "__SPEND__": f"{float(data.get('spend_today', 0.0)):.4f}",
        "__AUTH_MODE__": str(data.get("auth_mode", "")),
        "__POOL_CTX__": _fmt_tok(int(pool_ctx["window"]))
        if pool_ctx.get("window")
        else "unbounded",
        "__DATA__": json.dumps(data).replace("<", "\\u003c"),
    }
    html = _HTML_TEMPLATE
    for token, value in replacements.items():
        html = html.replace(token, value)
    return html
