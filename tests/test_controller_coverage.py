import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PyQt5.QtWidgets import QApplication

from speedview.controllers.network_controller import NetworkController
from speedview.controllers.speed_controller import SpeedController
from speedview.models.settings import Settings


class TestNetworkControllerAdditionalCoverage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def make_controller(self):
        return NetworkController()

    def test_latency_success_stop_and_cache_invalidation(self):
        nc = self.make_controller()
        with patch("speedview.controllers.network_controller.socket.create_connection") as connect, \
             patch("speedview.controllers.network_controller.time.perf_counter", side_effect=[1.0, 1.025]):
            connect.return_value.__enter__ = Mock()
            connect.return_value.__exit__ = Mock(return_value=False)
            self.assertEqual(nc._measure_tcp_connect_latency(), ("Connected", 25))
        nc.interface_details = {"interface": "eth0"}
        nc.selected_interface = "eth0"
        self.assertEqual(nc.get_cached_interface_details("eth0"), {"interface": "eth0"})
        with patch.object(nc, "get_interface_details", return_value={"interface": "wlan0"}) as getter:
            self.assertEqual(nc.get_cached_interface_details("wlan0"), {"interface": "wlan0"})
            getter.assert_called_once_with("wlan0")
        nc.cancel_speed_test()
        self.assertTrue(nc._test_cancel_event.is_set())
        nc.stop()

    def test_route_probe_and_link_speed_fallbacks(self):
        nc = self.make_controller()
        stats = {"eth0": SimpleNamespace(isup=True)}
        addrs = {"eth0": [SimpleNamespace(family=2, address="192.0.2.5")]}
        fake_socket = Mock()
        fake_socket.__enter__ = Mock(return_value=fake_socket)
        fake_socket.__exit__ = Mock(return_value=False)
        fake_socket.getsockname.return_value = ("192.0.2.5", 1234)
        with patch("speedview.controllers.network_controller.socket.socket", return_value=fake_socket):
            self.assertEqual(nc._detect_egress_interface_by_socket(stats, addrs), "eth0")
        with patch("speedview.controllers.network_controller.socket.socket", side_effect=OSError("no route")):
            self.assertIsNone(nc._detect_egress_interface_by_socket(stats, addrs))
        with patch("speedview.controllers.network_controller.platform.system", return_value="Linux"), \
             patch("builtins.open", unittest.mock.mock_open(read_data="2500")):
            self.assertEqual(nc._get_link_speed("eth0", SimpleNamespace(speed=0)), 2500)
        self.assertEqual(nc._get_link_speed("eth0", SimpleNamespace(speed=100)), 100)
        nc.stop()

    def test_interface_details_virtual_wifi_disconnected_and_signal_helpers(self):
        nc = self.make_controller()
        stat = SimpleNamespace(isup=True, flags="up", speed=0)
        addr = [SimpleNamespace(family=2, address="192.0.2.10")]
        with patch.object(nc, "_resolve_interface", return_value=("wlan0", stat, addr)), \
             patch.object(nc, "_get_link_speed", return_value=None), \
             patch("speedview.controllers.network_controller.platform.system", return_value="Windows"), \
             patch.object(nc, "_detect_wifi_windows", return_value=(True, "Cafe", "2.4GHz", None)):
            details = nc.get_interface_details(connected=True)
        self.assertEqual(details["connection_type"], "Wi-Fi")
        self.assertEqual(details["signal_strength"], 0)
        with patch.object(nc, "_resolve_interface", return_value=("docker0", stat, [])), \
             patch.object(nc, "_get_link_speed", return_value=None), \
             patch("speedview.controllers.network_controller.platform.system", return_value="Other"):
            self.assertEqual(nc.get_interface_details(connected=True)["connection_type"], "Virtual")
        with patch.object(nc, "get_interface_details", return_value={"signal_strength": 42}):
            self.assertEqual(nc._get_signal_strength(), 42)
        with patch.object(nc, "get_interface_details", return_value={
            "connection_type": "Wi-Fi", "ssid": "Cafe", "band": "5GHz",
            "link_speed_mbps": 300, "ipv4": "192.0.2.1", "interface": "wlan0"
        }):
            self.assertEqual(nc.get_connection_info(), ("Wi-Fi", "Cafe • 5GHz"))
        with patch.object(nc, "get_interface_details", return_value={
            "connection_type": "Disconnected", "summary": "No active interface"
        }):
            self.assertEqual(nc.get_connection_info(), ("Disconnected", "No active interface"))
        nc.stop()

    def test_linux_wifi_iw_and_nmcli_fallback_parsers(self):
        from io import StringIO
        nc = self.make_controller()
        iw_output = b"Connected to aa:bb\nSSID: OfficeNet\nfreq: 5975\nsignal: -60 dBm"
        with patch("builtins.open", return_value=StringIO("")), \
             patch("speedview.controllers.network_controller.os.path.exists", return_value=False), \
             patch("speedview.controllers.network_controller.shutil.which", side_effect=lambda n: "/usr/bin/iw" if n == "iw" else None), \
             patch("speedview.controllers.network_controller.subprocess.check_output", return_value=iw_output):
            self.assertEqual(nc._detect_wifi_linux("wlan0"), (True, "OfficeNet", "6GHz", 80))
        nmcli_output = b"yes:Guest:5180 MHz:67:wlan0"
        with patch("builtins.open", return_value=StringIO("")), \
             patch("speedview.controllers.network_controller.os.path.exists", return_value=False), \
             patch("speedview.controllers.network_controller.shutil.which", side_effect=lambda n: "/usr/bin/nmcli" if n == "nmcli" else None), \
             patch("speedview.controllers.network_controller.subprocess.check_output", return_value=nmcli_output):
            self.assertEqual(nc._detect_wifi_linux("wlan0"), (True, "Guest", "5GHz", 67))
        nc.stop()

    def test_download_failure_and_empty_response_are_reported(self):
        nc = self.make_controller()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.raise_for_status.return_value = None
        response.iter_content.return_value = []
        with patch("speedview.controllers.network_controller.requests.get", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "Empty response"):
                nc.measure_file_speed(download_urls=["https://example.test/file"], upload_urls=[])
        self.assertEqual(nc.last_test_status, "failed")
        with patch("speedview.controllers.network_controller.requests.get", side_effect=OSError("offline")):
            with self.assertRaisesRegex(RuntimeError, "Download test failed"):
                nc.measure_file_speed(download_urls=["https://example.test/file"], upload_urls=[])
        nc.stop()


class TestSpeedControllerAdditionalCoverage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def make_controller(self):
        settings = Settings(auto_load=False)
        ctrl = SpeedController(settings)
        ctrl.timer.stop()
        return ctrl

    def test_interval_interfaces_and_adapter_toggle_platforms(self):
        ctrl = self.make_controller()
        ctrl.set_update_interval(0.01)
        self.assertEqual(ctrl.settings.update_interval, 0.1)
        self.assertEqual(ctrl.timer.interval(), 100)
        with patch("speedview.controllers.speed_controller.psutil.net_if_stats", return_value={"eth0": object()}):
            self.assertEqual(ctrl.get_network_interfaces(), ["eth0"])
        with patch("speedview.controllers.speed_controller.psutil.net_if_stats", side_effect=OSError("denied")):
            self.assertEqual(ctrl.get_network_interfaces(), [])
        self.assertFalse(ctrl.toggle_network_adapter("bad\nname"))
        with patch("speedview.controllers.speed_controller.platform.system", return_value="Windows"), \
             patch("speedview.controllers.speed_controller.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
            self.assertTrue(ctrl.toggle_network_adapter("Wi-Fi", False))
            self.assertEqual(run.call_args.args[0][-1], "disable")
        with patch("speedview.controllers.speed_controller.platform.system", return_value="Linux"), \
             patch("speedview.controllers.speed_controller.subprocess.run", return_value=SimpleNamespace(returncode=1)):
            self.assertFalse(ctrl.toggle_network_adapter("eth0", True))
        with patch("speedview.controllers.speed_controller.platform.system", return_value="Other"):
            self.assertFalse(ctrl.toggle_network_adapter("eth0"))
        ctrl.stop()

    def test_speed_test_worker_success_failure_and_stop_guard(self):
        ctrl = self.make_controller()
        completed = []
        ctrl.test_completed.connect(lambda d, u: completed.append((d, u)))

        class FakeSpeedtest:
            def __init__(self, timeout):
                self.timeout = timeout
            def get_best_server(self):
                return None
            def download(self):
                return 5_000_000
            def upload(self):
                return 2_000_000

        with patch.dict(sys.modules, {"speedtest": SimpleNamespace(Speedtest=FakeSpeedtest)}):
            ctrl._speed_test_thread()
        self.assertEqual(completed, [(5.0, 2.0)])
        with patch.dict(sys.modules, {"speedtest": SimpleNamespace(Speedtest=Mock(side_effect=RuntimeError("offline")))}):
            ctrl._speed_test_thread()
        self.assertEqual(completed[-1], (0.0, 0.0))
        ctrl._stop_event.set()
        with patch("speedview.controllers.speed_controller.threading.Thread") as thread:
            ctrl.run_speed_test()
            thread.assert_not_called()
        ctrl.stop()


if __name__ == "__main__":
    unittest.main()
