import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
from urllib.parse import urlparse
import requests
import psutil
from PyQt5.QtCore import QObject, pyqtSignal

try:
    from PyQt5 import sip as _qt_sip
except ImportError:
    _qt_sip = None


class SpeedTestCancelledError(RuntimeError):
    """Raised when an active network speed test is cancelled or stopped."""


class _ChunkedUploadReader:
    """File-like stream wrapper that generates payload chunks and checks cancellation."""

    def __init__(
        self,
        total_bytes,
        chunk_size=65536,
        on_progress=None,
        cancel_event=None,
        uncompressible=False,
        report_speed=True,
    ):
        self.total_bytes = int(total_bytes)
        self.chunk_size = int(chunk_size)
        self.bytes_sent = 0
        self.on_progress = on_progress
        self.cancel_event = cancel_event
        self.uncompressible = bool(uncompressible)
        self.report_speed = bool(report_speed)
        self._chunk = None if self.uncompressible else (b"\x55" * self.chunk_size)
        self._start_time = None
        self._last_report = 0.0

    def __len__(self):
        return self.total_bytes

    def read(self, size=-1):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise SpeedTestCancelledError("Speed test cancelled")
        if self._start_time is None:
            self._start_time = time.perf_counter()
        remaining = self.total_bytes - self.bytes_sent
        if remaining <= 0:
            return b""
        to_send = remaining if (size is None or size < 0) else min(size, remaining)
        if self.uncompressible:
            data = os.urandom(to_send)
        elif to_send == self.chunk_size:
            data = self._chunk
        elif to_send < self.chunk_size:
            data = self._chunk[:to_send]
        else:
            data = b"\x55" * to_send
        self.bytes_sent += len(data)

        now = time.perf_counter()
        elapsed = max(1e-6, now - self._start_time)
        if self.on_progress and (now - self._last_report >= 0.12 or self.bytes_sent == self.total_bytes):
            self._last_report = now
            if self.report_speed and elapsed >= 0.20:
                mbps = (self.bytes_sent * 8.0) / (elapsed * 1_000_000.0)
            else:
                mbps = 0.0
            self.on_progress(self.bytes_sent, mbps)
        return data


class NetworkController(QObject):
    """Handles network connectivity, route-aware interface detection, TCP connect latency, and speed testing."""

    LATENCY_METHOD = "TCP Connect (Port 53)"

    connection_updated = pyqtSignal(str, int)  # status, signal_strength
    signal_strength_updated = pyqtSignal(int)  # signal_strength (0-100)
    latency_updated = pyqtSignal(object)  # latency_ms (int or None)
    speed_test_progress = pyqtSignal(str, float, float)  # status, download_mbps, upload_mbps
    speed_test_complete = pyqtSignal(float, float)  # download_speed, upload_speed
    speed_test_partial = pyqtSignal(float, float, str)  # download_speed, upload_speed, warning
    speed_test_failed = pyqtSignal(str)  # error_message

    FAST_COM_HOME_URL = "https://fast.com/"
    FAST_COM_API_URL = "https://api.fast.com/netflix/speedtest/v2"
    FAST_COM_DEFAULT_TOKEN = "YXNkZmFzZGxmbnNkYWZoYXNkZmhrYWxm"

    DEFAULT_DOWNLOAD_URLS = (
        "https://speed.cloudflare.com/__down?bytes=25000000",
        "https://proof.ovh.net/files/100Mb.dat",
        "https://proof.ovh.net/files/10Mb.dat",
    )
    DEFAULT_UPLOAD_URLS = (
        "https://speed.cloudflare.com/__up",
        "https://httpbin.org/post",
    )

    def __init__(self, selected_interface=None):
        super().__init__()
        self.selected_interface = selected_interface
        self.connection_status = "Checking..."
        self.signal_strength = 0
        self.latency_ms = None
        self.latency_method = self.LATENCY_METHOD
        self.interface_details = {}
        self.updating = False
        self.testing = False
        self.last_test_status = "idle"
        self.last_upload_error = None
        self.last_download_bytes = 0
        self.last_upload_bytes = 0
        self.last_test_server = None
        self.last_upload_server = None
        self.last_test_provider = None
        self.last_fast_client = None
        self._fast_token = None

        self._state_lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._active_probe_socket = None
        self._stop_event = threading.Event()
        self._test_cancel_event = threading.Event()
        self._conn_thread = None
        self._test_thread = None

    def _is_qt_alive(self):
        if _qt_sip is not None:
            try:
                return not _qt_sip.isdeleted(self)
            except TypeError:
                return True
        return True

    def _safe_emit(self, signal_name, *args):
        if self._stop_event.is_set() or not self._is_qt_alive():
            return
        sig = getattr(self, signal_name, None)
        emit_fn = getattr(sig, "emit", None)
        if not callable(emit_fn):
            return
        try:
            emit_fn(*args)
        except (TypeError, RuntimeError):
            pass

    def set_interface(self, interface_name):
        """Set preferred network interface for status/detail inspection."""
        with self._state_lock:
            self.selected_interface = interface_name or None
            self.interface_details = {}
        self.check_connection_status()

    def get_cached_interface_details(self, interface_name=None):
        """Return cached interface details if available, else compute and cache."""
        target = interface_name if interface_name is not None else self.selected_interface
        if self.interface_details and (
            target is None
            or self.interface_details.get("interface") == target
        ):
            return self.interface_details
        self.interface_details = self.get_interface_details(target)
        return self.interface_details

    def check_connection_status(self):
        """Check if network is connected in a tracked background thread."""
        with self._state_lock:
            if self.updating or self._stop_event.is_set():
                return
            self.updating = True
            self._conn_thread = threading.Thread(
                target=self._check_connection_thread,
                daemon=True,
            )
            thread = self._conn_thread
        try:
            thread.start()
        except Exception as e:
            logging.error("Error starting connection check thread: %s", e)
            with self._state_lock:
                self.updating = False

    def _measure_tcp_connect_latency(self):
        """Measure TCP connect setup latency to DNS port 53 (not ICMP echo ping)."""
        for host in ("8.8.8.8", "1.1.1.1"):
            if self._stop_event.is_set():
                return "Disconnected", None
            sock = None
            try:
                t0 = time.perf_counter()
                sock = socket.create_connection((host, 53), timeout=1.5)
                with self._probe_lock:
                    self._active_probe_socket = sock
                if self._stop_event.is_set():
                    return "Disconnected", None
                t1 = time.perf_counter()
                return "Connected", max(1, int(round((t1 - t0) * 1000.0)))
            except (TimeoutError, OSError):
                if self._stop_event.is_set():
                    return "Disconnected", None
                continue
            except Exception as e:
                logging.warning("Unexpected error during TCP connect check to %s: %s", host, e)
                continue
            finally:
                with self._probe_lock:
                    if self._active_probe_socket is sock:
                        self._active_probe_socket = None
                if sock is not None:
                    try:
                        if hasattr(sock, "__exit__"):
                            sock.__exit__(None, None, None)
                        else:
                            sock.close()
                    except Exception:
                        pass
        return "Disconnected", None

    def _check_connection_thread(self):
        """Thread to check connection status, TCP connect latency, and interface details."""
        try:
            status, latency_ms = self._measure_tcp_connect_latency()
            if self._stop_event.is_set():
                return

            details = self.get_interface_details(self.selected_interface, connected=(status == "Connected"))
            if self._stop_event.is_set():
                return
            strength = details.get("signal_strength", 0)

            with self._state_lock:
                latency_changed = latency_ms != self.latency_ms
                changed = (
                    status != self.connection_status
                    or strength != self.signal_strength
                    or details != self.interface_details
                    or latency_changed
                )
                self.interface_details = details
                self.latency_ms = latency_ms
                if changed:
                    self.connection_status = status
                    self.signal_strength = strength

            if self._stop_event.is_set():
                return

            if latency_changed:
                self._safe_emit("latency_updated", latency_ms)

            if changed:
                self._safe_emit("connection_updated", status, strength)
                self._safe_emit("signal_strength_updated", strength)
        except Exception as exc:
            if not self._stop_event.is_set():
                logging.exception("Connection check worker error: %s", exc)
        finally:
            with self._state_lock:
                self.updating = False

    @staticmethod
    def _detect_default_route_interface_linux(stats):
        """Inspect /proc/net/route for default gateway interface."""
        try:
            with open("/proc/net/route", "r", encoding="utf-8") as f:
                lines = f.read().splitlines()[1:]
            best_iface = None
            best_metric = None
            for line in lines:
                cols = line.split()
                if len(cols) < 8:
                    continue
                iface, dest, _gw, flags_hex, _ref, _use, metric = cols[:7]
                flags_val = int(flags_hex, 16)
                if dest == "00000000" and (flags_val & 0x2) and iface in stats and stats[iface].isup:
                    m = int(metric)
                    if best_metric is None or m < best_metric:
                        best_metric = m
                        best_iface = iface
            return best_iface
        except Exception:
            return None

    @staticmethod
    def _detect_egress_interface_by_socket(stats, addrs):
        """Determine outbound route local IP via unconnected UDP connect probe and match interface."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(0.2)
                s.connect(("8.8.8.8", 53))
                local_ip = s.getsockname()[0]
            if local_ip and not local_ip.startswith("127."):
                for iface, iface_addrs in addrs.items():
                    stat = stats.get(iface)
                    if not stat or not stat.isup:
                        continue
                    for a in iface_addrs:
                        if a.family == socket.AF_INET and a.address == local_ip:
                            return iface
        except Exception:
            pass
        return None

    def _resolve_interface(self, interface_name=None):
        """Pick selected interface if specified, or route-active default interface when automatic."""
        try:
            stats = psutil.net_if_stats() or {}
            addrs = psutil.net_if_addrs() or {}
        except Exception:
            return None, None, []

        if interface_name:
            if interface_name in stats:
                return interface_name, stats[interface_name], addrs.get(interface_name, [])
            # Explicit interface missing: do not silently mask with another adapter
            return None, None, []

        # 1. Linux routing table default gateway
        if platform.system() == "Linux":
            route_iface = self._detect_default_route_interface_linux(stats)
            if route_iface and route_iface in stats:
                return route_iface, stats[route_iface], addrs.get(route_iface, [])

        # 2. Cross-platform UDP route probe to match actual egress IP
        egress_iface = self._detect_egress_interface_by_socket(stats, addrs)
        if egress_iface and egress_iface in stats:
            return egress_iface, stats[egress_iface], addrs.get(egress_iface, [])

        # 3. Active non-loopback interface with non-loopback IPv4/IPv6 address
        candidates = []
        for iface, stat in stats.items():
            flags = (stat.flags or "").lower()
            if iface == "lo" or "loopback" in flags or "loopback" in iface.lower():
                continue
            if not stat.isup:
                continue
            iface_addrs = addrs.get(iface, [])
            has_ip = any(
                a.family in (socket.AF_INET, socket.AF_INET6) and not a.address.startswith("127.")
                for a in iface_addrs
            )
            candidates.append((has_ip, iface, stat, iface_addrs))

        if candidates:
            candidates.sort(key=lambda item: (not item[0], item[1]))
            _, iface, stat, iface_addrs = candidates[0]
            return iface, stat, iface_addrs

        for iface, stat in stats.items():
            if stat.isup:
                return iface, stat, addrs.get(iface, [])

        return None, None, []

    @staticmethod
    def _freq_to_band(freq_mhz):
        if not freq_mhz:
            return None
        try:
            freq = float(freq_mhz)
            if freq < 3000:
                return "2.4GHz"
            if freq < 5900:
                return "5GHz"
            return "6GHz"
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _channel_to_band(channel):
        try:
            ch = int(channel)
            if 1 <= ch <= 14:
                return "2.4GHz"
            if 32 <= ch <= 177:
                return "5GHz"
            if ch > 177:
                return "6GHz"
        except (TypeError, ValueError):
            pass
        return None

    def _detect_wifi_linux(self, iface):
        """Detect real Wi-Fi SSID, band, and signal percentage on Linux."""
        is_wifi = False
        ssid = None
        band = None
        signal_pct = None

        if iface and os.path.exists(f"/sys/class/net/{iface}/wireless"):
            is_wifi = True

        try:
            with open('/proc/net/wireless', 'r', encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if ":" in line and not line.startswith("Inter"):
                        if_name = line.split(":", 1)[0].strip()
                        if iface and if_name != iface:
                            continue
                        is_wifi = True
                        parts = line.split(":", 1)[1].split()
                        if len(parts) >= 2:
                            quality = float(parts[1].rstrip('.'))
                            signal_pct = max(0, min(100, int(quality * 100 / 70)))
                        break
        except Exception:
            pass

        if not is_wifi and not ("wl" in (iface or "").lower() or "wi-fi" in (iface or "").lower() or "wifi" in (iface or "").lower()):
            return False, None, None, None

        if shutil.which("iwgetid") and iface:
            try:
                out = subprocess.check_output(["iwgetid", iface, "-r"], stderr=subprocess.DEVNULL, timeout=2).decode().strip()
                if out:
                    ssid = out
                    is_wifi = True
            except Exception:
                pass
            try:
                freq_out = subprocess.check_output(["iwgetid", iface, "-f", "-r"], stderr=subprocess.DEVNULL, timeout=2).decode().strip()
                if freq_out:
                    val = float(freq_out)
                    mhz = val / 1_000_000 if val > 100_000 else (val * 1000 if val < 100 else val)
                    band = self._freq_to_band(mhz)
            except Exception:
                pass

        if shutil.which("iw") and iface and (not ssid or not band or signal_pct is None):
            try:
                out = subprocess.check_output(["iw", "dev", iface, "link"], stderr=subprocess.DEVNULL, timeout=2).decode()
                if "Connected to" in out:
                    is_wifi = True
                    m_ssid = re.search(r"SSID:\s*(.+)", out)
                    if m_ssid and not ssid:
                        ssid = m_ssid.group(1).strip()
                    m_freq = re.search(r"freq:\s*(\d+)", out)
                    if m_freq and not band:
                        band = self._freq_to_band(m_freq.group(1))
                    m_sig = re.search(r"signal:\s*(-\d+)\s*dBm", out)
                    if m_sig and signal_pct is None:
                        dbm = int(m_sig.group(1))
                        signal_pct = max(0, min(100, 2 * (dbm + 100)))
            except Exception:
                pass

        if shutil.which("nmcli") and (not ssid or not band or signal_pct is None):
            try:
                out = subprocess.check_output(
                    ["nmcli", "-t", "-f", "ACTIVE,SSID,FREQ,SIGNAL,DEVICE", "dev", "wifi"],
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                ).decode()
                for line in out.splitlines():
                    parts = line.split(":")
                    if len(parts) >= 5 and parts[0] == "yes":
                        if not iface or parts[4] == iface:
                            is_wifi = True
                            ssid = ssid or (parts[1] or None)
                            freq_match = re.search(r"(\d+)", parts[2])
                            if freq_match and not band:
                                band = self._freq_to_band(freq_match.group(1))
                            if parts[3].isdigit() and signal_pct is None:
                                signal_pct = int(parts[3])
                            break
            except Exception:
                pass

        return is_wifi, ssid, band, signal_pct

    def _detect_wifi_windows(self, iface):
        """Detect real Wi-Fi SSID, band, and signal percentage on Windows."""
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.check_output(
                ["netsh", "wlan", "show", "interfaces"],
                stderr=subprocess.DEVNULL,
                timeout=3,
                creationflags=creationflags,
            ).decode("utf-8", errors="ignore")
        except Exception:
            return False, None, None, None

        blocks = re.split(r"\r?\n\s*\r?\n", out)
        for block in blocks:
            name_m = re.search(r"^\s*Name\s*:\s*(.+)$", block, re.MULTILINE)
            if not name_m:
                continue
            block_iface = name_m.group(1).strip()
            if iface and block_iface.lower() != iface.lower():
                continue
            state_m = re.search(r"^\s*State\s*:\s*(.+)$", block, re.MULTILINE)
            if state_m and state_m.group(1).strip().lower() != "connected":
                return True, None, None, 0

            ssid_m = re.search(r"^\s*SSID\s*:\s*(.+)$", block, re.MULTILINE)
            sig_m = re.search(r"^\s*Signal\s*:\s*(\d+)%", block, re.MULTILINE)
            band_m = re.search(r"^\s*Band\s*:\s*(.+)$", block, re.MULTILINE)
            chan_m = re.search(r"^\s*Channel\s*:\s*(\d+)", block, re.MULTILINE)
            radio_m = re.search(r"^\s*Radio type\s*:\s*(.+)$", block, re.MULTILINE)

            ssid = ssid_m.group(1).strip() if ssid_m else None
            sig = int(sig_m.group(1)) if sig_m else None
            band = None
            if band_m:
                raw_band = band_m.group(1).strip()
                if "5" in raw_band:
                    band = "5GHz"
                elif "2.4" in raw_band:
                    band = "2.4GHz"
                elif "6" in raw_band:
                    band = "6GHz"
            if not band and chan_m:
                band = self._channel_to_band(chan_m.group(1))
            if not band and radio_m:
                radio = radio_m.group(1).lower()
                if "802.11a" in radio or "802.11ac" in radio:
                    band = "5GHz"
                elif "802.11b" in radio or "802.11g" in radio:
                    band = "2.4GHz"
            return True, ssid, band, sig

        return False, None, None, None

    def _detect_wifi_macos(self, iface):
        """Detect real Wi-Fi SSID, band, and signal percentage on macOS."""
        airport_cmd = "/System/Library/PrivateFrameworks/Apple80211.framework/Versions/Current/Resources/airport"
        if not os.path.exists(airport_cmd):
            return False, None, None, None
        try:
            out = subprocess.check_output([airport_cmd, "-I"], stderr=subprocess.DEVNULL, timeout=2).decode("utf-8", errors="ignore")
            if not out.strip() or "AirPort: Off" in out:
                return False, None, None, None
            ssid_m = re.search(r"^\s*SSID:\s*(.+)$", out, re.MULTILINE)
            rssi_m = re.search(r"agrCtlRSSI:\s*(-\d+)", out)
            chan_m = re.search(r"channel:\s*(\d+)", out)
            ssid = ssid_m.group(1).strip() if ssid_m else None
            sig = max(0, min(100, 2 * (int(rssi_m.group(1)) + 100))) if rssi_m else None
            band = self._channel_to_band(chan_m.group(1)) if chan_m else None
            return True, ssid, band, sig
        except Exception:
            return False, None, None, None

    def _get_link_speed(self, iface, stat):
        """Get real link speed in Mbps from psutil or Linux sysfs, or None if unavailable."""
        if stat and getattr(stat, "speed", 0) and stat.speed > 0:
            return int(stat.speed)
        if platform.system() == "Linux" and iface:
            try:
                with open(f"/sys/class/net/{iface}/speed", "r", encoding="utf-8") as f:
                    val = int(f.read().strip())
                    if val > 0:
                        return val
            except Exception:
                pass
        return None

    def get_interface_details(self, interface_name=None, connected=None):
        """Return real detected details for the active or selected network interface."""
        target_iface = interface_name if interface_name is not None else self.selected_interface
        iface, stat, iface_addrs = self._resolve_interface(target_iface)

        if connected is None:
            connected = self.connection_status == "Connected"

        if not iface or not stat:
            if target_iface:
                return {
                    "interface": target_iface,
                    "connection_type": "Adapter Unavailable",
                    "ipv4": None,
                    "ipv6": None,
                    "link_speed_mbps": None,
                    "ssid": None,
                    "band": None,
                    "signal_strength": 0,
                    "available": False,
                    "summary": f"Selected adapter '{target_iface}' unavailable",
                }
            return {
                "interface": None,
                "connection_type": "Disconnected",
                "ipv4": None,
                "ipv6": None,
                "link_speed_mbps": None,
                "ssid": None,
                "band": None,
                "signal_strength": 0,
                "available": False,
                "summary": "No active interface",
            }

        ipv4 = None
        ipv6 = None
        for addr in iface_addrs:
            if addr.family == socket.AF_INET and not ipv4:
                ipv4 = addr.address
            elif addr.family == socket.AF_INET6 and not ipv6:
                ipv6 = addr.address.split("%")[0]

        link_speed = self._get_link_speed(iface, stat)
        flags = (stat.flags or "").lower()
        iface_lower = iface.lower()

        system = platform.system()
        is_wifi, ssid, band, wifi_signal = False, None, None, None
        if system == "Linux":
            is_wifi, ssid, band, wifi_signal = self._detect_wifi_linux(iface)
        elif system == "Windows":
            is_wifi, ssid, band, wifi_signal = self._detect_wifi_windows(iface)
        elif system == "Darwin":
            is_wifi, ssid, band, wifi_signal = self._detect_wifi_macos(iface)

        if not stat.isup:
            conn_type = "Disconnected"
        elif is_wifi:
            conn_type = "Wi-Fi"
        elif iface_lower == "lo" or "loopback" in flags:
            conn_type = "Loopback"
        elif any(k in iface_lower for k in ("veth", "docker", "virbr", "vmware", "virtual", "vethernet", "tun", "tap")):
            conn_type = "Virtual"
        else:
            conn_type = "Ethernet"

        if not stat.isup or not connected:
            signal_strength = 0
        elif is_wifi:
            signal_strength = wifi_signal if wifi_signal is not None else 0
        else:
            signal_strength = 100

        parts = []
        if ssid:
            parts.append(ssid)
        if band:
            parts.append(band)
        if link_speed:
            parts.append(f"{link_speed} Mbps")
        if ipv4:
            parts.append(ipv4)
        elif ipv6:
            parts.append(ipv6)
        if not parts:
            parts.append(iface)

        return {
            "interface": iface,
            "connection_type": conn_type,
            "ipv4": ipv4,
            "ipv6": ipv6,
            "link_speed_mbps": link_speed,
            "ssid": ssid,
            "band": band,
            "signal_strength": signal_strength,
            "available": True,
            "summary": " • ".join(parts),
        }

    def _get_signal_strength(self):
        """Return real signal strength (0-100) for current/selected interface."""
        details = self.get_interface_details(self.selected_interface, connected=True)
        return details.get("signal_strength", 0)

    @staticmethod
    def _extract_host(url):
        try:
            return urlparse(url).hostname or url
        except Exception:
            return str(url)

    def _discover_fast_com_token(self, session, timeout=8):
        """Extract the current public client token from fast.com's web bundle."""
        home_resp = session.get(self.FAST_COM_HOME_URL, timeout=timeout)
        home_resp.raise_for_status()
        js_match = re.search(r'src="(/app-[a-zA-Z0-9_-]+\.js)"', home_resp.text)
        if not js_match:
            return None
        js_url = f"https://fast.com{js_match.group(1)}"
        js_resp = session.get(js_url, timeout=timeout)
        js_resp.raise_for_status()
        tok_match = re.search(r'token:"([A-Za-z0-9]+)"', js_resp.text)
        return tok_match.group(1) if tok_match else None

    def _fetch_fast_com_targets(self, url_count=5, timeout=8):
        """Fetch real Netflix Open Connect speed test target URLs from the free fast.com API."""
        headers = {
            "User-Agent": "Mozilla/5.0 SpeedView/1.0",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-cache",
        }
        with requests.Session() as session:
            session.headers.update(headers)
            token = self._fast_token
            used_cached = bool(token)
            if not token:
                try:
                    token = self._discover_fast_com_token(session, timeout=timeout)
                except Exception as exc:
                    logging.debug("fast.com token discovery failed: %s", exc)
                    token = None
                token = token or self.FAST_COM_DEFAULT_TOKEN

            params = {"https": "true", "token": token, "urlCount": int(url_count)}
            api_resp = session.get(self.FAST_COM_API_URL, params=params, timeout=timeout)
            if api_resp.status_code in (401, 403) and used_cached:
                self._fast_token = None
                fresh = self._discover_fast_com_token(session, timeout=timeout)
                if fresh:
                    token = fresh
                    params["token"] = token
                    api_resp = session.get(self.FAST_COM_API_URL, params=params, timeout=timeout)
            api_resp.raise_for_status()
            self._fast_token = token
            data = api_resp.json() or {}

        client_info = data.get("client")
        targets = []
        for item in data.get("targets") or []:
            if not isinstance(item, dict):
                continue
            raw_url = str(item.get("url") or "").strip()
            parsed = urlparse(raw_url)
            if parsed.scheme != "https" or not parsed.hostname:
                continue
            loc = item.get("location") if isinstance(item.get("location"), dict) else {}
            city = str(loc.get("city") or "").strip()
            country = str(loc.get("country") or "").strip()
            loc_str = ", ".join(p for p in (city, country) if p)
            label = f"fast.com ({loc_str})" if loc_str else "fast.com"
            targets.append({
                "url": raw_url,
                "host": parsed.hostname,
                "location": loc,
                "label": label,
            })
        return targets, client_info

    def measure_fast_com_speed(
        self,
        max_phase_seconds=6.0,
        chunk_size=65536,
        timeout=10,
        url_count=5,
        upload_chunk_bytes=1024 * 1024,
        progress_callback=None,
    ):
        """
        Measure real download and upload throughput using Netflix's free fast.com
        (Open Connect) speed test API with uncompressed downloads and uncompressible
        server-ACKed uploads distributed across distinct OCA targets.
        """
        if self._test_cancel_event.is_set():
            self.last_test_status = "cancelled"
            raise SpeedTestCancelledError("Speed test cancelled")

        self.last_test_status = "running"
        self.last_upload_error = None
        self.last_download_bytes = 0
        self.last_upload_bytes = 0
        self.last_test_server = None
        self.last_upload_server = None
        self.last_test_provider = "fast.com"

        if progress_callback:
            progress_callback("Contacting fast.com...", 0.0, 0.0)

        targets, client_info = self._fetch_fast_com_targets(url_count=url_count, timeout=min(8, timeout))
        self.last_fast_client = client_info
        if not targets:
            raise RuntimeError("No fast.com targets available")

        headers = {
            "User-Agent": "Mozilla/5.0 SpeedView/1.0",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-cache",
        }
        req_timeout = (min(6, timeout), timeout)
        dl_cap_seconds = max(1.5, min(float(max_phase_seconds), 6.0))

        # 1. Real uncompressed download across fast.com OCA targets
        dl_bytes = 0
        dl_elapsed = 0.0
        dl_label = targets[0]["label"]
        last_dl_error = None

        with requests.Session() as session:
            session.headers.update(headers)
            dl_start = time.perf_counter()
            last_report = dl_start
            for target in targets:
                if self._test_cancel_event.is_set():
                    self.last_test_status = "cancelled"
                    raise SpeedTestCancelledError("Speed test cancelled")
                if time.perf_counter() - dl_start >= dl_cap_seconds and dl_bytes > 0:
                    break
                dl_label = target["label"]
                try:
                    with session.get(target["url"], stream=True, timeout=req_timeout) as resp:
                        resp.raise_for_status()
                        for chunk in resp.iter_content(chunk_size=chunk_size):
                            if self._test_cancel_event.is_set():
                                self.last_test_status = "cancelled"
                                raise SpeedTestCancelledError("Speed test cancelled")
                            if not chunk:
                                continue
                            dl_bytes += len(chunk)
                            now = time.perf_counter()
                            elapsed = max(1e-6, now - dl_start)
                            if progress_callback and (now - last_report >= 0.15):
                                last_report = now
                                mb_done = dl_bytes / (1024 * 1024)
                                live_dl = (dl_bytes * 8.0) / (elapsed * 1_000_000.0) if elapsed >= 0.45 else 0.0
                                progress_callback(f"Downloading {mb_done:.1f} MB ({dl_label})...", live_dl, 0.0)
                            if elapsed >= dl_cap_seconds:
                                break
                    last_dl_error = None
                    if dl_bytes > 0 and (time.perf_counter() - dl_start >= dl_cap_seconds):
                        break
                except SpeedTestCancelledError:
                    raise
                except Exception as exc:
                    last_dl_error = exc
                    logging.debug("fast.com download target %s failed: %s", target["host"], exc)
            dl_elapsed = max(1e-6, time.perf_counter() - dl_start)

        if dl_bytes <= 0:
            self.last_test_status = "failed"
            raise RuntimeError(f"fast.com download failed: {last_dl_error or 'no data received'}")

        download_mbps = (dl_bytes * 8.0) / (dl_elapsed * 1_000_000.0)
        self.last_download_bytes = dl_bytes
        self.last_test_server = dl_label
        if progress_callback:
            progress_callback(f"DL {dl_bytes / (1024 * 1024):.1f} MB • Testing upload...", download_mbps, 0.0)

        # 2. Real uncompressible server-ACKed upload rotated across distinct OCA targets
        # (Rotating avoids single-OCA rate-limiting while measuring true HTTP 200 throughput.)
        ul_headers = dict(headers)
        ul_headers["Content-Type"] = "application/octet-stream"
        ul_timeout = (min(5, timeout), min(6, timeout))
        ul_bytes = 0
        ul_elapsed = 0.0
        ul_label = targets[0]["label"]
        last_ul_error = None

        with requests.Session() as session:
            session.headers.update(ul_headers)
            for target in targets:
                if self._test_cancel_event.is_set():
                    self.last_test_status = "cancelled"
                    raise SpeedTestCancelledError("Speed test cancelled")
                if ul_elapsed >= min(float(max_phase_seconds), 4.0) and ul_bytes > 0:
                    break
                cur_label = target["label"]

                def _on_ul_progress(sent_bytes, _ignored_buf_mbps):
                    if progress_callback:
                        total_mb = (ul_bytes + sent_bytes) / (1024 * 1024)
                        cur_mbps = (ul_bytes * 8.0) / (ul_elapsed * 1_000_000.0) if ul_bytes > 0 and ul_elapsed > 0 else 0.0
                        progress_callback(f"Uploading {total_mb:.1f} MB ({cur_label})...", download_mbps, cur_mbps)

                reader = _ChunkedUploadReader(
                    total_bytes=int(upload_chunk_bytes),
                    chunk_size=chunk_size,
                    on_progress=_on_ul_progress,
                    cancel_event=self._test_cancel_event,
                    uncompressible=True,
                    report_speed=False,
                )
                try:
                    t0 = time.perf_counter()
                    with session.post(target["url"], data=reader, timeout=ul_timeout) as resp:
                        resp.raise_for_status()
                        _ = resp.content
                    dt = max(1e-6, time.perf_counter() - t0)
                    ul_bytes += reader.bytes_sent
                    ul_elapsed += dt
                    ul_label = cur_label
                    live_ul = (ul_bytes * 8.0) / (ul_elapsed * 1_000_000.0)
                    if progress_callback:
                        progress_callback(f"Uploaded {ul_bytes / (1024 * 1024):.1f} MB ({ul_label})...", download_mbps, live_ul)
                except SpeedTestCancelledError:
                    raise
                except Exception as exc:
                    last_ul_error = exc
                    logging.debug("fast.com upload target %s failed: %s", target["host"], exc)

        if ul_bytes <= 0:
            self.last_test_status = "partial"
            self.last_upload_error = str(last_ul_error or "fast.com upload unreachable")
            if progress_callback:
                progress_callback("Download OK • Upload Failed", download_mbps, 0.0)
            return download_mbps, 0.0

        upload_mbps = (ul_bytes * 8.0) / (ul_elapsed * 1_000_000.0)
        self.last_upload_bytes = ul_bytes
        self.last_upload_server = ul_label
        self.last_test_status = "complete"
        self.last_upload_error = None
        return download_mbps, upload_mbps

    def measure_file_speed(
        self,
        download_urls=None,
        upload_urls=None,
        upload_size_bytes=2 * 1024 * 1024,
        chunk_size=65536,
        timeout=12,
        max_phase_seconds=8.0,
        progress_callback=None,
    ):
        """
        Measure real download and upload speeds in Mbps. Uses the free fast.com
        (Netflix Open Connect) API by default and falls back to direct HTTP test
        endpoints if fast.com is unreachable. Sets explicit status (`complete` vs
        `partial`) if the upload phase fails.
        """
        if download_urls is None and upload_urls is None:
            try:
                return self.measure_fast_com_speed(
                    max_phase_seconds=min(float(max_phase_seconds), 6.0),
                    chunk_size=chunk_size,
                    timeout=min(int(timeout), 10),
                    progress_callback=progress_callback,
                )
            except SpeedTestCancelledError:
                raise
            except Exception as fast_exc:
                logging.warning("fast.com API unavailable (%s); falling back to direct HTTP endpoints.", fast_exc)

        dl_candidates = list(download_urls) if download_urls else list(self.DEFAULT_DOWNLOAD_URLS)
        ul_candidates = list(upload_urls) if upload_urls else list(self.DEFAULT_UPLOAD_URLS)

        download_mbps = 0.0
        upload_mbps = 0.0
        last_dl_error = None
        self.last_test_status = "running"
        self.last_upload_error = None
        self.last_download_bytes = 0
        self.last_upload_bytes = 0
        self.last_test_server = None
        self.last_upload_server = None
        self.last_test_provider = "http"

        req_timeout = (min(8, timeout), timeout)
        base_headers = {
            "User-Agent": "SpeedView/1.0",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-cache",
        }

        # 1. Real-time streaming download measuring actual received wire bytes
        for url in dl_candidates:
            if self._test_cancel_event.is_set():
                self.last_test_status = "cancelled"
                raise SpeedTestCancelledError("Speed test cancelled")
            host = self._extract_host(url)
            try:
                if progress_callback:
                    progress_callback(f"Connecting ({host})...", 0.0, 0.0)
                with requests.get(url, stream=True, timeout=req_timeout, headers=base_headers) as resp:
                    resp.raise_for_status()
                    start = time.perf_counter()
                    last_report = start
                    total_bytes = 0
                    for chunk in resp.iter_content(chunk_size=chunk_size):
                        if self._test_cancel_event.is_set():
                            self.last_test_status = "cancelled"
                            raise SpeedTestCancelledError("Speed test cancelled")
                        if not chunk:
                            continue
                        total_bytes += len(chunk)
                        now = time.perf_counter()
                        elapsed = max(1e-6, now - start)
                        if progress_callback and (now - last_report >= 0.15):
                            last_report = now
                            mb_done = total_bytes / (1024 * 1024)
                            live_dl = (total_bytes * 8.0) / (elapsed * 1_000_000.0) if elapsed >= 0.45 else 0.0
                            progress_callback(f"Downloading {mb_done:.1f} MB ({host})...", live_dl, 0.0)
                        if elapsed >= max_phase_seconds:
                            break
                    if total_bytes <= 0:
                        raise RuntimeError(f"Empty response from {url}")
                    total_elapsed = max(1e-6, time.perf_counter() - start)
                    download_mbps = (total_bytes * 8.0) / (total_elapsed * 1_000_000.0)
                    self.last_download_bytes = total_bytes
                    self.last_test_server = host
                    if progress_callback:
                        mb_done = total_bytes / (1024 * 1024)
                        progress_callback(f"DL {mb_done:.1f} MB • Testing upload...", download_mbps, 0.0)
                    last_dl_error = None
                    break
            except SpeedTestCancelledError:
                raise
            except Exception as exc:
                last_dl_error = exc

        if last_dl_error is not None:
            self.last_test_status = "failed"
            raise RuntimeError(f"Download test failed: {last_dl_error}")

        # 2. Real end-to-end upload with uncompressible random payloads.
        # Speed is ONLY computed from bytes acknowledged by the server's HTTP response
        # so OS socket send-buffer writes cannot produce bogus multi-Gbps spikes.
        last_ul_error = None
        is_default_upload_size = upload_size_bytes == 2 * 1024 * 1024
        for url in ul_candidates:
            if self._test_cancel_event.is_set():
                self.last_test_status = "cancelled"
                raise SpeedTestCancelledError("Speed test cancelled")
            host = self._extract_host(url)
            host_lower = host.lower()
            is_loopback = host_lower in ("127.0.0.1", "localhost", "::1")
            use_multi_pass = is_default_upload_size and not is_loopback and upload_urls is None

            if "httpbin.org" in host_lower:
                pass_size = min(int(upload_size_bytes), 256 * 1024)
                max_passes = 2 if use_multi_pass else 1
            elif use_multi_pass:
                pass_size = 1024 * 1024
                max_passes = 4
            else:
                pass_size = max(1, int(upload_size_bytes))
                max_passes = 1

            ul_headers = dict(base_headers)
            ul_headers["Content-Type"] = "application/octet-stream"
            ul_timeout = (min(6, timeout), min(6, timeout)) if use_multi_pass else req_timeout
            confirmed_bytes = 0
            confirmed_elapsed = 0.0

            try:
                with requests.Session() as session:
                    if not is_loopback and progress_callback:
                        progress_callback(f"Connecting upload ({host})...", download_mbps, 0.0)
                    # Small keep-alive warmup for remote endpoints removes TCP/TLS handshake bias
                    if use_multi_pass:
                        with session.post(url, data=os.urandom(1024), headers=ul_headers, timeout=ul_timeout) as warm:
                            warm.raise_for_status()
                            _ = warm.content
                        if self._test_cancel_event.is_set():
                            self.last_test_status = "cancelled"
                            raise SpeedTestCancelledError("Speed test cancelled")

                    max_ul_seconds = min(float(max_phase_seconds), 5.0)
                    for pass_idx in range(max_passes):
                        if self._test_cancel_event.is_set():
                            self.last_test_status = "cancelled"
                            raise SpeedTestCancelledError("Speed test cancelled")

                        def _on_ul_progress(sent_bytes, _ignored_buf_mbps):
                            if progress_callback:
                                total_mb = (confirmed_bytes + sent_bytes) / (1024 * 1024)
                                cur_mbps = (
                                    (confirmed_bytes * 8.0) / (confirmed_elapsed * 1_000_000.0)
                                    if confirmed_bytes > 0 and confirmed_elapsed > 0
                                    else 0.0
                                )
                                progress_callback(f"Uploading {total_mb:.1f} MB ({host})...", download_mbps, cur_mbps)

                        max_attempts = 2 if use_multi_pass else 1
                        pass_succeeded = False
                        pass_exc = None
                        for _attempt in range(max_attempts):
                            if self._test_cancel_event.is_set():
                                self.last_test_status = "cancelled"
                                raise SpeedTestCancelledError("Speed test cancelled")
                            reader = _ChunkedUploadReader(
                                total_bytes=pass_size,
                                chunk_size=chunk_size,
                                on_progress=_on_ul_progress,
                                cancel_event=self._test_cancel_event,
                                uncompressible=True,
                                report_speed=False,
                            )
                            t0 = time.perf_counter()
                            try:
                                with session.post(url, data=reader, headers=ul_headers, timeout=ul_timeout) as resp:
                                    resp.raise_for_status()
                                    _ = resp.content
                                dt = max(1e-6, time.perf_counter() - t0)
                                confirmed_bytes += reader.bytes_sent
                                confirmed_elapsed += dt
                                pass_succeeded = True
                                break
                            except SpeedTestCancelledError:
                                raise
                            except requests.exceptions.Timeout as exc:
                                pass_exc = exc
                            except Exception as exc:
                                pass_exc = exc
                                break

                        if not pass_succeeded:
                            if confirmed_bytes > 0 and pass_idx >= 1:
                                break
                            raise pass_exc or RuntimeError(f"Upload pass failed on {url}")

                        live_ul_mbps = (confirmed_bytes * 8.0) / (confirmed_elapsed * 1_000_000.0)
                        if progress_callback:
                            total_mb = confirmed_bytes / (1024 * 1024)
                            progress_callback(f"Uploaded {total_mb:.1f} MB ({host})...", download_mbps, live_ul_mbps)
                        if confirmed_elapsed >= max_ul_seconds and pass_idx >= 0:
                            break

                if confirmed_bytes <= 0:
                    raise RuntimeError(f"No upload bytes confirmed by {url}")
                upload_mbps = (confirmed_bytes * 8.0) / (confirmed_elapsed * 1_000_000.0)
                self.last_upload_bytes = confirmed_bytes
                self.last_upload_server = host
                last_ul_error = None
                break
            except SpeedTestCancelledError:
                raise
            except Exception as exc:
                last_ul_error = exc

        if last_ul_error is not None:
            self.last_test_status = "partial"
            self.last_upload_error = str(last_ul_error)
            if progress_callback:
                progress_callback("Download OK • Upload Failed", download_mbps, 0.0)
            return download_mbps, 0.0

        self.last_test_status = "complete"
        self.last_upload_error = None
        return download_mbps, upload_mbps

    def cancel_speed_test(self):
        """Request cancellation of any active speed test worker."""
        self._test_cancel_event.set()

    def stop(self, timeout=2.0):
        """Stop connection monitoring and cancel active speed tests, joining workers up to timeout."""
        self._stop_event.set()
        self._test_cancel_event.set()
        with self._probe_lock:
            sock = self._active_probe_socket
            self._active_probe_socket = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        deadline = time.monotonic() + max(0.1, float(timeout))
        current = threading.current_thread()
        for thread in (self._conn_thread, self._test_thread):
            if thread is not None and thread is not current and thread.is_alive():
                remaining = max(0.05, deadline - time.monotonic())
                thread.join(timeout=remaining)

    def run_speed_test(self):
        """Start a speed test in a tracked background thread."""
        with self._state_lock:
            if self.testing or self._stop_event.is_set():
                return
            self.testing = True
            self._test_cancel_event.clear()
            self._test_thread = threading.Thread(target=self._speed_test_thread, daemon=True)
            thread = self._test_thread
        thread.start()

    def _emit_test_progress(self, status, download_mbps, upload_mbps):
        if not self._stop_event.is_set():
            self._safe_emit("speed_test_progress", status, float(download_mbps), float(upload_mbps))

    def _speed_test_thread(self):
        """Thread to run real-time HTTP test-file network speed test with explicit partial handling."""
        try:
            download_speed, upload_speed = self.measure_file_speed(
                progress_callback=self._emit_test_progress
            )
            if self._stop_event.is_set() or self._test_cancel_event.is_set():
                return
            if self.last_test_status == "partial":
                msg = f"Upload failed: {self.last_upload_error or 'endpoint unreachable'}"
                if hasattr(self, "speed_test_partial") and callable(getattr(self.speed_test_partial, "emit", None)):
                    self._safe_emit("speed_test_partial", download_speed, 0.0, msg)
                else:
                    self._safe_emit("speed_test_failed", msg)
                return
            self._safe_emit("speed_test_complete", download_speed, upload_speed)
            return
        except SpeedTestCancelledError:
            self.last_test_status = "cancelled"
            return
        except Exception as file_exc:
            if self._stop_event.is_set() or self._test_cancel_event.is_set():
                return
            try:
                self._emit_test_progress("Trying Speedtest server...", 0.0, 0.0)
                import speedtest
                st = speedtest.Speedtest(timeout=12)
                st.get_best_server()
                if self._stop_event.is_set() or self._test_cancel_event.is_set():
                    return
                download_speed = st.download() / 1_000_000
                if self._stop_event.is_set() or self._test_cancel_event.is_set():
                    return
                self._emit_test_progress("Testing upload...", download_speed, 0.0)
                try:
                    upload_speed = st.upload() / 1_000_000
                except Exception as ul_exc:
                    self.last_test_status = "partial"
                    self.last_upload_error = str(ul_exc)
                    msg = f"Upload failed: {ul_exc}"
                    if hasattr(self, "speed_test_partial") and callable(getattr(self.speed_test_partial, "emit", None)):
                        self._safe_emit("speed_test_partial", download_speed, 0.0, msg)
                    else:
                        self._safe_emit("speed_test_failed", msg)
                    return
                self.last_test_status = "complete"
                self._safe_emit("speed_test_complete", download_speed, upload_speed)
                return
            except Exception as st_exc:
                if self._stop_event.is_set() or self._test_cancel_event.is_set():
                    return
                try:
                    result = subprocess.run(
                        ['fast', '--json'],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if result.returncode == 0:
                        data = json.loads(result.stdout)
                        download_speed = float(data.get('downloadSpeed', 0))
                        self.last_test_status = "partial"
                        self.last_upload_error = "Upload not measured by fast-cli"
                        msg = "Upload Failed / Not Measured (fast-cli)"
                        if hasattr(self, "speed_test_partial") and callable(getattr(self.speed_test_partial, "emit", None)):
                            self._safe_emit("speed_test_partial", download_speed, 0.0, msg)
                        else:
                            self._safe_emit("speed_test_failed", msg)
                        return
                    err_msg = f"Speed test failed: {file_exc}; {st_exc}; fast-cli: {result.stderr}"
                except Exception as fallback_e:
                    err_msg = f"Speed test failed: {file_exc}; {st_exc}; {fallback_e}"
                self.last_test_status = "failed"
                self._safe_emit("speed_test_failed", err_msg)
        finally:
            with self._state_lock:
                self.testing = False

    def get_connection_info(self, interface_name=None, use_cache=False):
        """Get real (connection_type, band_or_detail) for the active/selected interface."""
        details = (
            self.get_cached_interface_details(interface_name)
            if use_cache
            else self.get_interface_details(interface_name)
        )
        conn_type = details["connection_type"]
        if conn_type in ("Disconnected", "Adapter Unavailable"):
            return conn_type, details.get("summary") or "N/A"
        if conn_type == "Wi-Fi":
            detail_parts = [p for p in (details.get("ssid"), details.get("band")) if p]
            if details.get("link_speed_mbps") and not detail_parts:
                detail_parts.append(f"{details['link_speed_mbps']} Mbps")
            return "Wi-Fi", " • ".join(detail_parts) if detail_parts else (details.get("ipv4") or details.get("interface") or "Wi-Fi")

        detail_parts = []
        if details.get("link_speed_mbps"):
            detail_parts.append(f"{details['link_speed_mbps']} Mbps")
        if details.get("ipv4"):
            detail_parts.append(details["ipv4"])
        elif details.get("ipv6"):
            detail_parts.append(details["ipv6"])
        elif details.get("interface"):
            detail_parts.append(details["interface"])
        return conn_type, " • ".join(detail_parts) if detail_parts else conn_type