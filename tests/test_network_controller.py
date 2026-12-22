import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication

from speedview.controllers.network_controller import NetworkController, SpeedTestCancelledError
from speedview.ui.resources.svg_templates import MAIN_SVG_TEMPLATE
from speedview.utils.svg_utils import update_svg_ping


class TestNetworkController(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_latency_method_is_honest_tcp_connect(self):
        nc = NetworkController()
        self.assertEqual(nc.latency_method, "TCP Connect (Port 53)")
        self.assertIn("TCP LAT", MAIN_SVG_TEMPLATE)
        self.assertNotIn(">PING<", MAIN_SVG_TEMPLATE)
        rendered = update_svg_ping(MAIN_SVG_TEMPLATE, 19)
        self.assertIn("19 ms", rendered)
        nc.stop()

    def test_connection_worker_resets_updating_flag_in_finally_on_exception(self):
        nc = NetworkController()
        with patch.object(nc, "_measure_tcp_connect_latency", side_effect=RuntimeError("boom")):
            nc.updating = True
            nc._check_connection_thread()
        self.assertFalse(nc.updating)
        nc.stop()

    def test_tcp_port53_blocked_reports_disconnected_none_latency(self):
        nc = NetworkController()
        with patch("speedview.controllers.network_controller.socket.create_connection", side_effect=TimeoutError("blocked")):
            status, latency = nc._measure_tcp_connect_latency()
        self.assertEqual(status, "Disconnected")
        self.assertIsNone(latency)
        nc.stop()

    def test_explicit_missing_interface_reports_unavailable_no_fallback(self):
        nc = NetworkController(selected_interface="missing_nic0")
        fake_stats = {"eth0": SimpleNamespace(isup=True, flags="", speed=1000)}
        fake_addrs = {"eth0": []}
        with patch("speedview.controllers.network_controller.psutil.net_if_stats", return_value=fake_stats), \
             patch("speedview.controllers.network_controller.psutil.net_if_addrs", return_value=fake_addrs):
            details = nc.get_interface_details("missing_nic0", connected=True)
        self.assertFalse(details["available"])
        self.assertEqual(details["connection_type"], "Adapter Unavailable")
        self.assertEqual(details["signal_strength"], 0)
        nc.stop()

    def test_route_aware_interface_selection(self):
        nc = NetworkController()
        fake_stats = {
            "lo": SimpleNamespace(isup=True, flags="loopback", speed=0),
            "eth0": SimpleNamespace(isup=True, flags="up,running", speed=1000),
            "eth1": SimpleNamespace(isup=True, flags="up,running", speed=1000),
        }
        fake_addrs = {
            "eth0": [SimpleNamespace(family=socket.AF_INET, address="192.168.1.10")],
            "eth1": [SimpleNamespace(family=socket.AF_INET, address="10.0.0.5")],
        }
        with patch("speedview.controllers.network_controller.psutil.net_if_stats", return_value=fake_stats), \
             patch("speedview.controllers.network_controller.psutil.net_if_addrs", return_value=fake_addrs), \
             patch("speedview.controllers.network_controller.platform.system", return_value="Linux"), \
             patch.object(nc, "_detect_default_route_interface_linux", return_value="eth1"):
            iface, _, _ = nc._resolve_interface(None)
        self.assertEqual(iface, "eth1")
        nc.stop()

    def test_measure_file_speed_success_and_upload_partial_failure(self):
        payload = b"A" * (512 * 1024)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/upload_fail":
                    self.send_response(500)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            nc = NetworkController()
            events = []
            dl, ul = nc.measure_file_speed(
                download_urls=[f"http://127.0.0.1:{port}/test.bin"],
                upload_urls=[f"http://127.0.0.1:{port}/upload_ok"],
                upload_size_bytes=256 * 1024,
                progress_callback=lambda s, d, u: events.append((s, d, u)),
            )
            self.assertGreater(dl, 0.0)
            self.assertGreater(ul, 0.0)
            self.assertEqual(nc.last_test_status, "complete")

            # Now test upload failure: must mark status as partial, NOT complete
            partial_events = []
            dl2, ul2 = nc.measure_file_speed(
                download_urls=[f"http://127.0.0.1:{port}/test.bin"],
                upload_urls=[f"http://127.0.0.1:{port}/upload_fail"],
                upload_size_bytes=256 * 1024,
                progress_callback=lambda s, d, u: partial_events.append((s, d, u)),
            )
            self.assertGreater(dl2, 0.0)
            self.assertEqual(ul2, 0.0)
            self.assertEqual(nc.last_test_status, "partial")
            self.assertIsNotNone(nc.last_upload_error)
            self.assertTrue(any("Upload Failed" in s for s, _, _ in partial_events))

            # Thread runner must emit speed_test_partial rather than speed_test_complete
            complete_calls = []
            partial_calls = []
            nc.speed_test_complete.connect(lambda d, u: complete_calls.append((d, u)))
            nc.speed_test_partial.connect(lambda d, u, w: partial_calls.append((d, u, w)))
            with patch.object(
                nc,
                "measure_file_speed",
                side_effect=lambda progress_callback=None: (
                    setattr(nc, "last_test_status", "partial"),
                    setattr(nc, "last_upload_error", "500 Server Error"),
                    (25.0, 0.0),
                )[-1],
            ):
                nc.testing = True
                nc._speed_test_thread()
            self.assertEqual(complete_calls, [])
            self.assertEqual(len(partial_calls), 1)
            self.assertIn("Upload failed", partial_calls[0][2])

            # Test cancellation
            nc.cancel_speed_test()
            with self.assertRaises(SpeedTestCancelledError):
                nc.measure_file_speed(
                    download_urls=[f"http://127.0.0.1:{port}/test.bin"],
                    upload_urls=[f"http://127.0.0.1:{port}/upload_ok"],
                )
            nc.stop()
        finally:
            server.shutdown()
            server.server_close()


    def test_interface_band_helpers_cover_boundaries_and_invalid_values(self):
        from speedview.controllers.network_controller import NetworkController

        self.assertEqual(NetworkController._freq_to_band(2412), "2.4GHz")
        self.assertEqual(NetworkController._freq_to_band(5180), "5GHz")
        self.assertEqual(NetworkController._freq_to_band(6100), "6GHz")
        self.assertIsNone(NetworkController._freq_to_band(0))
        self.assertIsNone(NetworkController._freq_to_band("invalid"))
        self.assertEqual(NetworkController._channel_to_band(6), "2.4GHz")
        self.assertEqual(NetworkController._channel_to_band(36), "5GHz")
        self.assertEqual(NetworkController._channel_to_band(200), "6GHz")
        self.assertIsNone(NetworkController._channel_to_band(20))
        self.assertIsNone(NetworkController._channel_to_band("invalid"))

    def test_linux_default_route_uses_lowest_metric_and_handles_bad_route_file(self):
        from io import StringIO

        stats = {
            "eth0": SimpleNamespace(isup=True),
            "eth1": SimpleNamespace(isup=True),
            "down0": SimpleNamespace(isup=False),
        }
        route_table = (
            "Iface Destination Gateway Flags RefCnt Use Metric Mask\n"
            "eth0 00000000 00000000 0003 0 0 200 00000000\n"
            "eth1 00000000 00000000 0003 0 0 50 00000000\n"
            "down0 00000000 00000000 0003 0 0 1 00000000\n"
            "broken row\n"
        )
        with patch("builtins.open", return_value=StringIO(route_table)):
            self.assertEqual(NetworkController._detect_default_route_interface_linux(stats), "eth1")
        with patch("builtins.open", side_effect=OSError("unavailable")):
            self.assertIsNone(NetworkController._detect_default_route_interface_linux(stats))

    def test_interface_resolution_handles_psutil_failure_and_fallback_candidates(self):
        nc = NetworkController()
        with patch("speedview.controllers.network_controller.psutil.net_if_stats", side_effect=RuntimeError("denied")):
            self.assertEqual(nc._resolve_interface(), (None, None, []))

        stats = {
            "lo": SimpleNamespace(isup=True, flags="loopback", speed=0),
            "z-down": SimpleNamespace(isup=False, flags="", speed=0),
            "eth9": SimpleNamespace(isup=True, flags="up", speed=100),
            "eth2": SimpleNamespace(isup=True, flags="up", speed=100),
        }
        addrs = {
            "lo": [SimpleNamespace(family=socket.AF_INET, address="127.0.0.1")],
            "eth9": [],
            "eth2": [SimpleNamespace(family=socket.AF_INET6, address="2001:db8::2/64")],
        }
        with patch("speedview.controllers.network_controller.psutil.net_if_stats", return_value=stats), \
             patch("speedview.controllers.network_controller.psutil.net_if_addrs", return_value=addrs), \
             patch("speedview.controllers.network_controller.platform.system", return_value="Windows"), \
             patch.object(nc, "_detect_egress_interface_by_socket", return_value=None):
            iface, stat, addresses = nc._resolve_interface()
        self.assertEqual(iface, "eth2")
        self.assertIs(stat, stats["eth2"])
        self.assertEqual(addresses, addrs["eth2"])
        nc.stop()

    def test_interface_details_formats_ipv4_ipv6_and_connection_types(self):
        nc = NetworkController()
        stat = SimpleNamespace(isup=True, flags="up", speed=1000)
        addresses = [
            SimpleNamespace(family=socket.AF_INET, address="192.0.2.10"),
            SimpleNamespace(family=socket.AF_INET6, address="2001:db8::10%eth0"),
        ]
        with patch.object(nc, "_resolve_interface", return_value=("eth0", stat, addresses)), \
             patch.object(nc, "_get_link_speed", return_value=1000), \
             patch("speedview.controllers.network_controller.platform.system", return_value="Windows"), \
             patch.object(nc, "_detect_wifi_windows", return_value=(False, None, None, None)):
            details = nc.get_interface_details(connected=True)
        self.assertEqual(details["connection_type"], "Ethernet")
        self.assertEqual(details["ipv4"], "192.0.2.10")
        self.assertEqual(details["ipv6"], "2001:db8::10")
        self.assertEqual(details["signal_strength"], 100)
        self.assertIn("1000 Mbps", details["summary"])

        with patch.object(nc, "_resolve_interface", return_value=("vEthernet", stat, [])), \
             patch.object(nc, "_get_link_speed", return_value=None), \
             patch("speedview.controllers.network_controller.platform.system", return_value="Other"):
            virtual = nc.get_interface_details(connected=True)
        self.assertEqual(virtual["connection_type"], "Virtual")

        with patch.object(nc, "_resolve_interface", return_value=("lo", stat, [])), \
             patch.object(nc, "_get_link_speed", return_value=None), \
             patch("speedview.controllers.network_controller.platform.system", return_value="Other"):
            loopback = nc.get_interface_details(connected=False)
        self.assertEqual(loopback["connection_type"], "Loopback")
        self.assertEqual(loopback["signal_strength"], 0)

        nc.stop()

    def test_interface_details_no_active_interface_and_wifi_signal(self):
        nc = NetworkController()
        with patch.object(nc, "_resolve_interface", return_value=(None, None, [])):
            details = nc.get_interface_details()
        self.assertFalse(details["available"])
        self.assertEqual(details["connection_type"], "Disconnected")

        stat = SimpleNamespace(isup=True, flags="up", speed=0)
        address = [SimpleNamespace(family=socket.AF_INET, address="192.0.2.4")]
        with patch.object(nc, "_resolve_interface", return_value=("wlan0", stat, address)), \
             patch.object(nc, "_get_link_speed", return_value=None), \
             patch("speedview.controllers.network_controller.platform.system", return_value="Linux"), \
             patch.object(nc, "_detect_wifi_linux", return_value=(True, "TestNet", "5GHz", 73)):
            wifi = nc.get_interface_details(connected=True)
        self.assertEqual(wifi["connection_type"], "Wi-Fi")
        self.assertEqual(wifi["ssid"], "TestNet")
        self.assertEqual(wifi["signal_strength"], 73)
        self.assertIn("TestNet", wifi["summary"])
        nc.stop()

    def test_windows_wifi_parser_connected_disconnected_and_command_failure(self):
        nc = NetworkController()
        output = (
            "Name : Wi-Fi\n"
            "State : connected\n"
            "SSID : Example Network\n"
            "Signal : 82%\n"
            "Channel : 36\n"
        )
        with patch("speedview.controllers.network_controller.subprocess.check_output", return_value=output.encode()):
            self.assertEqual(nc._detect_wifi_windows("Wi-Fi"), (True, "Example Network", "5GHz", 82))

        disconnected = "Name : Wi-Fi\nState : disconnected\n"
        with patch("speedview.controllers.network_controller.subprocess.check_output", return_value=disconnected.encode()):
            self.assertEqual(nc._detect_wifi_windows("Wi-Fi"), (True, None, None, 0))
        with patch("speedview.controllers.network_controller.subprocess.check_output", side_effect=OSError("netsh missing")):
            self.assertEqual(nc._detect_wifi_windows("Wi-Fi"), (False, None, None, None))
        nc.stop()

    def test_macos_wifi_parser_off_missing_and_connected(self):
        nc = NetworkController()
        with patch("speedview.controllers.network_controller.os.path.exists", return_value=False):
            self.assertEqual(nc._detect_wifi_macos("en0"), (False, None, None, None))
        with patch("speedview.controllers.network_controller.os.path.exists", return_value=True), \
             patch("speedview.controllers.network_controller.subprocess.check_output", return_value=b"AirPort: Off"):
            self.assertEqual(nc._detect_wifi_macos("en0"), (False, None, None, None))
        connected = b"SSID: HomeNet\nagrCtlRSSI: -55\nchannel: 149"
        with patch("speedview.controllers.network_controller.os.path.exists", return_value=True), \
             patch("speedview.controllers.network_controller.subprocess.check_output", return_value=connected):
            self.assertEqual(nc._detect_wifi_macos("en0"), (True, "HomeNet", "5GHz", 90))
        nc.stop()

    def test_linux_wifi_detection_from_wireless_quality_and_iwgetid(self):
        from io import StringIO

        nc = NetworkController()
        wireless = "Inter-| sta-| Quality | Discarded packets\nwlan0:  0000 35.  -60. 0 0 0 0 0 0 0\n"
        with patch("builtins.open", return_value=StringIO(wireless)), \
             patch("speedview.controllers.network_controller.os.path.exists", return_value=False), \
             patch("speedview.controllers.network_controller.shutil.which", return_value=None):
            self.assertEqual(nc._detect_wifi_linux("wlan0"), (True, None, None, 50))

        with patch("builtins.open", side_effect=OSError("no proc entry")), \
             patch("speedview.controllers.network_controller.os.path.exists", return_value=False), \
             patch("speedview.controllers.network_controller.shutil.which", return_value=None):
            self.assertEqual(nc._detect_wifi_linux("eth0"), (False, None, None, None))

        with patch("builtins.open", return_value=StringIO("")), \
             patch("speedview.controllers.network_controller.os.path.exists", return_value=False), \
             patch("speedview.controllers.network_controller.shutil.which", side_effect=lambda name: "/usr/bin/" + name if name == "iwgetid" else None), \
             patch("speedview.controllers.network_controller.subprocess.check_output", side_effect=[b"CampusWiFi", b"5180"]):
            detected = nc._detect_wifi_linux("wlan0")
        self.assertEqual(detected, (True, "CampusWiFi", "5GHz", None))
        nc.stop()

    def test_chunked_upload_reader_progress_completion_and_cancellation(self):
        from speedview.controllers.network_controller import _ChunkedUploadReader

        progress = []
        with patch("speedview.controllers.network_controller.time.perf_counter", side_effect=[10.0, 10.2, 10.3, 10.4]):
            reader = _ChunkedUploadReader(10, chunk_size=4, on_progress=lambda sent, speed: progress.append((sent, speed)))
            self.assertEqual(len(reader), 10)
            self.assertEqual(reader.read(4), b"U" * 4)
            self.assertEqual(reader.read(4), b"U" * 4)
            self.assertEqual(reader.read(4), b"U" * 2)
            self.assertEqual(reader.read(4), b"")
        self.assertEqual(reader.bytes_sent, 10)
        self.assertTrue(progress)
        self.assertGreater(progress[-1][1], 0)

        cancel = threading.Event()
        cancel.set()
        cancelled_reader = _ChunkedUploadReader(5, cancel_event=cancel)
        with self.assertRaises(SpeedTestCancelledError):
            cancelled_reader.read()

    def test_connection_status_worker_emits_only_changed_state_and_stop_blocks_start(self):
        nc = NetworkController()
        statuses, strengths, latencies = [], [], []
        nc.connection_updated.connect(lambda status, strength: statuses.append((status, strength)))
        nc.signal_strength_updated.connect(strengths.append)
        nc.latency_updated.connect(latencies.append)
        details = {"signal_strength": 88, "interface": "eth0"}
        with patch.object(nc, "_measure_tcp_connect_latency", return_value=("Connected", 22)), \
             patch.object(nc, "get_interface_details", return_value=details):
            nc.updating = True
            nc._check_connection_thread()
        self.assertEqual(statuses, [("Connected", 88)])
        self.assertEqual(strengths, [88])
        self.assertEqual(latencies, [22])
        nc.stop()
        nc.check_connection_status()
        self.assertFalse(nc.updating)

    def test_cached_interface_details_and_connection_info_formatting(self):
        nc = NetworkController()
        details = {
            "interface": "eth0", "connection_type": "Ethernet", "ipv4": "192.0.2.8",
            "ipv6": None, "link_speed_mbps": 100, "ssid": None, "band": None,
            "signal_strength": 100, "available": True, "summary": "100 Mbps • 192.0.2.8",
        }
        with patch.object(nc, "get_interface_details", return_value=details) as getter:
            self.assertEqual(nc.get_cached_interface_details(), details)
            self.assertEqual(nc.get_cached_interface_details(), details)
            getter.assert_called_once()
        self.assertEqual(nc.get_connection_info(use_cache=True), ("Ethernet", "100 Mbps • 192.0.2.8"))

        nc.interface_details = details
        nc.selected_interface = "eth0"
        self.assertEqual(nc.get_cached_interface_details(), details)
        nc.stop()

    def test_real_speed_test_headers_uncompressible_upload_and_no_buffer_spikes(self):
        captured_get_headers = []
        captured_post_headers = []
        captured_upload_body = []
        payload = b"X" * (256 * 1024)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                captured_get_headers.append(dict(self.headers))
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                captured_post_headers.append(dict(self.headers))
                length = int(self.headers.get("Content-Length", "0"))
                captured_upload_body.append(self.rfile.read(length))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            nc = NetworkController()
            events = []
            dl, ul = nc.measure_file_speed(
                download_urls=[f"http://127.0.0.1:{port}/dl.bin"],
                upload_urls=[f"http://127.0.0.1:{port}/ul"],
                upload_size_bytes=128 * 1024,
                progress_callback=lambda s, d, u: events.append((s, d, u)),
            )
            self.assertGreater(dl, 0.0)
            self.assertGreater(ul, 0.0)
            self.assertEqual(nc.last_download_bytes, len(payload))
            self.assertEqual(nc.last_upload_bytes, 128 * 1024)
            self.assertEqual(nc.last_test_server, "127.0.0.1")
            self.assertEqual(nc.last_upload_server, "127.0.0.1")

            self.assertEqual(captured_get_headers[0].get("Accept-Encoding"), "identity")
            self.assertEqual(captured_post_headers[0].get("Accept-Encoding"), "identity")
            body = captured_upload_body[0]
            self.assertEqual(len(body), 128 * 1024)
            self.assertNotEqual(body, b"\x55" * len(body))
            self.assertGreater(len(set(body[:1024])), 100)

            # In-flight upload progress events must NOT emit fake RAM-buffer speeds before server ACK
            inflight_ul_speeds = [u for s, _, u in events if s.startswith("Uploading ")]
            self.assertTrue(all(u == 0.0 for u in inflight_ul_speeds))
            nc.stop()
        finally:
            server.shutdown()
            server.server_close()

    def test_default_endpoints_and_svg_spinner_state(self):
        from speedview.ui.resources.svg_templates import TEST_NETWORK_SVG
        from speedview.utils.svg_utils import update_test_network_svg

        self.assertFalse(any("hetzner.com/10MB.bin" in u for u in NetworkController.DEFAULT_DOWNLOAD_URLS))
        self.assertIn("https://speed.cloudflare.com/__up", NetworkController.DEFAULT_UPLOAD_URLS)

        active_svg = update_test_network_svg(TEST_NETWORK_SVG, "Downloading 3.2 MB (speed.cloudflare.com)...", 45.0, 0.0)
        self.assertIn("<animateTransform", active_svg)
        self.assertIn("Testing Network Speed...", active_svg)

        done_svg = update_test_network_svg(TEST_NETWORK_SVG, "Test Complete! DL 23.8 MB • UL 4.0 MB", 240.0, 120.0)
        self.assertNotIn("<animateTransform", done_svg)
        self.assertIn("DL 23.8 MB • UL 4.0 MB", done_svg)
        self.assertIn('id="downloadBar" x="70" y="226" width="160.0"', done_svg)
        self.assertIn('id="uploadBar" x="70" y="256" width="80.0"', done_svg)

    def test_fast_com_token_discovery_and_target_filtering(self):
        class FakeResp:
            def __init__(self, text="", json_data=None, status_code=200):
                self.text = text
                self._json = json_data
                self.status_code = status_code

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def json(self):
                return self._json

        class FakeSession:
            def __init__(self):
                self.headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, params=None, timeout=None):
                if url == NetworkController.FAST_COM_HOME_URL:
                    return FakeResp(text='<script src="/app-abc123.js"></script>')
                if url == "https://fast.com/app-abc123.js":
                    return FakeResp(text='var cfg={token:"TestTokenXYZ123"};')
                if url == NetworkController.FAST_COM_API_URL:
                    assert params["token"] == "TestTokenXYZ123"
                    return FakeResp(json_data={
                        "client": {"location": {"city": "London", "country": "GB"}},
                        "targets": [
                            {
                                "url": "https://oca1.example.nflxvideo.net/speedtest?t=1",
                                "location": {"city": "Slough", "country": "GB"},
                            },
                            {
                                "url": "http://insecure.example.com/speedtest",
                                "location": {"city": "Bad", "country": "XX"},
                            },
                        ],
                    })
                raise AssertionError(f"Unexpected URL: {url}")

        nc = NetworkController()
        with patch("speedview.controllers.network_controller.requests.Session", FakeSession):
            targets, client = nc._fetch_fast_com_targets(url_count=2)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["label"], "fast.com (Slough, GB)")
        self.assertEqual(client["location"]["city"], "London")
        self.assertEqual(nc._fast_token, "TestTokenXYZ123")
        nc.stop()

    def test_fast_com_measure_and_fallback(self):
        dl_chunk = b"Z" * (128 * 1024)
        captured_uploads = []

        class FakeResp:
            def __init__(self, chunks=(), content=b"", status_code=200):
                self._chunks = chunks
                self.content = content
                self.status_code = status_code

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

            def iter_content(self, chunk_size=65536):
                for c in self._chunks:
                    yield c

        class FakeSession:
            fail_upload = False

            def __init__(self):
                self.headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, stream=False, timeout=None):
                return FakeResp(chunks=[dl_chunk, dl_chunk])

            def post(self, url, data=None, timeout=None):
                if self.fail_upload:
                    return FakeResp(status_code=503)
                body = b"".join(iter(lambda: data.read(65536), b""))
                captured_uploads.append((url, body))
                return FakeResp(content=b"")

        fake_targets = [
            {"url": "https://oca1.nflxvideo.net/speedtest?t=1", "host": "oca1.nflxvideo.net", "location": {"city": "Slough", "country": "GB"}, "label": "fast.com (Slough, GB)"},
            {"url": "https://oca2.nflxvideo.net/speedtest?t=2", "host": "oca2.nflxvideo.net", "location": {"city": "London", "country": "GB"}, "label": "fast.com (London, GB)"},
        ]
        nc = NetworkController()
        events = []
        with patch.object(nc, "_fetch_fast_com_targets", return_value=(fake_targets, {"city": "London"})), \
             patch("speedview.controllers.network_controller.requests.Session", FakeSession):
            dl, ul = nc.measure_fast_com_speed(
                upload_chunk_bytes=64 * 1024,
                max_phase_seconds=2.0,
                progress_callback=lambda s, d, u: events.append((s, d, u)),
            )
        self.assertGreater(dl, 0.0)
        self.assertGreater(ul, 0.0)
        self.assertEqual(nc.last_test_provider, "fast.com")
        self.assertEqual(nc.last_test_status, "complete")
        self.assertEqual(nc.last_download_bytes, 4 * len(dl_chunk))
        self.assertEqual(nc.last_upload_bytes, 2 * 64 * 1024)
        self.assertEqual(len(captured_uploads), 2)
        self.assertGreater(len(set(captured_uploads[0][1][:512])), 100)
        first_acked_idx = next(i for i, (s, _, _) in enumerate(events) if s.startswith("Uploaded "))
        self.assertTrue(all(u == 0.0 for s, _, u in events[:first_acked_idx] if s.startswith("Uploading ")))

        # Upload failure marks partial honestly
        FakeSession.fail_upload = True
        with patch.object(nc, "_fetch_fast_com_targets", return_value=(fake_targets, None)), \
             patch("speedview.controllers.network_controller.requests.Session", FakeSession):
            dl_p, ul_p = nc.measure_fast_com_speed(upload_chunk_bytes=64 * 1024, max_phase_seconds=2.0)
        self.assertGreater(dl_p, 0.0)
        self.assertEqual(ul_p, 0.0)
        self.assertEqual(nc.last_test_status, "partial")

        # Default measure_file_speed calls fast.com first and falls back when fast.com errors
        with patch.object(nc, "measure_fast_com_speed", side_effect=RuntimeError("fast.com blocked")) as mock_fast, \
             patch("speedview.controllers.network_controller.requests.get") as mock_get:
            mock_get.side_effect = RuntimeError("offline")
            with self.assertRaises(RuntimeError):
                nc.measure_file_speed()
            mock_fast.assert_called_once()
        nc.stop()


if __name__ == "__main__":
    unittest.main()
