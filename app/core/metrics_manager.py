"""Monitor de rendimiento en tiempo real: cgroups v1/v2, CPU/RAM/disco y red aislada."""

import asyncio
import os
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import psutil

from app.config import settings
from app.core.pal_api_client import pal_api_client


def _is_loopback_nic(name: str) -> bool:
    low = str(name or "").strip().lower()
    return not low or low == "lo" or low.startswith("lo:") or "loopback" in low


def _is_running_in_docker() -> bool:
    if os.name == "nt":
        return False
    try:
        if Path("/.dockerenv").exists():
            return True
    except OSError:
        pass
    try:
        cgroup = Path("/proc/1/cgroup")
        if cgroup.exists():
            txt = cgroup.read_text(encoding="utf-8", errors="ignore").lower()
            if any(tok in txt for tok in ("docker", "containerd", "kubepods", "podman")):
                return True
    except OSError:
        pass
    return False


def _is_isolated_container_network(pernic: Dict[str, Any]) -> bool:
    if not pernic or not _is_running_in_docker():
        return False
    non_lo = [name for name in pernic.keys() if not _is_loopback_nic(name)]
    if not non_lo:
        return False
    for name in non_lo:
        low = name.lower()
        if low == "docker0" or low.startswith(("docker", "br-", "veth", "virbr")):
            return False
    return True


def _aggregate_nic_counters(
    pernic: Dict[str, Any],
    interface: Optional[str] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    if not isinstance(pernic, dict) or not pernic:
        return None, None
    if interface:
        target = interface.strip()
        if not target or _is_loopback_nic(target):
            return None, None
        if target in pernic:
            return pernic[target], target
        low_target = target.lower()
        for name, cnt in pernic.items():
            if not _is_loopback_nic(name) and name.lower() == low_target:
                return cnt, name
        return None, None

    valid_items = [(n, c) for n, c in pernic.items() if not _is_loopback_nic(n) and c is not None]
    if not valid_items:
        return None, None
    if len(valid_items) == 1:
        return valid_items[0][1], valid_items[0][0]

    valid_items.sort(key=lambda item: item[0])
    agg = SimpleNamespace(
        bytes_recv=sum(int(getattr(c, "bytes_recv", 0) or 0) for _, c in valid_items),
        bytes_sent=sum(int(getattr(c, "bytes_sent", 0) or 0) for _, c in valid_items),
        errin=sum(int(getattr(c, "errin", 0) or 0) for _, c in valid_items),
        errout=sum(int(getattr(c, "errout", 0) or 0) for _, c in valid_items),
        dropin=sum(int(getattr(c, "dropin", 0) or 0) for _, c in valid_items),
        dropout=sum(int(getattr(c, "dropout", 0) or 0) for _, c in valid_items),
    )
    return agg, ",".join(name for name, _ in valid_items)


def get_cgroup_memory_limit() -> Optional[int]:
    cg_limit: Optional[int] = None
    cg2_max = Path("/sys/fs/cgroup/memory.max")
    if cg2_max.exists():
        try:
            val = cg2_max.read_text().strip()
            if val != "max" and val.isdigit():
                cg_limit = int(val)
        except Exception:
            pass
    if cg_limit is None:
        cg1_limit = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        if cg1_limit.exists():
            try:
                val = int(cg1_limit.read_text().strip())
                if val < 10**15:
                    cg_limit = val
            except Exception:
                pass
    env_limit = settings.mem_limit_bytes
    if env_limit and env_limit > 0:
        if cg_limit and cg_limit > 0:
            return min(env_limit, cg_limit)
        return env_limit
    return cg_limit


def get_cgroup_memory_usage() -> Optional[int]:
    cg2_cur = Path("/sys/fs/cgroup/memory.current")
    if cg2_cur.exists():
        try:
            val = cg2_cur.read_text().strip()
            if val.isdigit():
                cur_bytes = int(val)
                inactive_file = 0
                cg2_stat = Path("/sys/fs/cgroup/memory.stat")
                if cg2_stat.exists():
                    for line in cg2_stat.read_text().splitlines():
                        if line.startswith("inactive_file"):
                            parts = line.split()
                            if len(parts) >= 2 and parts[1].isdigit():
                                inactive_file = int(parts[1])
                                break
                return max(0, cur_bytes - inactive_file)
        except Exception:
            pass
    cg1_usage = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if cg1_usage.exists():
        try:
            val = int(cg1_usage.read_text().strip())
            inactive_file = 0
            cg1_stat = Path("/sys/fs/cgroup/memory/memory.stat")
            if cg1_stat.exists():
                for line in cg1_stat.read_text().splitlines():
                    if line.startswith("total_inactive_file"):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            inactive_file = int(parts[1])
                            break
            return max(0, val - inactive_file)
        except Exception:
            pass
    return None


def get_container_process_ram_bytes() -> int:
    total_rss = 0
    try:
        for p in psutil.process_iter(["pid", "memory_info"]):
            try:
                mem = p.info.get("memory_info")
                if mem and hasattr(mem, "rss"):
                    total_rss += mem.rss
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        pass
    return total_rss


def get_cgroup_cpu_usage_ns() -> Optional[int]:
    cg2_stat = Path("/sys/fs/cgroup/cpu.stat")
    if cg2_stat.exists():
        try:
            for line in cg2_stat.read_text().splitlines():
                if line.startswith("usage_usec"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return int(parts[1]) * 1000
        except Exception:
            pass
    for p in (
        Path("/sys/fs/cgroup/cpuacct/cpuacct.usage"),
        Path("/sys/fs/cgroup/cpu,cpuacct/cpuacct.usage"),
        Path("/sys/fs/cgroup/cpu/cpuacct.usage"),
        Path("/sys/fs/cgroup/cpuacct.usage"),
    ):
        if p.exists():
            try:
                val = p.read_text().strip()
                if val.isdigit():
                    return int(val)
            except Exception:
                pass
    return None


def get_cgroup_cpu_limit() -> Optional[float]:
    cg_limit: Optional[float] = None
    cg2_max = Path("/sys/fs/cgroup/cpu.max")
    if cg2_max.exists():
        try:
            parts = cg2_max.read_text().strip().split()
            if len(parts) >= 2 and parts[0] != "max" and parts[0].isdigit() and parts[1].isdigit():
                q, p = int(parts[0]), int(parts[1])
                if q > 0 and p > 0:
                    cg_limit = round(q / p, 2)
        except Exception:
            pass
    if cg_limit is None:
        cg1_q = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
        cg1_p = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if cg1_q.exists() and cg1_p.exists():
            try:
                q, p = int(cg1_q.read_text().strip()), int(cg1_p.read_text().strip())
                if q > 0 and p > 0:
                    cg_limit = round(q / p, 2)
            except Exception:
                pass
    env_limit = settings.cpu_limit
    if env_limit and env_limit > 0:
        if cg_limit and cg_limit > 0:
            return min(env_limit, cg_limit)
        return env_limit
    return cg_limit


def get_container_cpu_cores() -> float:
    lim = get_cgroup_cpu_limit()
    if lim and lim > 0:
        return max(0.1, float(lim))
    return float(os.cpu_count() or 1)


def get_configured_disk_limit_bytes() -> Optional[int]:
    if settings.disk_quota_bytes > 0:
        return settings.disk_quota_bytes
    val = os.getenv("DISK_LIMIT") or os.getenv("STORAGE_LIMIT")
    if val:
        val = str(val).strip().lower()
        try:
            if val.endswith(("g", "gb")):
                return int(float(val.rstrip("gb").strip()) * (1024**3))
            if val.endswith(("m", "mb")):
                return int(float(val.rstrip("mb").strip()) * (1024**2))
            if val.isdigit():
                return int(float(val) * (1024**3))
        except Exception:
            pass
    return None


def _get_container_storage_paths() -> List[Path]:
    paths: List[Path] = []
    seen: set = set()
    for p in (settings.palworld_data_dir, settings.backups_dir, settings.data_dir):
        if p and p.exists():
            resolved = p.resolve()
            if not any(resolved == s or resolved in s.parents for s in seen):
                seen.add(resolved)
                paths.append(resolved)
    return paths


def _calculate_dir_size_bytes(path: Path) -> int:
    try:
        res = subprocess.run(["du", "-sb", str(path)], capture_output=True, text=True, timeout=2.0)
        if res.returncode == 0:
            parts = res.stdout.strip().split()
            if parts and parts[0].isdigit():
                return int(parts[0])
    except Exception:
        pass
    total = 0
    try:
        for entry in os.scandir(path):
            try:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
                elif entry.is_dir(follow_symlinks=False):
                    total += _calculate_dir_size_bytes(Path(entry.path))
            except Exception:
                continue
    except Exception:
        pass
    return total


class MetricsManager:
    def __init__(self, history_points: int = 120) -> None:
        self.history_len = history_points
        self.timestamps: deque = deque(maxlen=history_points)
        self.cpu_history: deque = deque(maxlen=history_points)
        self.ram_history: deque = deque(maxlen=history_points)
        self.pal_ram_history: deque = deque(maxlen=history_points)
        self.fps_history: deque = deque(maxlen=history_points)
        self.history_samples: deque = deque(maxlen=history_points)

        self.peak_cpu: float = 0.0
        self.peak_mem_mb: int = 0
        self.peak_players: int = 0

        self._task: Optional[asyncio.Task] = None
        self._running: bool = False
        self.start_time: float = time.time()

        self._metrics_lock = threading.Lock()
        self._last_pal_metrics: Dict[str, Any] = {}
        self._last_collected_at: float = 0.0

        self._last_cg_cpu_ns: Optional[int] = None
        self._last_cg_cpu_time: Optional[float] = None
        self._cached_disk_info: Dict[str, Any] = {}
        self._last_disk_calc_time: float = 0.0

        # Red (RX/TX)
        self.net_history: deque = deque(maxlen=360)
        self._net_lock = threading.Lock()
        self._net_last: Optional[Any] = None
        self._net_last_ts: float = 0.0
        self._net_start: Optional[Any] = None
        self._net_peak_rx: float = 0.0
        self._net_peak_tx: float = 0.0
        self._net_rx_bps: float = 0.0
        self._net_tx_bps: float = 0.0
        self._net_source: str = "app_http"
        self._net_interface: str = "asgi"

        self._app_traffic_lock = threading.Lock()
        self._app_rx_bytes: int = 0
        self._app_tx_bytes: int = 0

    def start(self) -> None:
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._poll_loop())

    def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()

    async def _poll_loop(self) -> None:
        psutil.cpu_percent(interval=None)
        while self._running:
            try:
                await self.collect_snapshot()
                await asyncio.to_thread(self._sample_network)
            except asyncio.CancelledError:
                break
            except Exception:
                pass
            await asyncio.sleep(2)

    # Tráfico HTTP/WS en memoria
    def record_app_traffic(self, rx_bytes: int = 0, tx_bytes: int = 0) -> None:
        rx = int(rx_bytes) if rx_bytes and rx_bytes > 0 else 0
        tx = int(tx_bytes) if tx_bytes and tx_bytes > 0 else 0
        if rx == 0 and tx == 0:
            return
        with self._app_traffic_lock:
            self._app_rx_bytes += rx
            self._app_tx_bytes += tx

    def get_app_traffic_totals(self) -> Tuple[int, int]:
        with self._app_traffic_lock:
            return self._app_rx_bytes, self._app_tx_bytes

    def reset_app_traffic(self) -> None:
        with self._app_traffic_lock:
            self._app_rx_bytes = 0
            self._app_tx_bytes = 0

    def _reset_network_series_locked(self, source: str, interface: str) -> None:
        self._net_source = source
        self._net_interface = interface
        self._net_start = None
        self._net_last = None
        self._net_last_ts = 0.0
        self._net_peak_rx = 0.0
        self._net_peak_tx = 0.0
        self._net_rx_bps = 0.0
        self._net_tx_bps = 0.0
        self.net_history.clear()

    def _resolve_network_counters(self) -> Tuple[str, str, Any]:
        mode = settings.net_metrics_mode
        requested_iface = settings.net_interface
        app_rx, app_tx = self.get_app_traffic_totals()
        app_counter = SimpleNamespace(
            bytes_recv=app_rx, bytes_sent=app_tx, errin=0, errout=0, dropin=0, dropout=0
        )

        if mode == "app_http":
            return "app_http", "asgi", app_counter

        pernic: Dict[str, Any] = {}
        try:
            raw_pernic = psutil.net_io_counters(pernic=True)
            if isinstance(raw_pernic, dict):
                pernic = raw_pernic
        except Exception:
            pernic = {}

        if requested_iface:
            cnt, matched = _aggregate_nic_counters(pernic, interface=requested_iface)
            if cnt is not None and matched:
                if mode == "host_nic":
                    return "host_nic", matched, cnt
                if mode == "container_nic" or _is_running_in_docker():
                    return "container_nic", matched, cnt
                return "host_nic", matched, cnt
            return "app_http", "asgi", app_counter

        if mode == "host_nic":
            cnt, matched = _aggregate_nic_counters(pernic, interface=None)
            return ("host_nic", matched, cnt) if (cnt is not None and matched) else ("app_http", "asgi", app_counter)

        if mode == "container_nic" or _is_isolated_container_network(pernic):
            cnt, matched = _aggregate_nic_counters(pernic, interface=None)
            if cnt is not None and matched:
                return "container_nic", matched, cnt

        return "app_http", "asgi", app_counter

    def _sample_network(self) -> None:
        source, interface, counters = self._resolve_network_counters()
        if counters is None:
            return
        now = time.time()
        with self._net_lock:
            if source != self._net_source or interface != self._net_interface:
                self._reset_network_series_locked(source, interface)
            if self._net_start is None:
                self._net_start = (
                    SimpleNamespace(bytes_recv=0, bytes_sent=0) if source == "app_http" else counters
                )
            if self._net_last is not None and now > self._net_last_ts:
                dt = now - self._net_last_ts
                self._net_rx_bps = max(0.0, (counters.bytes_recv - self._net_last.bytes_recv) / dt)
                self._net_tx_bps = max(0.0, (counters.bytes_sent - self._net_last.bytes_sent) / dt)
                self._net_peak_rx = max(self._net_peak_rx, self._net_rx_bps)
                self._net_peak_tx = max(self._net_peak_tx, self._net_tx_bps)
                self.net_history.append({
                    "timestamp": time.strftime("%H:%M:%S"),
                    "rx_bps": round(self._net_rx_bps, 1),
                    "tx_bps": round(self._net_tx_bps, 1),
                })
            self._net_last = counters
            self._net_last_ts = now

    @staticmethod
    def _network_source_label(source: str, interface: str) -> str:
        if source == "container_nic":
            return f"Contenedor ({interface})"
        if source == "host_nic":
            return f"Host ({interface})"
        return "Panel HTTP/WS (solo app)"

    def get_network_stats(self) -> Dict[str, Any]:
        now = time.time()
        needs_sample = self._net_last is None or (now - self._net_last_ts >= 1.0)
        if not needs_sample:
            mode = settings.net_metrics_mode
            if mode in ("app_http", "container_nic", "host_nic") and self._net_source != mode:
                needs_sample = True
            elif settings.net_interface and settings.net_interface.lower() != self._net_interface.lower():
                needs_sample = True
        if needs_sample:
            self._sample_network()

        app_rx, app_tx = self.get_app_traffic_totals()
        with self._net_lock:
            source = self._net_source
            interface = self._net_interface
            start = self._net_start
            last = self._net_last
            if source == "app_http":
                total_rx, total_tx = app_rx, app_tx
            else:
                total_rx = max(0, last.bytes_recv - start.bytes_recv) if (start and last) else 0
                total_tx = max(0, last.bytes_sent - start.bytes_sent) if (start and last) else 0
            samples = list(self.net_history)
            rx_bps, tx_bps = self._net_rx_bps, self._net_tx_bps
            peak_rx, peak_tx = self._net_peak_rx, self._net_peak_tx
            errors = int((getattr(last, "errin", 0) or 0) + (getattr(last, "errout", 0) or 0)) if last else 0
            drops = int((getattr(last, "dropin", 0) or 0) + (getattr(last, "dropout", 0) or 0)) if last else 0

        avg_rx = sum(s["rx_bps"] for s in samples) / len(samples) if samples else 0.0
        avg_tx = sum(s["tx_bps"] for s in samples) / len(samples) if samples else 0.0
        return {
            "source": source,
            "source_label": self._network_source_label(source, interface),
            "interface": interface,
            "scope": "app" if source in ("app_http", "container_nic") else "host",
            "rx_bps": round(rx_bps, 1),
            "tx_bps": round(tx_bps, 1),
            "peak_rx_bps": round(peak_rx, 1),
            "peak_tx_bps": round(peak_tx, 1),
            "avg_rx_bps": round(avg_rx, 1),
            "avg_tx_bps": round(avg_tx, 1),
            "total_rx_bytes": int(total_rx),
            "total_tx_bytes": int(total_tx),
            "app_http_rx_bytes": int(app_rx),
            "app_http_tx_bytes": int(app_tx),
            "errors": errors,
            "drops": drops,
            "history": samples,
        }

    def _get_pal_proc_metrics(self) -> Dict[str, float]:
        from app.core.process_manager import process_manager
        pid = process_manager.get_server_pid()
        if not pid:
            return {"cpu": 0.0, "ram_bytes": 0, "ram_gb": 0.0}
        try:
            proc = psutil.Process(pid)
            cpu = proc.cpu_percent(interval=None)
            rss = proc.memory_info().rss
            for child in proc.children(recursive=True):
                try:
                    cpu += child.cpu_percent(interval=None)
                    rss += child.memory_info().rss
                except Exception:
                    pass
            return {"cpu": round(cpu, 1), "ram_bytes": rss, "ram_gb": round(rss / (1024**3), 2)}
        except Exception:
            return {"cpu": 0.0, "ram_bytes": 0, "ram_gb": 0.0}

    def _get_disk_metrics_sync(self) -> Dict[str, Any]:
        now = time.time()
        if self._cached_disk_info and (now - self._last_disk_calc_time < 60.0):
            return self._cached_disk_info
        try:
            free_bytes = 0
            try:
                free_bytes = psutil.disk_usage(str(settings.palworld_data_dir)).free
            except Exception:
                free_bytes = 50 * (1024**3)

            used_bytes = settings.get_app_disk_usage_bytes()
            configured_limit = get_configured_disk_limit_bytes()
            effective_total = min(configured_limit, used_bytes + free_bytes) if configured_limit else (used_bytes + free_bytes)
            if effective_total <= 0:
                effective_total = 10 * (1024**3)

            pct = round((used_bytes / effective_total) * 100, 1)
            result = {
                "disk_total_gb": round(effective_total / (1024**3), 1),
                "disk_used_gb": round(used_bytes / (1024**3), 2),
                "disk_used_mb": int(used_bytes / (1024**2)),
                "disk_limit_mb": int(effective_total / (1024**2)),
                "disk_free_mb": int(free_bytes / (1024**2)),
                "disk_percent": pct,
                "disk_quota_gb": settings.disk_quota_gb,
            }
            self._cached_disk_info = result
            self._last_disk_calc_time = now
            return result
        except Exception:
            return self._cached_disk_info or {
                "disk_total_gb": 50.0,
                "disk_used_gb": 0.0,
                "disk_used_mb": 0,
                "disk_limit_mb": 51200,
                "disk_free_mb": 51200,
                "disk_percent": 0.0,
                "disk_quota_gb": settings.disk_quota_gb,
            }

    async def collect_snapshot(self) -> Dict[str, Any]:
        from app.core.process_manager import process_manager

        def _gather_sys() -> Tuple[float, int, int, Dict[str, Any], Dict[str, float]]:
            now_inner = time.time()
            cores = get_container_cpu_cores()
            cg_cpu_ns = get_cgroup_cpu_usage_ns()
            cpu_val = 0.0
            if cg_cpu_ns is not None:
                if self._last_cg_cpu_ns is not None and self._last_cg_cpu_time is not None:
                    delta_ns = cg_cpu_ns - self._last_cg_cpu_ns
                    delta_t = now_inner - self._last_cg_cpu_time
                    if delta_t > 0.1 and delta_ns >= 0:
                        cpu_val = round(min(100.0, max(0.0, (delta_ns / 1e9) / (delta_t * cores) * 100.0)), 1)
                self._last_cg_cpu_ns = cg_cpu_ns
                self._last_cg_cpu_time = now_inner
            else:
                pal_p = self._get_pal_proc_metrics()
                try:
                    panel_cpu = psutil.Process().cpu_percent(interval=None)
                except Exception:
                    panel_cpu = 0.0
                cpu_val = round(min(100.0, max(0.0, (pal_p.get("cpu", 0.0) + panel_cpu) / cores)), 1)

            cg_lim = get_cgroup_memory_limit()
            cg_use = get_cgroup_memory_usage()
            ram_total = cg_lim if (cg_lim and cg_lim > 0) else psutil.virtual_memory().total
            ram_used = cg_use if (cg_use is not None and cg_use > 0) else get_container_process_ram_bytes()
            return cpu_val, ram_used, ram_total, self._get_disk_metrics_sync(), self._get_pal_proc_metrics()

        cpu, ram_used, ram_total, disk_info, pal_proc = await asyncio.to_thread(_gather_sys)
        status = process_manager.get_status()
        if status == "OFFLINE":
            cpu = min(cpu, 0.5)

        ram_pct = round((ram_used / max(1, ram_total)) * 100, 1)
        server_fps = 0.0
        server_uptime = 0
        if status == "RUNNING":
            api_metrics = await pal_api_client.get_metrics()
            if api_metrics:
                server_fps = float(api_metrics.get("serverfps", 0.0))
                server_uptime = int(api_metrics.get("uptime", 0) or 0)

        now = time.time()
        time_label = time.strftime("%H:%M:%S")
        uptime_seconds = int(now - process_manager.started_at) if (process_manager.started_at and status == "RUNNING") else server_uptime
        days, rem = divmod(uptime_seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        uptime_formatted = f"{days}d {hours:02d}h {minutes:02d}m {seconds:02d}s" if days > 0 else f"{hours:02d}h {minutes:02d}m {seconds:02d}s"

        mem_used_mb = int(ram_used / (1024**2))
        mem_assigned_mb = int(ram_total / (1024**2))
        online_players_count = 0
        try:
            from app.core.player_manager import player_manager
            online_players_count = len(player_manager._current_online)
        except Exception:
            pass

        with self._metrics_lock:
            if cpu > self.peak_cpu:
                self.peak_cpu = cpu
            if mem_used_mb > self.peak_mem_mb:
                self.peak_mem_mb = mem_used_mb
            if online_players_count > self.peak_players:
                self.peak_players = online_players_count

            snapshot = {
                "timestamp": now,
                "label": time_label,
                "cpu_percent": cpu,
                "app_cpu_percent": cpu,
                "ram_percent": ram_pct,
                "app_ram_percent": ram_pct,
                "memory_mb": mem_used_mb,
                "assigned_memory_mb": mem_assigned_mb,
                "ram_used_gb": round(ram_used / (1024**3), 2),
                "app_ram_gb": round(ram_used / (1024**3), 2),
                "ram_total_gb": round(ram_total / (1024**3), 2),
                "pal_cpu_percent": pal_proc["cpu"],
                "pal_ram_gb": pal_proc["ram_gb"],
                "panel_cpu_percent": round(max(0.0, cpu - (pal_proc["cpu"] / max(0.1, get_container_cpu_cores()))), 1),
                "panel_ram_gb": round(max(0.0, (ram_used / (1024**3)) - pal_proc["ram_gb"]), 2),
                "server_fps": round(server_fps, 1),
                "disk_total_gb": disk_info["disk_total_gb"],
                "disk_used_gb": disk_info["disk_used_gb"],
                "app_disk_used_gb": disk_info["disk_used_gb"],
                "disk_used_mb": disk_info["disk_used_mb"],
                "disk_limit_mb": disk_info["disk_limit_mb"],
                "disk_free_mb": disk_info["disk_free_mb"],
                "disk_percent": disk_info["disk_percent"],
                "app_disk_percent": disk_info["disk_percent"],
                "disk_quota_gb": settings.disk_quota_gb,
                "online_players": online_players_count,
                "uptime_seconds": uptime_seconds,
                "uptime_formatted": uptime_formatted,
                "num_cores": get_container_cpu_cores(),
                "cpu_limit_cores": get_cgroup_cpu_limit(),
                "limits": {
                    "cpu_limit": get_cgroup_cpu_limit(),
                    "mem_limit_gb": round(ram_total / (1024**3), 2) if get_cgroup_memory_limit() else None,
                    "disk_quota_gb": settings.disk_quota_gb,
                },
            }
            self.timestamps.append(time_label)
            self.cpu_history.append(cpu)
            self.ram_history.append(ram_pct)
            self.pal_ram_history.append(pal_proc["ram_gb"])
            self.fps_history.append(server_fps)
            self.history_samples.append({
                "timestamp": int(now),
                "time_str": time_label,
                "cpu": round(cpu, 1),
                "cpu_percent": round(cpu, 1),
                "ram": round(ram_pct, 1),
                "ram_percent": round(ram_pct, 1),
                "memory_percent": round(ram_pct, 1),
                "memory_mb": mem_used_mb,
                "disk_percent": round(disk_info["disk_percent"], 1),
                "disk_used_mb": round(disk_info["disk_used_mb"], 1),
                "fps": round(server_fps, 1),
                "server_fps": round(server_fps, 1),
                "players": online_players_count,
                "players_online": online_players_count,
            })
            self._last_pal_metrics = snapshot
            self._last_collected_at = now
        return snapshot

    def get_current_metrics(self) -> Dict[str, Any]:
        with self._metrics_lock:
            if self._last_pal_metrics:
                return dict(self._last_pal_metrics)
        cg_limit = get_cgroup_memory_limit()
        if cg_limit and cg_limit > 0:
            host_mem_mb, host_mem_gb = int(cg_limit / (1024**2)), round(cg_limit / (1024**3), 1)
        else:
            vm = psutil.virtual_memory()
            host_mem_mb, host_mem_gb = int(vm.total / (1024**2)), round(vm.total / (1024**3), 1)
        disk_lim_b = get_configured_disk_limit_bytes()
        disk_lim_mb = int(disk_lim_b / (1024**2)) if disk_lim_b else 102400
        return {
            "cpu_percent": 0.0,
            "app_cpu_percent": 0.0,
            "ram_percent": 0.0,
            "app_ram_percent": 0.0,
            "memory_mb": 0,
            "assigned_memory_mb": host_mem_mb,
            "ram_used_gb": 0.0,
            "app_ram_gb": 0.0,
            "ram_total_gb": host_mem_gb,
            "pal_cpu_percent": 0.0,
            "pal_ram_gb": 0.0,
            "panel_cpu_percent": 0.0,
            "panel_ram_gb": 0.0,
            "server_fps": 0.0,
            "disk_total_gb": round(disk_lim_mb / 1024, 1),
            "disk_used_gb": 0.0,
            "app_disk_used_gb": 0.0,
            "disk_used_mb": 0,
            "disk_limit_mb": disk_lim_mb,
            "disk_free_mb": disk_lim_mb,
            "disk_percent": 0.0,
            "app_disk_percent": 0.0,
            "disk_quota_gb": settings.disk_quota_gb,
            "online_players": 0,
            "uptime_seconds": 0,
            "uptime_formatted": "00h 00m 00s",
            "num_cores": get_container_cpu_cores(),
            "cpu_limit_cores": get_cgroup_cpu_limit(),
            "limits": {
                "cpu_limit": get_cgroup_cpu_limit(),
                "mem_limit_gb": round(cg_limit / (1024**3), 2) if cg_limit else None,
                "disk_quota_gb": settings.disk_quota_gb,
            },
        }

    async def get_current_metrics_async(self) -> Dict[str, Any]:
        now = time.time()
        with self._metrics_lock:
            if self._last_pal_metrics and (now - self._last_collected_at < 1.2):
                return dict(self._last_pal_metrics)
        return await self.collect_snapshot()

    def get_chart_data(self) -> Dict[str, Any]:
        with self._metrics_lock:
            return {
                "labels": list(self.timestamps),
                "cpu": list(self.cpu_history),
                "ram": list(self.ram_history),
                "pal_ram": list(self.pal_ram_history),
                "fps": list(self.fps_history),
            }

    def get_history_data(self) -> Dict[str, Any]:
        from app.core.process_manager import process_manager
        curr = self.get_current_metrics()
        with self._metrics_lock:
            samples = list(self.history_samples)
            peak_cpu, peak_mem_mb, peak_players = self.peak_cpu, self.peak_mem_mb, self.peak_players
        avg_cpu = round(sum(s.get("cpu", 0) for s in samples) / max(1, len(samples)), 1) if samples else 0.0
        avg_ram = round(sum(s.get("memory_mb", 0) for s in samples) / max(1, len(samples))) if samples else 0
        uptime_sec = curr.get("uptime_seconds", 0)
        h, m, s = (uptime_sec % 86400) // 3600, (uptime_sec % 3600) // 60, uptime_sec % 60
        mem_mb = curr.get("memory_mb", 0)
        assigned_mb = curr.get("assigned_memory_mb", 8192)
        ram_pct = curr.get("ram_percent", round((mem_mb / max(1, assigned_mb)) * 100, 1))
        return {
            "history": samples,
            "summary": {
                "current_status": process_manager.get_status(),
                "current_cpu": curr.get("cpu_percent", 0.0),
                "peak_cpu": round(peak_cpu, 1),
                "avg_cpu": avg_cpu,
                "current_mem_mb": mem_mb,
                "current_ram_mb": mem_mb,
                "current_ram_percent": ram_pct,
                "ram_percent": ram_pct,
                "peak_mem_mb": peak_mem_mb,
                "peak_ram_mb": peak_mem_mb,
                "avg_mem_mb": avg_ram,
                "avg_ram_mb": avg_ram,
                "assigned_mem_mb": assigned_mb,
                "assigned_ram_mb": assigned_mb,
                "disk_used_mb": curr.get("disk_used_mb", 0),
                "disk_limit_mb": curr.get("disk_limit_mb", 102400),
                "disk_free_mb": curr.get("disk_free_mb", 102400),
                "disk_percent": curr.get("disk_percent", 0.0),
                "current_players": curr.get("online_players", 0),
                "peak_players": peak_players,
                "uptime_seconds": uptime_sec,
                "uptime_formatted": curr.get("uptime_formatted", "00h 00m 00s"),
                "uptime_clock": f"{h:02d}:{m:02d}:{s:02d}",
            },
        }

    def reset_history(self) -> None:
        with self._metrics_lock:
            self.history_samples.clear()
            self.timestamps.clear()
            self.cpu_history.clear()
            self.ram_history.clear()
            self.pal_ram_history.clear()
            self.fps_history.clear()
            self.peak_cpu = 0.0
            self.peak_mem_mb = 0
            self.peak_players = 0


metrics_manager = MetricsManager()
