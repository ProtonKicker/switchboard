"""Shared visual assets for the two dashboards (viewing + control panel)."""

from __future__ import annotations

_CSS = """\
        body {
            -webkit-font-smoothing: antialiased;
            -moz-osx-font-smoothing: grayscale;
        }

        /* Architectural corner crosshair markers */
        .corner-frame {
            position: relative;
            border: 1px solid #EBEBEB;
            background: #FFFFFF;
        }
        .corner-frame::before,
        .corner-frame::after {
            content: '';
            position: absolute;
            width: 3px;
            height: 3px;
            background-color: #D4D4D8;
            z-index: 10;
        }
        .corner-frame::before {
            top: -2px;
            left: -2px;
        }
        .corner-frame::after {
            top: -2px;
            right: -2px;
        }
        .corner-bottom-left,
        .corner-bottom-right {
            position: absolute;
            width: 3px;
            height: 3px;
            background-color: #D4D4D8;
            z-index: 10;
        }
        .corner-bottom-left {
            bottom: -2px;
            left: -2px;
        }
        .corner-bottom-right {
            bottom: -2px;
            right: -2px;
        }

        .grid-cols-21 {
            grid-template-columns: repeat(21, minmax(0, 1fr));
        }

        /* Custom subtle scrollbars */
        ::-webkit-scrollbar {
            width: 6px;
            height: 6px;
        }
        ::-webkit-scrollbar-track {
            background: transparent;
        }
        ::-webkit-scrollbar-thumb {
            background: #E4E4E7;
            border-radius: 3px;
        }
        ::-webkit-scrollbar-thumb:hover {
            background: #D4D4D8;
        }
"""


SHARED_HEAD = """\
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <script src="https://cdn.tailwindcss.com"></script>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
    <script>
        tailwind.config = {
            theme: {
                extend: {
                    fontFamily: {
                        sans: ['Inter', '-apple-system', 'BlinkMacSystemFont', 'sans-serif'],
                        mono: ['JetBrains Mono', 'monospace'],
                    },
                    colors: {
                        brandPurple: '#8E6FF7',
                        brandOrange: '#E99F61',
                        brandTeal: '#5DD1B8',
                        brandGreen: '#37A96D',
                        borderGray: '#EBEBEB',
                    }
                }
            }
        }
    </script>
    <style>
        __CSS__
    </style>
"""

TOAST_HTML = """\
    <div id="toast" class="fixed bottom-5 right-5 z-50 hidden transform transition-all duration-200 bg-[#111111] text-white text-xs font-mono px-3.5 py-2.5 rounded shadow-lg border border-neutral-800 flex items-center gap-2">
        <span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span>
        <span id="toast-message">Refreshed</span>
    </div>
"""


def render_nav(active: str) -> str:
    """Top navigation linking the viewing dashboard and the control panel."""

    def link(key: str, label: str, href: str) -> str:
        cls = (
            "text-[#111111] border-b-2 border-[#8E6FF7] font-semibold"
            if active == key
            else "text-neutral-500 hover:text-[#111111] border-b-2 border-transparent"
        )
        return f'<a href="{href}" class="h-9 px-1 flex items-center text-[12px] {cls}">{label}</a>'

    return (
        '<nav class="h-12 flex items-center gap-6 border-b border-[#EBEBEB] px-6 lg:px-8">'
        '<span class="text-[12px] font-mono tracking-tight text-[#8E6FF7] font-semibold">'
        "// switchboard</span>"
        + link("view", "Viewing", "/dashboard")
        + link("control", "Control Panel", "/control")
        + '<span class="ml-auto text-[11px] font-mono uppercase tracking-wider text-neutral-400">'
        "LIVE · 24H WINDOW</span>"
        "</nav>"
    )


SHARED_JS_HELPERS = """\
      function fmtTok(n) {
        n = Number(n) || 0;
        if (n >= 1000000) { return (n / 1000000).toFixed(2) + "M"; }
        if (n >= 1000) { return (n / 1000).toFixed(1) + "k"; }
        return String(n);
      }
      function fmtMs(ms) {
        ms = Number(ms) || 0;
        return ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : Math.round(ms) + "ms";
      }
      function fmtMoney(usd) {
        return "¥" + (Number(usd) * (window.SB_RATE || 7.2)).toFixed(2);
      }
      function setText(id, text) {
        var node = document.getElementById(id);
        if (node) { node.textContent = text; }
      }
      function esc(s) {
        return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
          return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
        });
      }
      var PROVIDER_LABELS = { "meridian": "Inception Labs", "nvidia-nim": "NVIDIA NIM", "openrouter": "OpenRouter" };
      function providerLabel(p) { return PROVIDER_LABELS[p] || p; }

      var toastTimeout;
      function showToast(message) {
        var toast = document.getElementById("toast");
        var msgEl = document.getElementById("toast-message");
        if (!toast || !msgEl) { return; }
        msgEl.textContent = message;
        toast.classList.remove("hidden");
        clearTimeout(toastTimeout);
        toastTimeout = setTimeout(function () { toast.classList.add("hidden"); }, 2400);
      }
      function tick() {
        var node = document.getElementById("clock");
        if (node) {
          var d = new Date();
          node.textContent = [d.getHours(), d.getMinutes(), d.getSeconds()]
            .map(function (n) { return String(n).padStart(2, "0"); }).join(":");
        }
      }
      tick();
      setInterval(tick, 1000);
      window.showToast = showToast;
"""
