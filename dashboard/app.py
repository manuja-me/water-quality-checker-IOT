#!/usr/bin/env python3
"""
AquaCheck Live Telemetry Bridge & Web Visualizer
Provides real-time Server-Sent Events (SSE) telemetry from the ESP32 USB-UART interface
or simulates realistic multi-vial liquid sample testing in mock mode.
"""

import argparse
import atexit
import ipaddress
import json
import os
import queue
import random
import secrets
import sys
import threading
import time
from datetime import datetime, timezone

from flask import Flask, Response, render_template_string, request

DEFAULT_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 5000
MAX_SSE_CLIENTS = 10
SUBSCRIBER_QUEUE_SIZE = 32
SSE_KEEPALIVE_SECONDS = 15.0
AUTH_TOKEN_ENV_VAR = "AQUACHECK_AUTH_TOKEN"

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

app = Flask(__name__)
app.config["MOCK_MODE"] = False
app.config["SERIAL_PORT"] = None
app.config["MAX_SSE_CLIENTS"] = MAX_SSE_CLIENTS
app.config["AUTH_TOKEN"] = None

# Single SLS 614 & WHO threshold configuration synchronized with
# evaluateWaterSafety() in firmware/aquacheck_esp32/aquacheck_esp32.ino (L380-L395).
# Firmware cutoffs:
#   - Hazardous TDS: tds > 1000.0 ppm
#   - Unsafe Turbidity: ntu > 5.0 NTU
#   - Unsafe pH: ph < 6.5 or ph > 8.5
#   - Permissible: tds > 500.0 ppm or ntu > 2.0 NTU
SLS614_THRESHOLDS = {
    "ph": {"safe_min": 6.5, "safe_max": 8.5},
    "tds": {"safe_max": 500.0, "permissible_max": 1000.0},
    "turb": {"safe_max": 2.0, "permissible_max": 5.0},
}

# Sample Simulation Profiles (for Demo / Mock Mode) — covers all five firmware verdicts
SAMPLE_PROFILES = [
    {
        "name": "Vial A: Deionized Water",
        "temp": 24.8,
        "ph": 7.05,
        "turb": 0.2,
        "tds": 15,
        "status": "SAFE",
    },
    {
        "name": "Vial B: Municipal Tap Water",
        "temp": 25.1,
        "ph": 7.34,
        "turb": 1.4,
        "tds": 195,
        "status": "SAFE",
    },
    {
        "name": "Vial C: Hard Borehole Water",
        "temp": 25.3,
        "ph": 7.60,
        "turb": 3.2,
        "tds": 680,
        "status": "PERMISSIBLE",
    },
    {
        "name": "Vial D: Muddy Silt Runoff",
        "temp": 24.9,
        "ph": 6.92,
        "turb": 46.8,
        "tds": 320,
        "status": "UNSAFE_TURBIDITY",
    },
    {
        "name": "Vial E: Acidic Rainwater Runoff",
        "temp": 24.6,
        "ph": 5.45,
        "turb": 0.8,
        "tds": 85,
        "status": "UNSAFE_PH",
    },
    {
        "name": "Vial F: High-Saline Well",
        "temp": 25.5,
        "ph": 8.35,
        "turb": 1.8,
        "tds": 1380,
        "status": "HAZARDOUS_TDS",
    },
]

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AquaCheck | Live Telemetry Dashboard</title>
    <style>
        :root {
            --bg-color: #0F172A;
            --card-bg: #1E293B;
            --accent-teal: #2DD4BF;
            --accent-blue: #38BDF8;
            --text-main: #F8FAFC;
            --text-muted: #94A3B8;
            --border-color: #334155;
            --neutral-slate: #64748B;
            --safe-green: #22C55E;
            --warn-yellow: #EAB308;
            --amber-warn: #F59E0B;
            --danger-red: #EF4444;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
        body { background: var(--bg-color); color: var(--text-main); padding: 24px; min-height: 100vh; }
        :focus-visible { outline: 2px solid var(--accent-blue); outline-offset: 2px; }
        .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
        .header { display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; border-bottom: 1px solid var(--border-color); padding-bottom: 16px; margin-bottom: 20px; }
        .logo { font-size: 24px; font-weight: 800; color: var(--accent-blue); letter-spacing: 0.5px; }
        .header-meta { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; }
        .header-controls { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; justify-content: flex-end; }
        .badge { padding: 5px 14px; border-radius: 999px; font-size: 12px; font-weight: 700; letter-spacing: 0.4px; border: 1px solid transparent; }
        .badge-connecting { background: #1E293B; color: #CBD5E1; border-color: #475569; }
        .badge-live { background: #064E3B; color: #6EE7B7; border-color: #10B981; }
        .badge-mock { background: #78350F; color: #FDE68A; border-color: #F59E0B; }
        .badge-stale { background: #7C2D12; color: #FDBA74; border-color: #F97316; }
        .badge-disconnected { background: #7F1D1D; color: #FCA5A5; border-color: #EF4444; }
        .badge-paused { background: #334155; color: #F1F5F9; border-color: #64748B; }
        .stream-toggle { background: #1E293B; color: #F8FAFC; border: 1px solid #64748B; border-radius: 8px; padding: 6px 14px; font-size: 12px; font-weight: 600; cursor: pointer; transition: background-color 0.2s ease, border-color 0.2s ease; }
        .stream-toggle:hover { background: #334155; border-color: var(--accent-blue); }
        .stream-toggle[aria-pressed="true"] { background: #0C4A6E; color: #E0F2FE; border-color: var(--accent-blue); }
        .last-updated { font-size: 12px; color: var(--text-muted); }
        .sample-banner { display: none; background: rgba(245, 158, 11, 0.14); border: 1px solid var(--amber-warn); color: #FDE68A; border-radius: 10px; padding: 10px 16px; margin-bottom: 18px; font-size: 13px; font-weight: 600; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
        .sample-banner.visible { display: flex; }
        .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 18px; margin-bottom: 24px; }
        .card { background: var(--card-bg); border: 2px solid var(--border-color); border-radius: 12px; padding: 20px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.2); transition: border-color 0.25s ease; }
        .card-safe { border-color: var(--safe-green); }
        .card-permissible { border-color: var(--warn-yellow); }
        .card-unsafe { border-color: var(--danger-red); }
        .card-header { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; }
        .card-title { font-size: 13px; font-weight: 400; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.7px; }
        .metric-badge { padding: 3px 10px; border-radius: 999px; font-size: 11px; font-weight: 700; letter-spacing: 0.3px; border: 1px solid transparent; white-space: nowrap; }
        .metric-badge-neutral { background: rgba(100, 116, 139, 0.2); color: #CBD5E1; border-color: #475569; }
        .metric-badge-safe { background: rgba(34, 197, 94, 0.16); color: #86EFAC; border-color: var(--safe-green); }
        .metric-badge-permissible { background: rgba(234, 179, 8, 0.18); color: #FDE047; border-color: var(--warn-yellow); }
        .metric-badge-unsafe { background: rgba(239, 68, 68, 0.18); color: #FCA5A5; border-color: var(--danger-red); }
        .card-value { font-size: 36px; font-weight: 700; color: var(--text-main); margin-bottom: 4px; }
        .card-unit { font-size: 14px; font-weight: 500; color: var(--accent-teal); }
        .card-subtext { font-size: 12px; color: var(--text-muted); margin-top: 8px; line-height: 1.4; }
        .status-box { background: var(--card-bg); border: 2px solid var(--neutral-slate); border-radius: 12px; padding: 24px; text-align: center; margin-bottom: 24px; transition: border-color 0.25s ease, background-color 0.25s ease; }
        .status-title { font-size: 14px; font-weight: 400; color: var(--text-muted); text-transform: uppercase; margin-bottom: 6px; }
        .status-badge { font-size: 26px; font-weight: 800; color: #CBD5E1; letter-spacing: 0.8px; }
        .status-detail { font-size: 13px; color: var(--text-muted); margin-top: 10px; line-height: 1.45; }
        .status-benchmarks { display: flex; justify-content: space-around; flex-wrap: wrap; gap: 10px 18px; margin-top: 14px; font-size: 12px; color: var(--text-muted); border-top: 1px solid var(--border-color); padding-top: 12px; }
        .benchmark-item { display: inline-flex; gap: 6px; align-items: baseline; }
        .benchmark-label { color: var(--text-main); font-weight: 700; }
        .footer { font-size: 11px; color: var(--text-muted); text-align: center; margin-top: 36px; }
        @media (prefers-reduced-motion: reduce) {
            .card, .status-box, .stream-toggle { transition: none; }
        }
    </style>
</head>
<body>
    <header class="header">
        <div>
            <h1 class="logo">AQUACHECK</h1>
            <div style="font-size: 12px; color: var(--text-muted);">Portable Multi-Parameter Water Quality Monitor (ESP32)</div>
        </div>
        <div class="header-meta">
            <div class="header-controls">
                <button type="button" id="stream-toggle" class="stream-toggle" aria-pressed="false">Pause live stream</button>
                <div class="badge badge-connecting" role="status" aria-atomic="true" id="conn-badge" data-state="CONNECTING">CONNECTING...</div>
            </div>
            <div class="last-updated" id="last-updated">Last updated: --</div>
        </div>
    </header>

    <main>
        <div id="status-live-region" class="sr-only" role="status" aria-atomic="true"></div>
        <div id="alert-live-region" class="sr-only" role="alert" aria-atomic="true"></div>

        <div class="sample-banner" id="sample-banner" role="status">
            <span>SIMULATED DEMO DATA — NOT LIVE WATER TELEMETRY</span>
            <span id="sample-name">Active Vial: --</span>
        </div>

        <div class="status-box" id="status-card" data-state="CONNECTING">
            <h2 class="status-title">Sri Lanka Standard SLS 614 &amp; WHO Classification</h2>
            <div class="status-badge" id="status-val">WAITING FOR TELEMETRY...</div>
            <div class="status-detail" id="status-detail">Connecting to telemetry stream. No safety verdict is shown until verified sensor data arrives.</div>
            <div class="status-benchmarks" id="status-benchmarks">
                <span class="benchmark-item"><span class="benchmark-label">pH:</span> Safe 6.5 - 8.5 | Unsafe &lt; 6.5 or &gt; 8.5</span>
                <span class="benchmark-item"><span class="benchmark-label">TDS:</span> Safe &lt;= 500 ppm | Permissible &gt; 500 ppm | Hazardous &gt; 1000 ppm</span>
                <span class="benchmark-item"><span class="benchmark-label">Turbidity:</span> Safe &lt;= 2.0 NTU | Permissible &gt; 2.0 NTU | Unsafe &gt; 5.0 NTU</span>
            </div>
        </div>

        <div class="grid">
            <div class="card" id="ph-card" data-status="waiting">
                <div class="card-header">
                    <h2 class="card-title">Acidity / Alkalinity</h2>
                    <span class="metric-badge metric-badge-neutral" id="ph-badge">Waiting</span>
                </div>
                <div class="card-value"><span id="ph-val">--</span> <span class="card-unit">pH</span></div>
                <div class="card-subtext">Safe: 6.5 - 8.5 pH</div>
            </div>
            <div class="card" id="tds-card" data-status="waiting">
                <div class="card-header">
                    <h2 class="card-title">Total Dissolved Solids</h2>
                    <span class="metric-badge metric-badge-neutral" id="tds-badge">Waiting</span>
                </div>
                <div class="card-value"><span id="tds-val">--</span> <span class="card-unit">ppm</span></div>
                <div class="card-subtext">Safe: &lt;= 500 ppm | Permissible: &lt;= 1000 ppm</div>
            </div>
            <div class="card" id="turb-card" data-status="waiting">
                <div class="card-header">
                    <h2 class="card-title">Water Turbidity (Clarity)</h2>
                    <span class="metric-badge metric-badge-neutral" id="turb-badge">Waiting</span>
                </div>
                <div class="card-value"><span id="turb-val">--</span> <span class="card-unit">NTU</span></div>
                <div class="card-subtext">Safe: &lt;= 2.0 NTU | Permissible: &lt;= 5.0 NTU</div>
            </div>
            <div class="card" id="temp-card" data-status="reference">
                <div class="card-header">
                    <h2 class="card-title">Sample Liquid Temperature</h2>
                    <span class="metric-badge metric-badge-neutral" id="temp-badge">Reference</span>
                </div>
                <div class="card-value"><span id="temp-val">--</span> <span class="card-unit">°C</span></div>
                <div class="card-subtext">Reference temperature for sensor calibration</div>
            </div>
        </div>
    </main>

    <footer class="footer">
        AquaCheck Embedded Systems Mini-Project | Technical Diagnostics Telemetry Engine
    </footer>

    <script>
        const STALE_TIMEOUT_MS = 5000;
        // Synchronized with evaluateWaterSafety() in firmware/aquacheck_esp32/aquacheck_esp32.ino (L380-L395)
        const THRESHOLDS = {{ thresholds | tojson }};
        const ALERT_STATUSES = new Set(['UNSAFE_PH', 'UNSAFE_TURBIDITY', 'HAZARDOUS_TDS']);
        const connBadge = document.getElementById('conn-badge');
        const streamToggle = document.getElementById('stream-toggle');
        const lastUpdatedEl = document.getElementById('last-updated');
        const sampleBanner = document.getElementById('sample-banner');
        const sampleNameEl = document.getElementById('sample-name');
        const statusCard = document.getElementById('status-card');
        const statusVal = document.getElementById('status-val');
        const statusDetail = document.getElementById('status-detail');
        const metricElements = {
            ph: { card: document.getElementById('ph-card'), badge: document.getElementById('ph-badge') },
            tds: { card: document.getElementById('tds-card'), badge: document.getElementById('tds-badge') },
            turb: { card: document.getElementById('turb-card'), badge: document.getElementById('turb-badge') }
        };
        const statusLiveRegion = document.getElementById('status-live-region');
        const alertLiveRegion = document.getElementById('alert-live-region');

        let evtSource = null;
        let connState = 'CONNECTING';
        let staleTimer = null;
        let lastUpdatedLabel = null;
        let activeServerError = null;
        let lastStatus = null;
        let isPaused = false;

        function clearStaleTimer() {
            if (staleTimer !== null) {
                clearTimeout(staleTimer);
                staleTimer = null;
            }
        }

        function formatTimestamp(isoString) {
            const parsed = isoString ? new Date(isoString) : new Date();
            if (Number.isNaN(parsed.getTime())) {
                return new Date().toLocaleTimeString();
            }
            return parsed.toLocaleTimeString();
        }

        function setBadge(state, text, cssClass) {
            connState = state;
            connBadge.dataset.state = state;
            connBadge.className = 'badge ' + cssClass;
            if (connBadge.textContent !== text) {
                connBadge.textContent = text;
            }
            statusCard.dataset.state = state;
        }

        function setConnectingState(detailText) {
            setBadge('CONNECTING', 'CONNECTING...', 'badge-connecting');
            statusVal.textContent = 'WAITING FOR TELEMETRY...';
            statusVal.style.color = '#CBD5E1';
            statusCard.style.borderColor = '#64748B';
            statusDetail.textContent = detailText || 'Connecting to telemetry stream...';
        }

        function setStaleState(detailText) {
            clearStaleTimer();
            setBadge('STALE', 'STALE DATA', 'badge-stale');
            statusVal.textContent = 'STALE TELEMETRY — VERDICT EXPIRED';
            statusVal.style.color = '#F59E0B';
            statusCard.style.borderColor = '#F59E0B';
            const suffix = lastUpdatedLabel ? ` Last valid reading at ${lastUpdatedLabel}.` : '';
            statusDetail.textContent = (detailText || 'No telemetry received for over 5 seconds. Check ESP32 power, USB serial cable, or server status.') + suffix;
        }

        function setDisconnectedState(message, recovery) {
            clearStaleTimer();
            setBadge('DISCONNECTED', 'DISCONNECTED', 'badge-disconnected');
            statusVal.textContent = 'DISCONNECTED — VERDICT UNAVAILABLE';
            statusVal.style.color = '#EF4444';
            statusCard.style.borderColor = '#EF4444';
            const parts = [];
            if (message) parts.push(message);
            if (recovery) parts.push(recovery);
            if (lastUpdatedLabel) parts.push(`Last valid reading at ${lastUpdatedLabel}.`);
            statusDetail.textContent = parts.join(' ') || 'Telemetry connection lost. Restart the server or reconnect the ESP32 USB cable.';
        }

        function armStaleWatchdog(detailOnTimeout) {
            clearStaleTimer();
            if (isPaused) {
                return;
            }
            staleTimer = setTimeout(() => {
                if (!isPaused && connState !== 'DISCONNECTED') {
                    setStaleState(detailOnTimeout);
                }
            }, STALE_TIMEOUT_MS);
        }

        const VERDICT_MAP = {
            'SAFE': {
                label: 'SAFE (POTABLE WATER)',
                textColor: '#22C55E',
                borderColor: '#22C55E',
                detail: 'All parameters within SLS 614 & WHO drinking water limits.'
            },
            'PERMISSIBLE': {
                label: 'PERMISSIBLE (SLS 614 MARGINAL)',
                textColor: '#EAB308',
                borderColor: '#EAB308',
                detail: 'Readings are marginal under SLS 614 guidelines; monitor closely.'
            },
            'UNSAFE_PH': {
                label: 'UNSAFE - ABNORMAL pH (OUTSIDE 6.5 - 8.5)',
                textColor: '#EF4444',
                borderColor: '#EF4444',
                detail: 'pH is outside the safe potable range (6.5 - 8.5).'
            },
            'UNSAFE_TURBIDITY': {
                label: 'UNSAFE - HIGH TURBIDITY (>5.0 NTU)',
                textColor: '#EF4444',
                borderColor: '#EF4444',
                detail: 'Suspended solids exceed the 5.0 NTU drinking water limit.'
            },
            'HAZARDOUS_TDS': {
                label: 'HAZARDOUS - MINERAL OVERLOAD (>1000 PPM)',
                textColor: '#EF4444',
                borderColor: '#EF4444',
                detail: 'Total dissolved solids exceed the 1000 ppm hazardous threshold.'
            }
        };

        const METRIC_STYLES = {
            safe: { label: 'Safe', cardClass: 'card-safe', badgeClass: 'metric-badge-safe' },
            permissible: { label: 'Permissible', cardClass: 'card-permissible', badgeClass: 'metric-badge-permissible' },
            unsafe: { label: 'Unsafe', cardClass: 'card-unsafe', badgeClass: 'metric-badge-unsafe' }
        };

        function announceVerdictTransition(status, verdict, isMock) {
            if (status === lastStatus) {
                return;
            }
            lastStatus = status;
            const prefix = isMock ? 'Simulated water quality' : 'Water quality';
            const message = `${prefix}: ${verdict.label}. ${verdict.detail}`;
            if (ALERT_STATUSES.has(status)) {
                statusLiveRegion.textContent = '';
                alertLiveRegion.textContent = message;
            } else {
                alertLiveRegion.textContent = '';
                statusLiveRegion.textContent = message;
            }
        }

        function evaluateMetricState(metric, value) {
            if (metric === 'ph') {
                if (value < THRESHOLDS.ph.safe_min || value > THRESHOLDS.ph.safe_max) {
                    return 'unsafe';
                }
                return 'safe';
            }
            if (metric === 'tds') {
                if (value > THRESHOLDS.tds.permissible_max) {
                    return 'unsafe';
                }
                if (value > THRESHOLDS.tds.safe_max) {
                    return 'permissible';
                }
                return 'safe';
            }
            if (metric === 'turb') {
                if (value > THRESHOLDS.turb.permissible_max) {
                    return 'unsafe';
                }
                if (value > THRESHOLDS.turb.safe_max) {
                    return 'permissible';
                }
                return 'safe';
            }
            return 'safe';
        }

        function updateMetricCards(data) {
            ['ph', 'tds', 'turb'].forEach((metric) => {
                const state = evaluateMetricState(metric, data[metric]);
                const style = METRIC_STYLES[state];
                const refs = metricElements[metric];
                refs.card.dataset.status = state;
                refs.card.className = 'card ' + style.cardClass;
                refs.badge.className = 'metric-badge ' + style.badgeClass;
                refs.badge.textContent = style.label;
            });
        }

        function applyVerdict(status, isMock) {
            const hasKnownStatus = typeof status === 'string' && Object.prototype.hasOwnProperty.call(VERDICT_MAP, status);
            const rawStatus = (status === null || status === undefined || String(status).trim() === '')
                ? 'NONE'
                : String(status);
            const verdict = hasKnownStatus ? VERDICT_MAP[status] : {
                label: 'UNKNOWN STATUS (' + rawStatus + ')',
                textColor: '#CBD5E1',
                borderColor: '#94A3B8',
                detail: 'Received an unrecognized water safety classification ("' + rawStatus + '") from telemetry. Inspect individual metric cards below.'
            };

            statusCard.dataset.verdict = hasKnownStatus ? status : 'UNKNOWN';
            statusVal.textContent = verdict.label;
            statusVal.style.color = verdict.textColor;
            statusCard.style.borderColor = verdict.borderColor;
            statusDetail.textContent = isMock
                ? '[SIMULATED] ' + verdict.detail
                : verdict.detail;
            announceVerdictTransition(status, verdict, isMock);
        }

        function closeStream() {
            clearStaleTimer();
            if (evtSource) {
                evtSource.close();
                evtSource = null;
            }
        }

        function connectStream() {
            if (isPaused) {
                return;
            }
            closeStream();
            const authToken = new URLSearchParams(window.location.search).get('token');
            const streamUrl = authToken ? '/stream?token=' + encodeURIComponent(authToken) : '/stream';
            const currentSource = new EventSource(streamUrl);
            evtSource = currentSource;
            armStaleWatchdog('No telemetry received within 5 seconds of connecting. Check ESP32 connection and server status.');

            evtSource.onopen = function() {
                if (isPaused || evtSource !== currentSource) return;
                if (!activeServerError && connState !== 'LIVE' && connState !== 'MOCK') {
                    setConnectingState('Telemetry stream connected. Waiting for first sensor reading...');
                    armStaleWatchdog('Stream is open but no valid telemetry arrived within 5 seconds. Verify ESP32 serial output (115200 baud).');
                }
            };

            evtSource.addEventListener('status', function(event) {
                if (isPaused || evtSource !== currentSource || !event.data) return;
                try {
                    const payload = JSON.parse(event.data);
                    if (payload.state === 'CONNECTED') {
                        activeServerError = null;
                        setConnectingState(payload.message || 'Serial port open. Waiting for ESP32 telemetry...');
                        armStaleWatchdog('Serial port is open but no valid telemetry arrived within 5 seconds. Check ESP32 power and baud rate (115200).');
                    } else if (payload.state === 'CONNECTING' && !activeServerError && connState !== 'LIVE' && connState !== 'MOCK') {
                        setConnectingState(payload.message || 'Opening telemetry source...');
                        armStaleWatchdog('Timed out waiting for telemetry source.');
                    }
                } catch (err) {
                    // Ignore malformed status event
                }
            });

            evtSource.addEventListener('error', function(event) {
                if (isPaused || evtSource !== currentSource || !event.data) {
                    return;
                }
                try {
                    const payload = JSON.parse(event.data);
                    activeServerError = payload;
                    setDisconnectedState(
                        payload.message || 'Serial telemetry error.',
                        payload.recovery || 'Check the ESP32 USB cable and serial port configuration.'
                    );
                } catch (err) {
                    activeServerError = { message: 'Received an error from the telemetry server.' };
                    setDisconnectedState(activeServerError.message, 'Check server logs and serial port settings.');
                }
            });

            evtSource.onerror = function(event) {
                if (isPaused || evtSource !== currentSource) {
                    return;
                }
                if (event && event.data) {
                    return;
                }
                if (activeServerError) {
                    setDisconnectedState(
                        activeServerError.message,
                        activeServerError.recovery
                    );
                    return;
                }
                setDisconnectedState(
                    'Lost connection to telemetry server.',
                    'Verify that dashboard/app.py is running and refresh once restored.'
                );
            };

            evtSource.onmessage = function(event) {
                if (isPaused || evtSource !== currentSource) {
                    return;
                }
                let data;
                try {
                    data = JSON.parse(event.data);
                } catch (err) {
                    return;
                }

                if (
                    typeof data.ph !== 'number' ||
                    typeof data.tds !== 'number' ||
                    typeof data.turb !== 'number' ||
                    typeof data.temp !== 'number'
                ) {
                    return;
                }

                activeServerError = null;
                document.getElementById('ph-val').textContent = data.ph.toFixed(2);
                document.getElementById('tds-val').textContent = Math.round(data.tds);
                document.getElementById('turb-val').textContent = data.turb.toFixed(1);
                document.getElementById('temp-val').textContent = data.temp.toFixed(1);

                lastUpdatedLabel = formatTimestamp(data.timestamp);
                lastUpdatedEl.textContent = 'Last updated: ' + lastUpdatedLabel;

                const isMock = data.mode === 'mock';
                if (isMock) {
                    setBadge('MOCK', 'SIMULATION / MOCK MODE', 'badge-mock');
                    sampleBanner.classList.add('visible');
                    const nextSampleText = 'Active Vial: ' + (data.sample_name || 'Simulated Sample');
                    if (sampleNameEl.textContent !== nextSampleText) {
                        sampleNameEl.textContent = nextSampleText;
                    }
                } else {
                    setBadge('LIVE', 'LIVE SERIAL', 'badge-live');
                    sampleBanner.classList.remove('visible');
                }

                updateMetricCards(data);
                applyVerdict(data.status, isMock);
                armStaleWatchdog('Telemetry stream stalled for more than 5 seconds. Check ESP32 connection or restart the server.');
            };
        }

        streamToggle.addEventListener('click', function() {
            if (!isPaused) {
                isPaused = true;
                closeStream();
                streamToggle.setAttribute('aria-pressed', 'true');
                streamToggle.textContent = 'Resume live stream';
                setBadge('PAUSED', 'STREAM PAUSED', 'badge-paused');
            } else {
                isPaused = false;
                streamToggle.setAttribute('aria-pressed', 'false');
                streamToggle.textContent = 'Pause live stream';
                setConnectingState('Resuming live telemetry stream...');
                connectStream();
            }
        });

        connectStream();
    </script>
</body>
</html>
"""


def utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_sse(payload, event=None):
    serialized = json.dumps(payload)
    if event:
        return f"event: {event}\ndata: {serialized}\n\n"
    return f"data: {serialized}\n\n"


def _is_valid_telemetry_payload(data):
    if not isinstance(data, dict):
        return False
    for key in ("temp", "ph", "turb", "tds"):
        val = data.get(key)
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            return False
    return True


def is_loopback_host(host):
    """Return True if host refers to a loopback address (localhost, 127.0.0.0/8, ::1)."""
    if not host:
        return False
    normalized = host.strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized.strip("[]")).is_loopback
    except ValueError:
        return False


def _extract_request_token():
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[len("Bearer ") :].strip()
    return request.args.get("token", "").strip()


def _is_authorized():
    expected = app.config.get("AUTH_TOKEN")
    if not expected:
        return True
    provided = _extract_request_token()
    if not provided:
        return False
    return secrets.compare_digest(provided, expected)


@app.before_request
def enforce_token_auth():
    if request.endpoint in ("index", "stream") and not _is_authorized():
        return Response(
            json.dumps({"error": "Unauthorized. Provide a valid Bearer token."}),
            status=401,
            mimetype="application/json",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return None


@app.after_request
def apply_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    return response


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE, thresholds=SLS614_THRESHOLDS)


def generate_mock_stream(stop_event=None):
    profile_idx = 0
    step = 0
    while not (stop_event and stop_event.is_set()):
        profile = SAMPLE_PROFILES[profile_idx]
        # Add tiny realistic fluctuation
        temp = profile["temp"] + random.uniform(-0.1, 0.1)
        ph = profile["ph"] + random.uniform(-0.04, 0.04)
        turb = max(0.1, profile["turb"] + random.uniform(-0.2, 0.2))
        tds = max(5, profile["tds"] + random.uniform(-5, 5))

        payload = {
            "mode": "mock",
            "timestamp": utc_now_iso(),
            "sample_name": profile["name"],
            "temp": round(temp, 1),
            "ph": round(ph, 2),
            "turb": round(turb, 1),
            "tds": int(tds),
            "status": profile["status"],
        }
        yield format_sse(payload)
        if stop_event is not None:
            if stop_event.wait(1.0):
                break
        else:
            time.sleep(1.0)

        step += 1
        if step % 8 == 0:
            profile_idx = (profile_idx + 1) % len(SAMPLE_PROFILES)


DEFAULT_SUBSCRIBER_QUEUE_SIZE = 16
DEFAULT_SERIAL_READ_TIMEOUT = 0.5
DEFAULT_SSE_KEEPALIVE_SECONDS = 1.0


def _enqueue_latest(sub_queue, item):
    """Enqueue item without blocking; evict the oldest entry if the queue is full."""
    while True:
        try:
            sub_queue.put_nowait(item)
            return
        except queue.Full:
            try:
                sub_queue.get_nowait()
            except queue.Empty:
                pass


class SerialBroadcaster:
    """Owns a single serial.Serial reader thread and fans out SSE frames to bounded client queues."""

    def __init__(
        self,
        port,
        baudrate=115200,
        read_timeout=DEFAULT_SERIAL_READ_TIMEOUT,
        queue_maxsize=DEFAULT_SUBSCRIBER_QUEUE_SIZE,
    ):
        self.port = port
        self.baudrate = baudrate
        self.read_timeout = read_timeout
        self.queue_maxsize = queue_maxsize

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._subscribers = set()
        self._started = False
        self._state = "INIT"
        self._connecting_frame = None
        self._connected_frame = None
        self._error_frame = None
        self._thread = None

    @property
    def subscriber_count(self):
        with self._lock:
            return len(self._subscribers)

    def is_stopped(self):
        with self._lock:
            return self._state == "STOPPED"

    def subscribe(self, max_clients=None):
        """Register a bounded subscriber queue and lazily start the reader thread."""
        sub_queue = queue.Queue(maxsize=self.queue_maxsize)
        should_start = False
        initial_frames = []

        with self._lock:
            if self._state == "STOPPED":
                if self._error_frame is not None:
                    initial_frames.append(self._error_frame)
                _enqueue_latest(sub_queue, None)
                return sub_queue, initial_frames

            if max_clients is not None and len(self._subscribers) >= max_clients:
                return None, []

            self._subscribers.add(sub_queue)
            if not self._started:
                self._started = True
                should_start = True
            elif self._state == "CONNECTED" and self._connected_frame is not None:
                initial_frames.append(self._connected_frame)
            elif self._state == "CONNECTING" and self._connecting_frame is not None:
                initial_frames.append(self._connecting_frame)

        if should_start:
            self._thread = threading.Thread(
                target=self._read_loop,
                name=f"serial-reader-{self.port}",
                daemon=True,
            )
            self._thread.start()

        return sub_queue, initial_frames

    def unsubscribe(self, sub_queue):
        """Remove a subscriber queue immediately on client disconnect."""
        with self._lock:
            self._subscribers.discard(sub_queue)

    def stop(self, timeout=2.0):
        """Signal the reader thread to stop, wait for serial cleanup, and notify subscribers."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if thread is None:
            self._finish_subscribers()

    def _broadcast(self, frame):
        with self._lock:
            subscribers = list(self._subscribers)
        for sub_queue in subscribers:
            _enqueue_latest(sub_queue, frame)

    def _transition_and_broadcast(self, new_state, frame):
        with self._lock:
            self._state = new_state
            if new_state == "CONNECTING":
                self._connecting_frame = frame
            elif new_state == "CONNECTED":
                self._connected_frame = frame
            elif new_state == "ERROR":
                self._error_frame = frame
            subscribers = list(self._subscribers)
        for sub_queue in subscribers:
            _enqueue_latest(sub_queue, frame)

    def _finish_subscribers(self):
        with self._lock:
            self._state = "STOPPED"
            subscribers = list(self._subscribers)
        for sub_queue in subscribers:
            _enqueue_latest(sub_queue, None)

    def _read_loop(self):
        import serial
        from serial import SerialException

        ser = None
        try:
            connecting_frame = format_sse(
                {
                    "state": "CONNECTING",
                    "mode": "live",
                    "port": self.port,
                    "message": f"Opening serial port {self.port} at {self.baudrate} baud...",
                    "timestamp": utc_now_iso(),
                },
                event="status",
            )
            self._transition_and_broadcast("CONNECTING", connecting_frame)

            try:
                ser = serial.Serial(self.port, self.baudrate, timeout=self.read_timeout)
            except (SerialException, OSError) as exc:
                error_frame = format_sse(
                    {
                        "state": "DISCONNECTED",
                        "mode": "live",
                        "port": self.port,
                        "message": f"Failed to open serial port {self.port}: {exc}",
                        "recovery": "Verify the ESP32 is connected via USB, confirm the port path, and ensure no other serial monitor is holding the port.",
                        "timestamp": utc_now_iso(),
                    },
                    event="error",
                )
                self._transition_and_broadcast("ERROR", error_frame)
                return

            connected_frame = format_sse(
                {
                    "state": "CONNECTED",
                    "mode": "live",
                    "port": self.port,
                    "message": f"Connected to {self.port}. Waiting for ESP32 JSON telemetry...",
                    "timestamp": utc_now_iso(),
                },
                event="status",
            )
            self._transition_and_broadcast("CONNECTED", connected_frame)

            while not self._stop_event.is_set():
                try:
                    raw_line = ser.readline()
                except (SerialException, OSError) as exc:
                    error_frame = format_sse(
                        {
                            "state": "DISCONNECTED",
                            "mode": "live",
                            "port": self.port,
                            "message": f"Serial read error on {self.port}: {exc}",
                            "recovery": "Check if the ESP32 USB cable was unplugged and reconnect the device.",
                            "timestamp": utc_now_iso(),
                        },
                        event="error",
                    )
                    self._transition_and_broadcast("ERROR", error_frame)
                    break

                if not raw_line:
                    continue

                line = raw_line.decode("utf-8", errors="ignore").strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        data = None
                    if _is_valid_telemetry_payload(data):
                        data["mode"] = "live"
                        data["timestamp"] = utc_now_iso()
                        self._broadcast(format_sse(data))
        finally:
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
            self._finish_subscribers()


_broadcaster_lock = threading.Lock()
_active_broadcaster = None


def get_serial_broadcaster(port, baudrate=115200):
    """Return the shared SerialBroadcaster for (port, baudrate), creating one if needed."""
    global _active_broadcaster
    old_broadcaster = None
    with _broadcaster_lock:
        if (
            _active_broadcaster is not None
            and _active_broadcaster.port == port
            and _active_broadcaster.baudrate == baudrate
            and not _active_broadcaster.is_stopped()
        ):
            return _active_broadcaster
        old_broadcaster = _active_broadcaster
        _active_broadcaster = SerialBroadcaster(port, baudrate=baudrate)
        broadcaster = _active_broadcaster

    if old_broadcaster is not None and not old_broadcaster.is_stopped():
        old_broadcaster.stop()
    return broadcaster


def shutdown_serial_broadcaster(timeout=2.0):
    """Stop and clear the active SerialBroadcaster, closing its serial port cleanly."""
    global _active_broadcaster
    with _broadcaster_lock:
        broadcaster = _active_broadcaster
        _active_broadcaster = None
    if broadcaster is not None:
        broadcaster.stop(timeout=timeout)


atexit.register(shutdown_serial_broadcaster)


def _stream_from_serial_broadcaster(serial_broadcaster, sub_queue, initial_frames):
    try:
        for frame in initial_frames:
            yield frame
        while True:
            try:
                frame = sub_queue.get(timeout=DEFAULT_SSE_KEEPALIVE_SECONDS)
            except queue.Empty:
                if serial_broadcaster.is_stopped():
                    break
                yield ": keepalive\n\n"
                continue
            if frame is None:
                break
            yield frame
    finally:
        serial_broadcaster.unsubscribe(sub_queue)


def generate_serial_stream(port, baudrate=115200):
    serial_broadcaster = get_serial_broadcaster(port, baudrate=baudrate)
    sub_queue, initial_frames = serial_broadcaster.subscribe()
    yield from _stream_from_serial_broadcaster(serial_broadcaster, sub_queue, initial_frames)


class TelemetryBroadcaster:
    """Shares a single telemetry reader thread across bounded SSE subscriber queues."""

    def __init__(self, queue_size=SUBSCRIBER_QUEUE_SIZE):
        self._queue_size = queue_size
        self._lock = threading.Lock()
        self._subscribers = set()
        self._thread = None
        self._stop_event = None
        self._active_source = None
        self._last_status_frame = None

    def active_client_count(self):
        with self._lock:
            return len(self._subscribers)

    @staticmethod
    def _enqueue_drop_oldest(subscriber_queue, frame):
        _enqueue_latest(subscriber_queue, frame)

    def _publish(self, frame, source_thread=None):
        with self._lock:
            if source_thread is not None and self._thread is not source_thread:
                return
            if isinstance(frame, str) and frame.startswith("event: status\n"):
                self._last_status_frame = frame
            elif isinstance(frame, str) and frame.startswith("event: error\n"):
                self._last_status_frame = None
            subscribers = list(self._subscribers)
        for sub_queue in subscribers:
            self._enqueue_drop_oldest(sub_queue, frame)

    def _run(self, mock_mode, serial_port, stop_event):
        current = threading.current_thread()
        stream_iter = (
            generate_mock_stream(stop_event=stop_event)
            if mock_mode
            else generate_serial_stream(serial_port)
        )
        try:
            for frame in stream_iter:
                if stop_event.is_set():
                    break
                self._publish(frame, source_thread=current)
        finally:
            if hasattr(stream_iter, "close"):
                stream_iter.close()
            self._publish(None, source_thread=current)
            with self._lock:
                if self._thread is current:
                    self._thread = None
                    self._stop_event = None
                    self._active_source = None
                    self._last_status_frame = None

    def subscribe(self, mock_mode, serial_port, max_clients=MAX_SSE_CLIENTS):
        source = (bool(mock_mode), serial_port)
        while True:
            thread_to_join = None
            with self._lock:
                worker_alive = self._thread is not None and self._thread.is_alive()
                worker_stopping = self._stop_event is not None and self._stop_event.is_set()
                source_changed = self._active_source is not None and self._active_source != source
                if worker_alive and (worker_stopping or source_changed):
                    if self._stop_event is not None:
                        self._stop_event.set()
                    if source_changed:
                        for sub_queue in list(self._subscribers):
                            self._enqueue_drop_oldest(sub_queue, None)
                    thread_to_join = self._thread
                else:
                    if len(self._subscribers) >= max_clients:
                        return None
                    sub_queue = queue.Queue(maxsize=self._queue_size)
                    self._subscribers.add(sub_queue)
                    if worker_alive:
                        if self._last_status_frame is not None:
                            self._enqueue_drop_oldest(sub_queue, self._last_status_frame)
                    else:
                        stop_event = threading.Event()
                        worker = threading.Thread(
                            target=self._run,
                            args=(bool(mock_mode), serial_port, stop_event),
                            daemon=True,
                            name="aquacheck-telemetry-broadcaster",
                        )
                        self._stop_event = stop_event
                        self._thread = worker
                        self._active_source = source
                        self._last_status_frame = None
                        worker.start()
                    return sub_queue
            if thread_to_join is not None:
                thread_to_join.join(timeout=2.0)

    def unsubscribe(self, sub_queue):
        with self._lock:
            self._subscribers.discard(sub_queue)
            if not self._subscribers and self._stop_event is not None:
                self._stop_event.set()

    def stop(self, timeout=2.0):
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
            for sub_queue in list(self._subscribers):
                self._enqueue_drop_oldest(sub_queue, None)
            self._subscribers.clear()
            thread_to_join = self._thread
        if thread_to_join is not None and thread_to_join.is_alive():
            thread_to_join.join(timeout=timeout)


broadcaster = TelemetryBroadcaster()
atexit.register(broadcaster.stop)


def _too_many_clients_response(max_clients):
    return Response(
        json.dumps(
            {"error": f"Maximum concurrent SSE clients ({max_clients}) reached. Try again later."}
        ),
        status=503,
        mimetype="application/json",
        headers={"Retry-After": "5"},
    )


@app.route("/stream")
def stream():
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    }
    mock_mode = bool(app.config.get("MOCK_MODE", False))
    serial_port = app.config.get("SERIAL_PORT")

    if not mock_mode and not serial_port:

        def missing_port_stream():
            yield format_sse(
                {
                    "state": "DISCONNECTED",
                    "mode": "live",
                    "message": "No serial port configured on server.",
                    "recovery": "Restart the server with --port <SERIAL_PORT> or --mock.",
                    "timestamp": utc_now_iso(),
                },
                event="error",
            )

        return Response(missing_port_stream(), mimetype="text/event-stream", headers=headers)

    max_clients = int(app.config.get("MAX_SSE_CLIENTS", MAX_SSE_CLIENTS))
    if not mock_mode:
        serial_broadcaster = get_serial_broadcaster(serial_port)
        sub_queue, initial_frames = serial_broadcaster.subscribe(max_clients=max_clients)
        if sub_queue is None:
            return _too_many_clients_response(max_clients)
        return Response(
            _stream_from_serial_broadcaster(serial_broadcaster, sub_queue, initial_frames),
            mimetype="text/event-stream",
            headers=headers,
        )

    subscriber_queue = broadcaster.subscribe(
        mock_mode=True,
        serial_port=None,
        max_clients=max_clients,
    )
    if subscriber_queue is None:
        return _too_many_clients_response(max_clients)

    def event_stream():
        try:
            while True:
                try:
                    frame = subscriber_queue.get(timeout=SSE_KEEPALIVE_SECONDS)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                if frame is None:
                    break
                yield frame
        finally:
            broadcaster.unsubscribe(subscriber_queue)

    return Response(event_stream(), mimetype="text/event-stream", headers=headers)


def build_arg_parser():
    parser = argparse.ArgumentParser(description="AquaCheck Web Telemetry Server")
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--port",
        type=str,
        default=None,
        help="Serial port for live ESP32 telemetry (e.g. /dev/ttyUSB0 or COM3)",
    )
    mode_group.add_argument(
        "--mock",
        action="store_true",
        default=False,
        help="Run in simulated mock/demo mode (cannot be combined with --port)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=DEFAULT_HOST,
        help=f"HTTP interface to bind (default: {DEFAULT_HOST}; non-loopback requires --token or {AUTH_TOKEN_ENV_VAR})",
    )
    parser.add_argument(
        "--http-port",
        type=int,
        default=DEFAULT_HTTP_PORT,
        help=f"HTTP port to listen on (default: {DEFAULT_HTTP_PORT})",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help=f"Shared Bearer token for dashboard auth (also read from {AUTH_TOKEN_ENV_VAR}; required for non-loopback --host)",
    )
    parser.add_argument(
        "--max-clients",
        type=int,
        default=MAX_SSE_CLIENTS,
        help=f"Maximum concurrent SSE /stream subscribers (default: {MAX_SSE_CLIENTS})",
    )
    return parser


def parse_args(argv=None):
    parser = build_arg_parser()
    return parser.parse_args(argv)


def configure_app(args):
    if args.http_port < 1 or args.http_port > 65535:
        raise ValueError("--http-port must be between 1 and 65535.")
    if args.max_clients < 1:
        raise ValueError("--max-clients must be at least 1.")

    token = args.token if args.token is not None else os.environ.get(AUTH_TOKEN_ENV_VAR)
    if token is not None:
        token = token.strip() or None

    if not is_loopback_host(args.host):
        if not token:
            raise ValueError(
                f"Binding to non-loopback host '{args.host}' requires a shared bearer token "
                f"via --token or the {AUTH_TOKEN_ENV_VAR} environment variable."
            )
        print(
            f"[AquaCheck] WARNING: Binding to non-loopback host {args.host}:{args.http_port}. "
            "Bearer token authentication is enforced on '/' and '/stream'.",
            file=sys.stderr,
        )

    app.config["AUTH_TOKEN"] = token
    app.config["MAX_SSE_CLIENTS"] = args.max_clients

    if args.port:
        app.config["MOCK_MODE"] = False
        app.config["SERIAL_PORT"] = args.port
        print(f"[AquaCheck] Starting server with LIVE serial bridge on {args.port}...")
    else:
        app.config["MOCK_MODE"] = True
        app.config["SERIAL_PORT"] = None
        print("[AquaCheck] Starting server in MOCK / DEMO mode...")


if __name__ == "__main__":
    cli_args = parse_args()
    try:
        configure_app(cli_args)
    except ValueError as exc:
        print(f"[AquaCheck] Configuration error: {exc}", file=sys.stderr)
        sys.exit(2)
    app.run(host=cli_args.host, port=cli_args.http_port, debug=False, threaded=True)
