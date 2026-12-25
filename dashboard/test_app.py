"""Unit and integration tests for AquaCheck dashboard CLI, SSE streams, and initial HTML."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import app as dashboard_app
import pytest
import serial


def _parse_sse_chunk(chunk):
    """Parse a single SSE frame into (event_name, parsed_json_data)."""
    event_name = "message"
    data_lines = []
    for line in chunk.strip().splitlines():
        if line.startswith("event:"):
            event_name = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data_lines.append(line.split(":", 1)[1].strip())
    data = json.loads("\n".join(data_lines))
    return event_name, data


class TestCliModeSelection:
    def test_port_sets_live_mode(self):
        args = dashboard_app.parse_args(["--port", "/dev/ttyUSB0"])
        dashboard_app.configure_app(args)
        assert args.mock is False
        assert args.port == "/dev/ttyUSB0"
        assert dashboard_app.app.config["MOCK_MODE"] is False
        assert dashboard_app.app.config["SERIAL_PORT"] == "/dev/ttyUSB0"

    def test_mock_sets_mock_mode(self):
        args = dashboard_app.parse_args(["--mock"])
        dashboard_app.configure_app(args)
        assert args.mock is True
        assert args.port is None
        assert dashboard_app.app.config["MOCK_MODE"] is True
        assert dashboard_app.app.config["SERIAL_PORT"] is None

    def test_port_and_mock_together_fails_fast(self):
        with pytest.raises(SystemExit) as exc_info:
            dashboard_app.parse_args(["--port", "/dev/ttyUSB0", "--mock"])
        assert exc_info.value.code != 0

    def test_no_mode_flag_fails_fast(self):
        with pytest.raises(SystemExit) as exc_info:
            dashboard_app.parse_args([])
        assert exc_info.value.code != 0

    def test_cli_subprocess_both_flags_returns_nonzero_and_message(self):
        script_path = Path(__file__).resolve().parent / "app.py"
        result = subprocess.run(
            [sys.executable, str(script_path), "--port", "/dev/ttyUSB0", "--mock"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        assert "not allowed with argument" in result.stderr


class TestInitialTemplate:
    def test_initial_html_has_neutral_connecting_state_and_placeholders(self):
        client = dashboard_app.app.test_client()
        resp = client.get("/")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert 'id="conn-badge" data-state="CONNECTING">CONNECTING...</div>' in html
        assert 'id="status-val">WAITING FOR TELEMETRY...</div>' in html
        assert 'id="ph-val">--</span>' in html
        assert 'id="tds-val">--</span>' in html
        assert 'id="turb-val">--</span>' in html
        assert 'id="temp-val">--</span>' in html
        assert "LIVE STREAM ACTIVE" not in html

    def test_client_script_handles_unsafe_ph_and_sse_events(self):
        client = dashboard_app.app.test_client()
        html = client.get("/").get_data(as_text=True)

        assert "UNSAFE_PH" in html
        assert "evtSource.onopen" in html
        assert "evtSource.onerror" in html
        assert "addEventListener('status'" in html
        assert "addEventListener('error'" in html
        assert "STALE_TIMEOUT_MS = 5000" in html


class TestDashboardAccessibility:
    def test_semantic_landmarks_and_heading_hierarchy(self):
        client = dashboard_app.app.test_client()
        html = client.get("/").get_data(as_text=True)

        assert '<header class="header">' in html
        assert "</header>" in html
        assert "<main>" in html
        assert "</main>" in html
        assert '<footer class="footer">' in html
        assert "</footer>" in html
        assert '<h1 class="logo">AQUACHECK</h1>' in html
        assert (
            '<h2 class="status-title">Sri Lanka Standard SLS 614 &amp; WHO Classification</h2>'
            in html
        )
        assert html.count('<h2 class="card-title">') == 4

    def test_aria_live_regions_and_transition_gating(self):
        client = dashboard_app.app.test_client()
        html = client.get("/").get_data(as_text=True)

        assert 'role="status" aria-atomic="true" id="conn-badge"' in html
        assert 'id="status-live-region" class="sr-only" role="status" aria-atomic="true"' in html
        assert 'id="alert-live-region" class="sr-only" role="alert" aria-atomic="true"' in html
        assert "let lastStatus = null;" in html
        assert "if (status === lastStatus)" in html
        assert "UNSAFE_TURBIDITY" in html
        assert "HAZARDOUS_TDS" in html

    def test_contrast_focus_visible_and_reduced_motion_rules(self):
        client = dashboard_app.app.test_client()
        html = client.get("/").get_data(as_text=True)

        assert "--accent-teal: #2DD4BF;" in html
        assert "#0D9488" not in html
        assert ":focus-visible" in html
        assert "2px solid var(--accent-blue)" in html
        assert "@media (prefers-reduced-motion: reduce)" in html

    def test_stream_pause_control_and_guards(self):
        client = dashboard_app.app.test_client()
        html = client.get("/").get_data(as_text=True)

        assert (
            '<button type="button" id="stream-toggle" class="stream-toggle" '
            'aria-pressed="false">Pause live stream</button>'
        ) in html
        assert "Resume live stream" in html
        assert "STREAM PAUSED" in html
        assert "let isPaused = false;" in html
        assert "if (isPaused || evtSource !== currentSource)" in html


class TestMockStream:
    def test_mock_stream_includes_mode_timestamp_and_sample_name(self):
        gen = dashboard_app.generate_mock_stream()
        frame = next(gen)
        event_name, payload = _parse_sse_chunk(frame)

        assert event_name == "message"
        assert payload["mode"] == "mock"
        assert payload["timestamp"].endswith("Z")
        assert payload["sample_name"] == dashboard_app.SAMPLE_PROFILES[0]["name"]
        assert payload["status"] == dashboard_app.SAMPLE_PROFILES[0]["status"]
        for field in ("temp", "ph", "turb", "tds"):
            assert isinstance(payload[field], (int, float))


class TestSerialStream:
    def test_missing_serial_port_emits_status_then_error(self):
        with patch(
            "serial.Serial", side_effect=serial.SerialException("No such file or directory")
        ):
            frames = list(dashboard_app.generate_serial_stream("/dev/nonexistent_tty"))

        assert len(frames) == 2
        ev0, data0 = _parse_sse_chunk(frames[0])
        ev1, data1 = _parse_sse_chunk(frames[1])

        assert ev0 == "status"
        assert data0["state"] == "CONNECTING"
        assert data0["mode"] == "live"
        assert data0["port"] == "/dev/nonexistent_tty"

        assert ev1 == "error"
        assert data1["state"] == "DISCONNECTED"
        assert "/dev/nonexistent_tty" in data1["message"]
        assert "recovery" in data1 and data1["recovery"]

    def test_serial_read_success_and_midstream_disconnect(self):
        fake_ser = MagicMock()
        fake_ser.readline.side_effect = [
            b"[AquaCheck] Booting...\n",
            b'{"temp":25.2,"ph":5.80,"turb":1.1,"tds":210,"status":"UNSAFE_PH"}\n',
            OSError("Device disconnected"),
        ]

        with (
            patch("serial.Serial", return_value=fake_ser),
            patch("app.time.sleep", return_value=None),
        ):
            frames = list(dashboard_app.generate_serial_stream("/dev/ttyUSB0"))

        assert len(frames) == 4
        ev0, data0 = _parse_sse_chunk(frames[0])
        ev1, data1 = _parse_sse_chunk(frames[1])
        ev2, data2 = _parse_sse_chunk(frames[2])
        ev3, data3 = _parse_sse_chunk(frames[3])

        assert ev0 == "status" and data0["state"] == "CONNECTING"
        assert ev1 == "status" and data1["state"] == "CONNECTED"
        assert ev2 == "message"
        assert data2["mode"] == "live"
        assert data2["timestamp"].endswith("Z")
        assert data2["status"] == "UNSAFE_PH"
        assert data2["ph"] == 5.8

        assert ev3 == "error"
        assert data3["state"] == "DISCONNECTED"
        assert "Device disconnected" in data3["message"]
        fake_ser.close.assert_called_once()

    def test_stream_route_uses_serial_when_mock_mode_false(self):
        dashboard_app.app.config["MOCK_MODE"] = False
        dashboard_app.app.config["SERIAL_PORT"] = "/dev/nonexistent_tty"
        client = dashboard_app.app.test_client()

        with patch("serial.Serial", side_effect=serial.SerialException("Port busy")):
            resp = client.get("/stream")
            assert resp.status_code == 200
            assert resp.mimetype == "text/event-stream"
            body = resp.get_data(as_text=True)

        assert "event: status" in body
        assert "event: error" in body
        assert "Port busy" in body
