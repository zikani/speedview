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


if __name__ == "__main__":
    unittest.main()
