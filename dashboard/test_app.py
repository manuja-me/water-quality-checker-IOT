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

    def test_metric_cards_use_plain_language_ranges_and_status_badges(self):
        client = dashboard_app.app.test_client()
        html = client.get("/").get_data(as_text=True)

        # Plain-language safe ranges present on all four cards
        assert "Safe: 6.5 - 8.5 pH" in html
        assert "Safe: &lt;= 500 ppm | Permissible: &lt;= 1000 ppm" in html
        assert "Safe: &lt;= 2.0 NTU | Permissible: &lt;= 5.0 NTU" in html
        assert "Reference temperature for sensor calibration" in html

        # Hardware jargon removed
        for jargon in (
            "Compensated Nernstian slope",
            "25°C Normalized Conductivity",
            "Optical TS-300B IR Scattering",
            "DS18B20 1-Wire Digital Sensor",
        ):
            assert jargon not in html

        # Per-metric status badge elements present
        for badge_id in ("ph-badge", "tds-badge", "turb-badge", "temp-badge"):
            assert f'id="{badge_id}"' in html

    def test_benchmark_bar_lists_safe_permissible_and_unsafe_limits(self):
        client = dashboard_app.app.test_client()
        html = client.get("/").get_data(as_text=True)

        assert "Safe 6.5 - 8.5 | Unsafe &lt; 6.5 or &gt; 8.5" in html
        assert "Permissible &gt; 500 ppm | Hazardous &gt; 1000 ppm" in html
        assert "Permissible &gt; 2.0 NTU | Unsafe &gt; 5.0 NTU" in html


class TestThresholdsAndMockProfiles:
    def test_thresholds_match_firmware_evaluate_water_safety(self):
        thresholds = dashboard_app.SLS614_THRESHOLDS
        assert thresholds["ph"] == {"safe_min": 6.5, "safe_max": 8.5}
        assert thresholds["tds"] == {"safe_max": 500.0, "permissible_max": 1000.0}
        assert thresholds["turb"] == {"safe_max": 2.0, "permissible_max": 5.0}

    def test_mock_profiles_cover_all_five_firmware_verdicts(self):
        expected = {"SAFE", "PERMISSIBLE", "UNSAFE_TURBIDITY", "UNSAFE_PH", "HAZARDOUS_TDS"}
        actual = {profile["status"] for profile in dashboard_app.SAMPLE_PROFILES}
        assert actual == expected

    def test_mock_stream_cycles_through_all_five_verdicts(self):
        seen_statuses = set()
        total_steps = len(dashboard_app.SAMPLE_PROFILES) * 8
        with patch("app.time.sleep", return_value=None):
            gen = dashboard_app.generate_mock_stream()
            for _ in range(total_steps):
                _, payload = _parse_sse_chunk(next(gen))
                seen_statuses.add(payload["status"])

        assert seen_statuses == {
            "SAFE",
            "PERMISSIBLE",
            "UNSAFE_TURBIDITY",
            "UNSAFE_PH",
            "HAZARDOUS_TDS",
        }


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
