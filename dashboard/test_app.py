"""Unit and integration tests for AquaCheck dashboard CLI, SSE streams, and initial HTML."""

import json
import os
import pty
import queue
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

import app as dashboard_app
import pytest
import serial


@pytest.fixture(autouse=True)
def _reset_dashboard_state():
    yield
    dashboard_app.broadcaster.stop()
    dashboard_app.shutdown_serial_broadcaster()
    dashboard_app.app.config["MOCK_MODE"] = False
    dashboard_app.app.config["SERIAL_PORT"] = None
    dashboard_app.app.config["MAX_SSE_CLIENTS"] = dashboard_app.MAX_SSE_CLIENTS
    dashboard_app.app.config["AUTH_TOKEN"] = None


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


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_server(port, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Server did not start listening on 127.0.0.1:{port} within {timeout}s")


def _read_first_telemetry_event(resp, max_lines=20):
    """Read SSE lines from an open urllib response until a data-only telemetry payload arrives."""
    current_event = "message"
    for _ in range(max_lines):
        raw = resp.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="ignore").strip()
        if not line:
            current_event = "message"
            continue
        if line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and current_event == "message":
            return json.loads(line.split(":", 1)[1].strip())
    raise AssertionError("Did not receive a telemetry data event from SSE stream")


class TestHostBindingAndAuth:
    def test_cli_defaults_to_loopback_host_and_port_5000(self):
        args = dashboard_app.parse_args(["--mock"])
        assert args.host == "127.0.0.1"
        assert args.http_port == 5000
        assert args.token is None
        assert args.max_clients == dashboard_app.MAX_SSE_CLIENTS

    def test_is_loopback_host_helper(self):
        assert dashboard_app.is_loopback_host("127.0.0.1") is True
        assert dashboard_app.is_loopback_host("127.0.0.42") is True
        assert dashboard_app.is_loopback_host("localhost") is True
        assert dashboard_app.is_loopback_host("::1") is True
        assert dashboard_app.is_loopback_host("0.0.0.0") is False
        assert dashboard_app.is_loopback_host("192.168.1.10") is False
        assert dashboard_app.is_loopback_host("::") is False

    def test_non_loopback_host_without_token_fails_fast(self, monkeypatch):
        monkeypatch.delenv(dashboard_app.AUTH_TOKEN_ENV_VAR, raising=False)
        args = dashboard_app.parse_args(["--mock", "--host", "0.0.0.0"])
        with pytest.raises(ValueError, match="requires a shared bearer token"):
            dashboard_app.configure_app(args)

    def test_non_loopback_host_with_token_warns_and_sets_auth(self, capsys):
        args = dashboard_app.parse_args(
            ["--mock", "--host", "0.0.0.0", "--token", "super-secret-token"]
        )
        dashboard_app.configure_app(args)
        captured = capsys.readouterr()
        assert "WARNING: Binding to non-loopback host 0.0.0.0:5000" in captured.err
        assert dashboard_app.app.config["AUTH_TOKEN"] == "super-secret-token"

    def test_non_loopback_host_reads_env_token(self, monkeypatch):
        monkeypatch.setenv(dashboard_app.AUTH_TOKEN_ENV_VAR, "env-secret-token")
        args = dashboard_app.parse_args(["--mock", "--host", "0.0.0.0"])
        dashboard_app.configure_app(args)
        assert dashboard_app.app.config["AUTH_TOKEN"] == "env-secret-token"

    def test_bearer_token_auth_enforced_on_index_and_stream(self):
        dashboard_app.app.config["MOCK_MODE"] = True
        dashboard_app.app.config["AUTH_TOKEN"] = "top-secret"
        client = dashboard_app.app.test_client()

        resp_index = client.get("/")
        assert resp_index.status_code == 401
        assert resp_index.headers.get("WWW-Authenticate") == "Bearer"

        resp_stream = client.get("/stream")
        assert resp_stream.status_code == 401

        resp_wrong = client.get("/", headers={"Authorization": "Bearer wrong"})
        assert resp_wrong.status_code == 401

        resp_header_ok = client.get("/", headers={"Authorization": "Bearer top-secret"})
        assert resp_header_ok.status_code == 200

        resp_query_ok = client.get("/?token=top-secret")
        assert resp_query_ok.status_code == 200

    def test_subprocess_binds_loopback_not_wildcard(self):
        free_port = _find_free_port()
        script_path = Path(__file__).resolve().parent / "app.py"
        proc = subprocess.Popen(
            [sys.executable, str(script_path), "--mock", "--http-port", str(free_port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            _wait_for_server(free_port)
            hex_port = f"{free_port:04X}"
            tcp_table = Path("/proc/net/tcp").read_text(encoding="utf-8")
            assert f"00000000:{hex_port}" not in tcp_table
            assert f"0100007F:{hex_port}" in tcp_table
        finally:
            proc.terminate()
            proc.wait(timeout=5)


class TestSecurityHeaders:
    def test_security_headers_present_on_index_and_stream(self):
        dashboard_app.app.config["MOCK_MODE"] = False
        dashboard_app.app.config["SERIAL_PORT"] = None
        client = dashboard_app.app.test_client()

        for path in ("/", "/stream"):
            resp = client.get(path)
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert resp.headers.get("X-Frame-Options") == "DENY"
            csp = resp.headers.get("Content-Security-Policy", "")
            assert "default-src 'self'" in csp
            assert "script-src 'self' 'unsafe-inline'" in csp
            assert "style-src 'self' 'unsafe-inline'" in csp
            assert "connect-src 'self'" in csp
            assert "frame-ancestors 'none'" in csp


class TestSharedBroadcasterAndClientCap:
    def test_slow_client_drops_oldest_frame_without_blocking(self):
        sub_queue = queue.Queue(maxsize=2)
        dashboard_app.TelemetryBroadcaster._enqueue_drop_oldest(sub_queue, "frame-1")
        dashboard_app.TelemetryBroadcaster._enqueue_drop_oldest(sub_queue, "frame-2")
        dashboard_app.TelemetryBroadcaster._enqueue_drop_oldest(sub_queue, "frame-3")

        assert sub_queue.qsize() == 2
        assert sub_queue.get_nowait() == "frame-2"
        assert sub_queue.get_nowait() == "frame-3"

    def test_concurrent_sse_clients_capped_with_503_and_slot_reclaimed(self):
        free_port = _find_free_port()
        script_path = Path(__file__).resolve().parent / "app.py"
        max_clients = 3
        proc = subprocess.Popen(
            [
                sys.executable,
                str(script_path),
                "--mock",
                "--http-port",
                str(free_port),
                "--max-clients",
                str(max_clients),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        open_responses = []
        try:
            _wait_for_server(free_port)
            url = f"http://127.0.0.1:{free_port}/stream"

            for _ in range(max_clients):
                resp = urllib.request.urlopen(url, timeout=5)
                assert resp.status == 200
                open_responses.append(resp)

            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(url, timeout=5)
            assert exc_info.value.code == 503

            # Close one client and trigger next frame write so server reclaims the slot
            open_responses.pop().close()
            reclaimed = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    resp = urllib.request.urlopen(url, timeout=5)
                    assert resp.status == 200
                    open_responses.append(resp)
                    reclaimed = True
                    break
                except urllib.error.HTTPError as err:
                    assert err.code == 503
                    time.sleep(0.2)
            assert reclaimed, "Expected closed SSE client slot to be reclaimed"
        finally:
            for resp in open_responses:
                try:
                    resp.close()
                except Exception:
                    pass
            proc.terminate()
            proc.wait(timeout=5)

    def test_shared_serial_broadcaster_fans_out_to_multiple_clients_over_pty(self):
        master_fd, slave_fd = pty.openpty()
        slave_name = os.ttyname(slave_fd)
        free_port = _find_free_port()
        script_path = Path(__file__).resolve().parent / "app.py"
        stop_writer = threading.Event()

        def pty_writer():
            line = b'{"temp":25.4,"ph":7.12,"turb":1.2,"tds":180,"status":"SAFE"}\n'
            while not stop_writer.is_set():
                try:
                    os.write(master_fd, line)
                except OSError:
                    break
                stop_writer.wait(0.15)

        writer_thread = threading.Thread(target=pty_writer, daemon=True)
        writer_thread.start()

        proc = subprocess.Popen(
            [
                sys.executable,
                str(script_path),
                "--port",
                slave_name,
                "--http-port",
                str(free_port),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        resp1 = None
        resp2 = None
        try:
            _wait_for_server(free_port)
            url = f"http://127.0.0.1:{free_port}/stream"
            resp1 = urllib.request.urlopen(url, timeout=5)
            resp2 = urllib.request.urlopen(url, timeout=5)

            assert resp1.status == 200
            assert resp2.status == 200

            payload1 = _read_first_telemetry_event(resp1)
            payload2 = _read_first_telemetry_event(resp2)

            for payload in (payload1, payload2):
                assert payload["mode"] == "live"
                assert payload["status"] == "SAFE"
                assert payload["ph"] == 7.12
                assert payload["tds"] == 180
        finally:
            stop_writer.set()
            for resp in (resp1, resp2):
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
            proc.terminate()
            proc.wait(timeout=5)
            writer_thread.join(timeout=2)
            os.close(master_fd)
            os.close(slave_fd)


class TestSharedSerialBroadcaster:
    def test_ten_concurrent_stream_clients_open_serial_once_and_receive_identical_payloads(self):
        num_clients = 10
        num_frames = 5
        open_count = 0
        parse_count = 0
        orig_loads = json.loads
        count_lock = threading.Lock()
        all_connected = threading.Event()
        ready_to_emit = threading.Event()
        connected_clients = 0

        frames_to_send = [
            f'{{"temp":25.{i},"ph":7.1{i},"turb":1.{i},"tds":{180 + i},"status":"SAFE"}}\n'.encode()
            for i in range(num_frames)
        ]

        def fake_serial_factory(*args, **kwargs):
            nonlocal open_count
            with count_lock:
                open_count += 1
            ser = MagicMock()
            idx = 0

            def fake_readline():
                nonlocal idx
                ready_to_emit.wait(timeout=5.0)
                if idx < num_frames:
                    line = frames_to_send[idx]
                    idx += 1
                    return line
                raise serial.SerialException("End of stream")

            ser.readline.side_effect = fake_readline
            return ser

        def counting_loads(raw, *args, **kwargs):
            nonlocal parse_count
            with count_lock:
                parse_count += 1
            return orig_loads(raw, *args, **kwargs)

        dashboard_app.app.config["MOCK_MODE"] = False
        dashboard_app.app.config["SERIAL_PORT"] = "/dev/ttyUSB0"

        results = []
        errors = []

        def client_worker():
            nonlocal connected_clients
            try:
                client = dashboard_app.app.test_client()
                resp = client.get("/stream", buffered=False)
                assert resp.status_code == 200
                assert resp.mimetype == "text/event-stream"

                client_payloads = []
                for raw_chunk in resp.response:
                    chunk = raw_chunk.decode("utf-8") if isinstance(raw_chunk, bytes) else raw_chunk
                    ev_name = "message"
                    data_lines = []
                    for line in chunk.strip().splitlines():
                        if line.startswith("event:"):
                            ev_name = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line.split(":", 1)[1].strip())
                    payload = orig_loads("\n".join(data_lines))
                    if ev_name == "status" and payload.get("state") == "CONNECTED":
                        with count_lock:
                            connected_clients += 1
                            if connected_clients == num_clients:
                                all_connected.set()
                    elif ev_name == "message":
                        client_payloads.append(payload)
                resp.close()
                with count_lock:
                    results.append(client_payloads)
            except Exception as exc:
                with count_lock:
                    errors.append(exc)

        with (
            patch("serial.Serial", side_effect=fake_serial_factory),
            patch("app.json.loads", side_effect=counting_loads),
        ):
            threads = [threading.Thread(target=client_worker) for _ in range(num_clients)]
            for t in threads:
                t.start()
            assert all_connected.wait(timeout=5.0), (
                f"Only {connected_clients}/{num_clients} connected"
            )
            ready_to_emit.set()
            for t in threads:
                t.join(timeout=5.0)
                assert not t.is_alive()

        assert not errors
        assert open_count == 1
        assert parse_count == num_frames
        assert len(results) == num_clients
        assert all(len(r) == num_frames for r in results)
        assert all(r == results[0] for r in results)

    def test_closing_all_clients_unregisters_subscribers_and_reconnect_reuses_reader(self):
        open_count = 0
        line_queue = queue.Queue()

        def fake_serial_factory(*args, **kwargs):
            nonlocal open_count
            open_count += 1
            ser = MagicMock()

            def fake_readline():
                try:
                    return line_queue.get(timeout=0.05)
                except queue.Empty:
                    return b""

            ser.readline.side_effect = fake_readline
            return ser

        with patch("serial.Serial", side_effect=fake_serial_factory):
            gens = [dashboard_app.generate_serial_stream("/dev/ttyUSB0") for _ in range(3)]
            for gen in gens:
                # Consume initial status frame(s) until CONNECTED
                while True:
                    ev_name, payload = _parse_sse_chunk(next(gen))
                    if ev_name == "status" and payload.get("state") == "CONNECTED":
                        break

            broadcaster = dashboard_app.get_serial_broadcaster("/dev/ttyUSB0")
            assert broadcaster.subscriber_count == 3
            assert open_count == 1

            for gen in gens:
                gen.close()

            assert broadcaster.subscriber_count == 0
            assert not broadcaster.is_stopped()

            # Reconnect a fresh client and verify it reuses the same serial handle
            reconnected = dashboard_app.generate_serial_stream("/dev/ttyUSB0")
            ev_name, payload = _parse_sse_chunk(next(reconnected))
            assert ev_name == "status" and payload["state"] == "CONNECTED"
            assert broadcaster.subscriber_count == 1
            assert open_count == 1

            line_queue.put(b'{"temp":25.0,"ph":7.12,"turb":0.8,"tds":150,"status":"SAFE"}\n')
            ev_name, payload = _parse_sse_chunk(next(reconnected))
            assert ev_name == "message"
            assert payload["ph"] == 7.12
            assert payload["mode"] == "live"

            reconnected.close()
            assert broadcaster.subscriber_count == 0

    def test_shutdown_closes_serial_handle_cleanly(self):
        fake_ser = MagicMock()
        read_entered = threading.Event()

        def fake_readline():
            read_entered.set()
            return b""

        fake_ser.readline.side_effect = fake_readline

        with patch("serial.Serial", return_value=fake_ser):
            gen = dashboard_app.generate_serial_stream("/dev/ttyUSB0")
            while True:
                ev_name, payload = _parse_sse_chunk(next(gen))
                if ev_name == "status" and payload.get("state") == "CONNECTED":
                    break

            assert read_entered.wait(timeout=2.0)
            broadcaster = dashboard_app.get_serial_broadcaster("/dev/ttyUSB0")

            dashboard_app.shutdown_serial_broadcaster()

            fake_ser.close.assert_called_once()
            assert broadcaster.is_stopped()
            # Generator terminates cleanly on shutdown sentinel
            remaining = list(gen)
            assert remaining == []
            assert broadcaster.subscriber_count == 0

    def test_serial_exception_on_readline_closes_serial_and_notifies_clients(self):
        fake_ser = MagicMock()
        trigger_error = threading.Event()

        def fake_readline():
            if trigger_error.wait(timeout=0.05):
                raise serial.SerialException("USB cable unplugged")
            return b""

        fake_ser.readline.side_effect = fake_readline

        with patch("serial.Serial", return_value=fake_ser):
            gen1 = dashboard_app.generate_serial_stream("/dev/ttyUSB0")
            gen2 = dashboard_app.generate_serial_stream("/dev/ttyUSB0")
            for gen in (gen1, gen2):
                while True:
                    ev_name, payload = _parse_sse_chunk(next(gen))
                    if ev_name == "status" and payload.get("state") == "CONNECTED":
                        break

            broadcaster = dashboard_app.get_serial_broadcaster("/dev/ttyUSB0")
            trigger_error.set()

            rem1 = list(gen1)
            rem2 = list(gen2)

            assert len(rem1) == 1
            assert len(rem2) == 1
            ev1, data1 = _parse_sse_chunk(rem1[0])
            ev2, data2 = _parse_sse_chunk(rem2[0])
            assert ev1 == "error" and data1["state"] == "DISCONNECTED"
            assert ev2 == "error" and data2["state"] == "DISCONNECTED"
            assert "USB cable unplugged" in data1["message"]
            fake_ser.close.assert_called_once()
            assert broadcaster.subscriber_count == 0

    def test_slow_consumer_evicts_oldest_frames_without_blocking_fast_consumer(self):
        line_queue = queue.Queue()
        fake_ser = MagicMock()

        def fake_readline():
            try:
                return line_queue.get(timeout=0.05)
            except queue.Empty:
                return b""

        fake_ser.readline.side_effect = fake_readline

        with patch("serial.Serial", return_value=fake_ser):
            broadcaster = dashboard_app.SerialBroadcaster(
                "/dev/ttyUSB0", read_timeout=0.05, queue_maxsize=4
            )
            fast_q, fast_init = broadcaster.subscribe()
            slow_q, slow_init = broadcaster.subscribe()

            # Wait until both subscribers have observed CONNECTED (via initial_frames or queue)
            for q, init_frames in ((fast_q, fast_init), (slow_q, slow_init)):
                connected = any(
                    _parse_sse_chunk(f)[0] == "status"
                    and _parse_sse_chunk(f)[1].get("state") == "CONNECTED"
                    for f in init_frames
                )
                while not connected:
                    frame = q.get(timeout=2.0)
                    ev_name, payload = _parse_sse_chunk(frame)
                    if ev_name == "status" and payload.get("state") == "CONNECTED":
                        connected = True

            # Emit 10 frames while fast consumer reads immediately and slow consumer stalls
            fast_tds = []
            for idx in range(10):
                line_queue.put(
                    f'{{"temp":25.0,"ph":7.0,"turb":1.0,"tds":{100 + idx},"status":"SAFE"}}\n'.encode()
                )
                frame = fast_q.get(timeout=2.0)
                ev_name, payload = _parse_sse_chunk(frame)
                assert ev_name == "message"
                fast_tds.append(payload["tds"])

            assert fast_tds == [100 + idx for idx in range(10)]
            assert slow_q.qsize() == 4

            # Once slow consumer resumes, it gets the 4 newest frames (106..109)
            slow_tds = []
            while not slow_q.empty():
                ev_name, payload = _parse_sse_chunk(slow_q.get_nowait())
                assert ev_name == "message"
                slow_tds.append(payload["tds"])
            assert slow_tds == [106, 107, 108, 109]

            broadcaster.unsubscribe(fast_q)
            broadcaster.unsubscribe(slow_q)
            broadcaster.stop()

    def test_lock_not_held_during_serial_open_or_readline(self):
        lock_free_on_open = False
        lock_free_on_readline = False
        broadcaster = dashboard_app.SerialBroadcaster("/dev/ttyUSB0", read_timeout=0.05)

        def fake_serial_factory(*args, **kwargs):
            nonlocal lock_free_on_open
            acquired = broadcaster._lock.acquire(blocking=False)
            if acquired:
                lock_free_on_open = True
                broadcaster._lock.release()
            ser = MagicMock()

            def fake_readline():
                nonlocal lock_free_on_readline
                acquired_rl = broadcaster._lock.acquire(blocking=False)
                if acquired_rl:
                    lock_free_on_readline = True
                    broadcaster._lock.release()
                raise serial.SerialException("done")

            ser.readline.side_effect = fake_readline
            return ser

        with patch("serial.Serial", side_effect=fake_serial_factory):
            sub_q, _ = broadcaster.subscribe()
            while sub_q.get(timeout=2.0) is not None:
                pass
            broadcaster.unsubscribe(sub_q)
            broadcaster.stop()

        assert lock_free_on_open is True
        assert lock_free_on_readline is True

    def test_reader_loop_does_not_call_time_sleep(self):
        fake_ser = MagicMock()
        fake_ser.readline.side_effect = [
            b'{"temp":25.0,"ph":7.2,"turb":1.0,"tds":200,"status":"SAFE"}\n',
            serial.SerialException("done"),
        ]

        with (
            patch("serial.Serial", return_value=fake_ser),
            patch("app.time.sleep") as mock_sleep,
        ):
            frames = list(dashboard_app.generate_serial_stream("/dev/ttyUSB0"))

        assert len(frames) == 4
        mock_sleep.assert_not_called()
