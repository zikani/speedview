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
        airport = "/System/Library/PrivateFrameworks/Apple80211.framework/Versions/Current/Resources/airport"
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
        wireless = "Inter-| sta-| Quality | Discarded packets\nwlan0:  Quality=35/70  Signal level=-60 dBm\n"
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
        with patch("speedview.controllers.network_controller.time.perf_counter", side_effect=[10.0, 10.2, 10.3]):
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
        self.assertEqual(nc.get_connection_info(), ("Ethernet", "100 Mbps • 192.0.2.8"))

        nc.interface_details = details
        nc.selected_interface = "eth0"
        self.assertEqual(nc.get_cached_interface_details(), details)
        nc.stop()


if __name__ == "__main__":
    unittest.main()
