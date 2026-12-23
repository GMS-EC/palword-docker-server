import os
import sys
import time
import shutil
import asyncio
import socket
import signal
import psutil
import json
from collections import deque
from pathlib import Path
from typing import Set, List, Deque, Dict, Any, Optional
from fastapi import WebSocket

from app.config import settings
from app.core.instance_context import reset_current_instance_id, set_current_instance_id
from app.core.pal_api_client import pal_api_client

class ProcessManager:
    """
    Controlador del ciclo de vida del servidor dedicado de Palworld.
    Maneja la instalación bajo demanda vía SteamCMD, el inicio,
    la detención segura con guardado de mundo, el monitoreo de logs en tiempo real
    vía WebSockets y la ejecución de comandos.
    """
    def __init__(self):
        self.process: Optional[asyncio.subprocess.Process] = None
        self.status: str = "OFFLINE"  # OFFLINE, STARTING, RUNNING, STOPPING, INSTALLING, ERROR
        self.connected_websockets: Set[WebSocket] = set()
        self.log_buffer: Deque[str] = deque(maxlen=1000)
        self._reader_task: Optional[asyncio.Task] = None
        self._log_file_task: Optional[asyncio.Task] = None
        self._install_task: Optional[asyncio.Task] = None
        self._install_process: Optional[asyncio.subprocess.Process] = None
        self._lifecycle_lock: Optional[asyncio.Lock] = None
        self._skip_update_once: bool = False
        self._installing_instance_id: Optional[str] = None
        self._last_install_error: Optional[str] = None
        self.started_at: Optional[float] = None
        self._intentional_stop: bool = False
        self._server_up_detected: bool = False
        self._is_simulation: bool = False
        self._proc_scan_cache: List[psutil.Process] = []
        self._proc_scan_ts: float = 0.0

    def _get_install_dir(self, instance_id: Optional[str] = None) -> Path:
        """Resuelve el directorio de instalación de binarios de Palworld."""
        from app.core.instance_registry import instance_registry
        paths = instance_registry.resolve_paths(instance_id)
        return paths.get("palworld_data_dir", settings.palworld_data_dir)

    def _get_lifecycle_lock(self) -> asyncio.Lock:
        if self._lifecycle_lock is None:
            self._lifecycle_lock = asyncio.Lock()
        return self._lifecycle_lock

    def is_installed(self, instance_id: Optional[str] = None) -> bool:
        """Verifica si los binarios del servidor de Palworld están instalados."""
        data_dir = self._get_install_dir(instance_id)
        server_sh = data_dir / "PalServer.sh"
        shipping_bin = data_dir / "Pal" / "Binaries" / "Linux" / "PalServer-Linux-Shipping"
        return (server_sh.is_file() and server_sh.stat().st_size > 0) or (shipping_bin.is_file() and shipping_bin.stat().st_size > 0)

    def is_installing(self) -> bool:
        """Retorna True si existe una descarga/instalación de SteamCMD en curso."""
        if self._install_task is not None and not self._install_task.done():
            return True
        return self.status == "INSTALLING"

    def _get_all_pal_processes(self, *, force_refresh: bool = False) -> List[psutil.Process]:
        """Obtiene todos los objetos psutil.Process activos pertenecientes al servidor de Palworld y sus subprocesos."""
        now_mono = time.monotonic()
        if not force_refresh and self._proc_scan_ts > 0.0 and (now_mono - self._proc_scan_ts) < 1.0:
            return list(self._proc_scan_cache)

        found_procs: Dict[int, psutil.Process] = {}

        # 1. Proceso principal manejado y su árbol completo de hijos
        if self.process and self.process.pid:
            try:
                main_p = psutil.Process(self.process.pid)
                if main_p.is_running() and main_p.status() != psutil.STATUS_ZOMBIE:
                    found_procs[main_p.pid] = main_p
                    for child in main_p.children(recursive=True):
                        try:
                            if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                                found_procs[child.pid] = child
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            pass
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        # 2. Escaneo global para detectar procesos huérfanos o binarios nativos (PalServer-Linux-Shipping, etc.)
        try:
            for p in psutil.process_iter(['pid', 'name', 'cmdline', 'status']):
                try:
                    if p.info.get('status') == psutil.STATUS_ZOMBIE:
                        continue
                    pid = p.info.get('pid')
                    if not pid or pid == os.getpid() or pid in found_procs:
                        continue

                    name = (p.info.get('name') or '').lower()
                    if name in ('python', 'python.exe', 'python3', 'uvicorn', 'systemd', 'init'):
                        continue

                    cmdline_list = p.info.get('cmdline') or []
                    cmdline = ' '.join(cmdline_list).lower()

                    # Proteger el propio panel web de FastAPI / Uvicorn
                    if 'uvicorn' in cmdline or 'app.main:app' in cmdline:
                        continue

                    is_pal = (
                        'palserver' in name or
                        'palserver-linux-shipping' in name or
                        'palserver-linux-test' in name or
                        'palserver.sh' in cmdline or
                        'palserver-linux-shipping' in cmdline or
                        'pal/binaries/linux' in cmdline
                    )
                    if is_pal:
                        found_procs[pid] = p
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception:
            pass

        result = list(found_procs.values())
        self._proc_scan_cache = result
        self._proc_scan_ts = time.monotonic()
        return result

    def _is_pal_process_running(self) -> bool:
        """Verifica si existe algún proceso del servidor de Palworld activo en el sistema."""
        return len(self._get_all_pal_processes()) > 0

    def get_server_pid(self) -> Optional[int]:
        """Retorna el PID del proceso de Palworld más relevante (priorizando el binario nativo PalServer-Linux-Shipping)."""
        procs = self._get_all_pal_processes()
        for p in procs:
            try:
                name = p.name().lower()
                cmdline = ' '.join(p.cmdline()).lower()
                if 'palserver-linux-shipping' in name or 'palserver-linux-shipping' in cmdline:
                    return p.pid
            except Exception:
                pass

        if procs:
            return procs[0].pid

        if self.process and self.process.returncode is None:
            return self.process.pid

        return None

    def get_status(self, instance_id: Optional[str] = None) -> str:
        from app.core.instance_registry import resolve_instance_id, resolve_runtime
        iid = resolve_instance_id(instance_id)

        if self.is_installing():
            if self._installing_instance_id is None or self._installing_instance_id == iid:
                return "INSTALLING"

        if iid != "main":
            rt = resolve_runtime(iid)
            if rt is not None:
                if rt.status in ("INSTALLING", "STOPPING", "ERROR"):
                    return rt.status
                is_running = self._is_pal_process_running()
                if rt.status in ("STARTING", "RUNNING"):
                    if not is_running:
                        rt.status = "OFFLINE"
                        return "OFFLINE"
                    return rt.status
                return rt.status
            return "OFFLINE"

        if self.status in ("INSTALLING", "STOPPING", "ERROR"):
            return self.status

        is_running = self._is_pal_process_running()

        if self.status == "STARTING":
            if not is_running:
                self.status = "OFFLINE"
                return "OFFLINE"
            return "STARTING"

        if not is_running:
            self.status = "OFFLINE"
            return "OFFLINE"

        if self.status == "OFFLINE":
            self.status = "RUNNING"
            return "RUNNING"

        return self.status

    _SENTRY_CURL_PREFIXES = (
        "*   Trying ",
        "* Connected to ",
        "* ALPN:",
        "*  CAfile:",
        "*  CApath:",
        "* SSL connection ",
        "* Server certificate:",
        "*  subject:",
        "*  start date:",
        "*  expire date:",
        "*  subjectAltName:",
        "*  issuer:",
        "*  SSL certificate verify",
        "* Using HTTP2",
        "* Copying HTTP/2",
        "* h2h3 ",
        "* Using Stream ID:",
        "* We are completely uploaded",
        "* old SSL session ID",
        "* Found bundle for host:",
        "* Re-using existing connection",
        "* Connection #",
        "> POST /api/",
        "Host: o1291919.ingest.us.sentry.io",
        "user-agent: sentry.native.unreal",
        "accept: */*",
        "x-sentry-auth:",
        "content-type:application/x-sentry-envelope",
        "content-length:",
        "< HTTP/2 ",
        "< server: nginx",
        "< date: ",
        "< content-type: application/json",
        "< content-length: ",
        "< retry-after: ",
        "< x-sentry-",
        "< vary: origin",
        "< access-control-",
        "< cross-origin-resource-policy:",
        "< strict-transport-security:",
        "< via: 1.1 google",
        "< alt-svc: h3=",
    )

    @classmethod
    def _is_sentry_curl_noise(cls, line: str) -> bool:
        """Detecta trazas HTTP/cURL ruidosas emitidas por Sentry dentro de PalServer."""
        stripped = line.strip()
        if stripped in ("<", ">", "*", "{}"):
            return True
        if "ingest.us.sentry.io" in line or "sentry.native.unreal" in line:
            return True
        if "Sentry dropped data due to a quota or internal rate limit" in line:
            return True
        if stripped.startswith("{}") and "Connection #" in line:
            return True
        if stripped.startswith(("x-sentry-", "X-Sentry-")):
            return True
        return line.startswith(cls._SENTRY_CURL_PREFIXES)

    async def broadcast_log(self, message: str) -> None:
        """Añade un log al buffer y lo difunde a todos los clientes web conectados."""
        clean_line = message.rstrip("\r\n")
        if not clean_line:
            return

        # Filtrar consultas periódicas de telemetría REST API para no saturar la consola del servidor
        if "REST accessed endpoint" in clean_line:
            return

        # Filtrar trazas verbosas de cURL/Sentry del binario oficial de Palworld (ej. HTTP 429 en ingest.us.sentry.io)
        if self._is_sentry_curl_noise(clean_line):
            return

        self.log_buffer.append(clean_line)
        dead_ws = set()
        payload = json.dumps({"type": "log", "data": clean_line})
        for ws in self.connected_websockets:
            try:
                await ws.send_text(payload)
            except Exception:
                dead_ws.add(ws)
        self.connected_websockets.difference_update(dead_ws)

    async def broadcast_status(self, new_status: str, instance_id: Optional[str] = None) -> None:
        """Difunde una actualización de estado del servidor a todos los WebSockets conectados."""
        from app.core.instance_registry import resolve_runtime
        self.status = new_status
        rt = resolve_runtime(instance_id)
        if rt is not None:
            rt.status = new_status
        payload = json.dumps({
            "type": "status",
            "status": new_status,
            "is_installed": self.is_installed(instance_id),
        })
        dead_ws = set()
        for ws in self.connected_websockets:
            try:
                await ws.send_text(payload)
            except Exception:
                dead_ws.add(ws)
        self.connected_websockets.difference_update(dead_ws)

    async def is_server_ready(self) -> bool:
        """Comprueba si el servidor Palworld ya terminó de cargar el mundo."""
        # 1. Comprobar REST API (/v1/api/info)
        info = await pal_api_client.get_server_info()
        if info:
            return True

        # 2. Comprobar conexión RCON
        if settings.rcon_enabled:
            ok = await pal_api_client.rcon.connect(timeout=1.5)
            if ok:
                return True

        # 3. Comprobar puerto UDP del juego
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            s.connect(("127.0.0.1", settings.server_port))
            s.close()
        except Exception:
            pass

        return False

    async def _watch_server_readiness(self):
        """Monitorea el arranque del servidor hasta que esté completamente listo para jugar."""
        await self.broadcast_log("[Palworld Server] Servidor en proceso de inicialización. Cargando mundo y recursos...")
        start_time = time.time()
        # Tiempo máximo de espera 15 minutos
        timeout = 900

        while time.time() - start_time < timeout:
            managed_alive = self.process is not None and self.process.returncode is None
            if not managed_alive and not self._is_pal_process_running():
                if not self._intentional_stop:
                    await self.broadcast_log("[Palworld Server] [AVISO] El proceso del servidor se cerró durante el arranque.")
                self.status = "OFFLINE"
                await self.broadcast_status("OFFLINE")
                return

            if await self.is_server_ready():
                self.status = "RUNNING"
                self._server_up_detected = True
                await self.broadcast_status("RUNNING")
                await self.broadcast_log("========================================================================")
                await self.broadcast_log("  PALWORLD DEDICATED SERVER 100% ONLINE Y DISPONIBLE PARA CONEXIONES  ")
                await self.broadcast_log(f"  Puerto de Juego: {settings.server_port} (UDP) | RCON: {settings.rcon_port} | REST API: {settings.rest_api_port}")
                await self.broadcast_log("========================================================================")

                # Disparar webhook de inicio completado
                try:
                    from app.core.webhook_manager import webhook_manager
                    await webhook_manager.notify_started()
                except Exception as e:
                    print(f"[Webhook] Error al enviar notificación de inicio: {e}")
                return

            await asyncio.sleep(4)

        if self.status == "STARTING":
            # Si el proceso sigue vivo tras el timeout, asumir RUNNING
            self.status = "RUNNING"
            await self.broadcast_status("RUNNING")
            await self.broadcast_log("[Palworld Server] Tiempo de arranque completado. Servidor en línea.")

    async def _read_stream(self, stream):
        """Lee el stdout del proceso y lo difunde en tiempo real."""
        try:
            while stream and not stream.at_eof():
                line = await stream.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace")
                await self.broadcast_log(decoded)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            await self.broadcast_log(f"[Sistema] Error leyendo stdout del servidor: {e}")

    async def _tail_log_file(self):
        """Monitorea el archivo de log nativo de Palworld."""
        log_path = settings.log_file
        # Esperar hasta que se cree el archivo de log
        for _ in range(60):
            if log_path.exists():
                break
            await asyncio.sleep(2)

        if not log_path.exists():
            return

        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(0, os.SEEK_END)
                while self.status in ("STARTING", "RUNNING"):
                    line = f.readline()
                    if line:
                        await self.broadcast_log(f"[PalLog] {line}")
                    else:
                        await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def start_server(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Inicia el servidor Palworld Dedicated Server, instalando automáticamente vía SteamCMD si falta PalServer.sh."""
        from app.core.instance_registry import resolve_instance_id
        iid = resolve_instance_id(instance_id)

        if self.is_installing():
            return {
                "success": True,
                "status": "INSTALLING",
                "installing": True,
                "already_installing": True,
                "message": "La instalación de Palworld vía SteamCMD ya está en progreso. El servidor arrancará automáticamente al finalizar.",
            }

        current = self.get_status(iid)
        if current in ("RUNNING", "STARTING"):
            return {"success": False, "message": f"El servidor ya se encuentra en estado {current}."}

        if self._is_pal_process_running():
            return {"success": False, "message": "Ya existe una instancia de Palworld en ejecución en el sistema."}

        if not self.is_installed(iid):
            self._installing_instance_id = iid
            self._last_install_error = None
            await self.broadcast_status("INSTALLING", instance_id=iid)
            await self.broadcast_log(
                "[Palworld Server] Binarios del servidor no encontrados (PalServer.sh). "
                "Iniciando instalación automática vía SteamCMD (AppID 2394010)..."
            )
            self._install_task = asyncio.create_task(
                self._install_and_start_background(instance_id=iid, validate=True)
            )
            return {
                "success": True,
                "status": "INSTALLING",
                "installing": True,
                "message": "Instalando servidor de Palworld vía SteamCMD (2394010). Se iniciará automáticamente al completar.",
            }

        return await self._launch_installed_server(instance_id=iid)

    async def _install_and_start_background(self, instance_id: Optional[str] = None, validate: bool = True) -> None:
        """Ejecuta SteamCMD en segundo plano y arranca el servidor automáticamente al terminar con éxito."""
        tok = set_current_instance_id(instance_id) if instance_id else None
        try:
            install_res = await self._run_steamcmd_install(validate=validate, instance_id=instance_id)
            if install_res.get("success") and self.is_installed(instance_id):
                await self.broadcast_log(
                    "[Palworld Server] Instalación completada correctamente. "
                    "Iniciando servidor con la configuración guardada en PalWorldSettings.ini..."
                )
                self._installing_instance_id = None
                self._install_task = None
                self._skip_update_once = True
                start_res = await self._launch_installed_server(instance_id=instance_id)
                if not start_res.get("success"):
                    err_msg = start_res.get("message") or "No se pudo arrancar el servidor tras la instalación."
                    self._last_install_error = err_msg
                    await self.broadcast_log(f"[Palworld Server] [ERROR] {err_msg}")
                    await self.broadcast_status("ERROR", instance_id=instance_id)
            else:
                err_msg = install_res.get("message") or "La instalación con SteamCMD no generó PalServer.sh."
                self._last_install_error = err_msg
                await self.broadcast_log(f"[SteamCMD] [ERROR] Instalación fallida: {err_msg}")
                self._installing_instance_id = None
                self._install_task = None
                await self.broadcast_status("ERROR", instance_id=instance_id)
        except Exception as exc:
            self._last_install_error = str(exc)
            await self.broadcast_log(f"[SteamCMD] [ERROR] Fallo inesperado durante la instalación automática: {exc}")
            self._installing_instance_id = None
            self._install_task = None
            await self.broadcast_status("ERROR", instance_id=instance_id)
        finally:
            if tok is not None:
                reset_current_instance_id(tok)

    async def _launch_installed_server(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Lanza el binario instalado de Palworld respetando PalWorldSettings.ini y la configuración de la instancia."""
        from app.core.instance_registry import resolve_runtime
        rt = resolve_runtime(instance_id)
        data_dir = self._get_install_dir(instance_id)

        self.status = "STARTING"
        self._intentional_stop = False
        self._server_up_detected = False
        self.started_at = time.time()
        await self.broadcast_status("STARTING", instance_id=instance_id)

        # En sistemas Linux de producción se utiliza scripts/start.sh o PalServer.sh directamente
        start_script = Path("/home/steam/scripts/start.sh")
        server_sh = data_dir / "PalServer.sh"

        cmd: List[str] = []
        cwd = str(data_dir)

        if start_script.exists():
            cmd = ["/bin/bash", str(start_script)]
        elif server_sh.exists():
            # Asegurar que PalServer.sh use exec al llamar a PalServer-Linux-Shipping para control limpio de señales
            try:
                sh_text = server_sh.read_text(encoding="utf-8", errors="ignore")
                if "exec " not in sh_text and "PalServer-Linux-Shipping" in sh_text:
                    patched = sh_text.replace('"$SCRIPT_DIR/Pal/Binaries/Linux/PalServer-Linux-Shipping"', 'exec "$SCRIPT_DIR/Pal/Binaries/Linux/PalServer-Linux-Shipping"')
                    server_sh.write_text(patched, encoding="utf-8")
            except Exception:
                pass

            # Construcción de argumentos dinámicos desde la instancia, PalWorldSettings.ini y runtime_config
            from app.core.pal_settings_manager import pal_settings_manager
            ini = pal_settings_manager.read_settings()
            runtime = settings.runtime_config

            try:
                game_port = int((rt.server_port if rt is not None else None) or ini.get("PublicPort") or settings.server_port or 8211)
            except (TypeError, ValueError):
                game_port = 8211
            if not (1 <= game_port <= 65535):
                game_port = 8211
            try:
                max_p = int((rt.max_players if rt is not None else None) or ini.get("ServerPlayerMaxNum") or settings.max_players or 32)
            except (TypeError, ValueError):
                max_p = 32
            if not (1 <= max_p <= 500):
                max_p = 32
            try:
                q_port = int((rt.query_port if rt is not None else None) or settings.query_port or 27015)
            except (TypeError, ValueError):
                q_port = 27015
            if not (1 <= q_port <= 65535):
                q_port = 27015

            args = [
                str(server_sh),
                f"-port={game_port}",
                f"-players={max_p}",
                f"-queryport={q_port}"
            ]
            if runtime.get("community", False) or str(ini.get("bShowPlayerList", "")).lower() == "true":
                args.append("-publiclobby")
            if runtime.get("multithreading", True):
                args.extend(["-useperfthreads", "-NoAsyncLoadingThread", "-UseMultithreadForDS"])
            pub_ip = str(ini.get("PublicIP", "")).strip()
            import re as _re
            if pub_ip and _re.fullmatch(r"[A-Za-z0-9.:-]{1,64}", pub_ip):
                args.append(f"-publicip={pub_ip}")
            cmd = args
        else:
            # Modo local / Simulación si solo existe el binario shipping sin PalServer.sh
            self._is_simulation = True
            await self.broadcast_log("[Palworld Server] Modo local detectado: PalServer.sh no encontrado en el PATH.")
            self.status = "RUNNING"
            await self.broadcast_status("RUNNING", instance_id=instance_id)
            return {"success": True, "message": "Modo simulación iniciado (entorno de desarrollo local)."}

        proc_kwargs: Dict[str, Any] = {}
        if os.name != "nt":
            proc_kwargs["start_new_session"] = True
        if self._skip_update_once:
            self._skip_update_once = False
            env = os.environ.copy()
            env["SKIP_STEAMCMD_UPDATE"] = "1"
            proc_kwargs["env"] = env

        try:
            await self.broadcast_log(f"[Palworld Server] Lanzando ejecutable del servidor con comando: {' '.join(cmd)}")
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=cwd,
                **proc_kwargs
            )

            self._reader_task = asyncio.create_task(self._read_stream(self.process.stdout))
            self._log_file_task = asyncio.create_task(self._tail_log_file())
            asyncio.create_task(self._watch_server_readiness())

            return {"success": True, "message": "Servidor de Palworld iniciando...", "pid": self.process.pid}
        except Exception as e:
            self.status = "OFFLINE"
            await self.broadcast_status("OFFLINE", instance_id=instance_id)
            await self.broadcast_log(f"[Palworld Server] [ERROR] No se pudo lanzar el servidor: {e}")
            return {"success": False, "message": str(e)}

    async def stop_server(self, grace_seconds: int = 15) -> Dict[str, Any]:
        """Detiene de forma segura y completa el servidor Palworld y todo su árbol de procesos."""
        current = self.get_status()
        if current == "OFFLINE" and not self._is_pal_process_running():
            return {"success": True, "message": "El servidor ya se encuentra detenido."}

        self.status = "STOPPING"
        self._intentional_stop = True
        await self.broadcast_status("STOPPING")

        deadline = time.monotonic() + max(0, grace_seconds)
        if grace_seconds > 0:
            await self.broadcast_log("[Palworld Server] [SEGURIDAD] Guardando estado del mundo (SaveWorld) antes de apagar...")
            try:
                save_ok = await asyncio.wait_for(pal_api_client.save_world(), timeout=4.0)
                if save_ok:
                    await self.broadcast_log("[Palworld Server] Guardado del mundo completado con éxito.")
            except Exception as e:
                await self.broadcast_log(f"[Palworld Server] Aviso durante guardado: {e}")

            # Enviar orden de shutdown vía API / RCON
            try:
                await asyncio.wait_for(
                    pal_api_client.shutdown(wait_seconds=min(grace_seconds, 4), message="El servidor se apagará ahora"),
                    timeout=4.0,
                )
            except Exception:
                pass

            # Esperar brevemente (hasta 3s) a que el servidor atienda el shutdown ordenado
            for _ in range(3):
                if not self._is_pal_process_running():
                    break
                await asyncio.sleep(1)

        # Obtener todos los procesos del árbol de Palworld
        procs = self._get_all_pal_processes()

        if procs:
            if grace_seconds > 0:
                pids_str = ", ".join(str(p.pid) for p in procs)
                await self.broadcast_log(f"[Palworld Server] Solicitando cierre ordenado de {len(procs)} proceso(s) (PIDs: {pids_str})...")

                # Intentar SIGTERM al grupo de procesos en POSIX
                if self.process and self.process.pid and os.name != "nt":
                    try:
                        os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                    except Exception:
                        pass

                for p in procs:
                    try:
                        p.terminate()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass

                rem = max(1.0, deadline - time.monotonic())
                gone, alive = await asyncio.to_thread(psutil.wait_procs, procs, timeout=rem)
            else:
                alive = procs

            # Si quedaron procesos vivos tras el timeout o si es Kill inmediato (grace_seconds == 0)
            if alive:
                alive_pids = ", ".join(str(p.pid) for p in alive)
                await self.broadcast_log(f"[Palworld Server] Forzando cierre inmediato (SIGKILL) de {len(alive)} proceso(s) remanente(s) (PIDs: {alive_pids})...")
                if self.process and self.process.pid and os.name != "nt":
                    try:
                        os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
                    except Exception:
                        pass
                for p in alive:
                    try:
                        p.kill()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                psutil.wait_procs(alive, timeout=3)

        # Limpiar el objeto de proceso asyncio
        if self.process:
            try:
                if self.process.returncode is None:
                    self.process.kill()
                await asyncio.wait_for(self.process.wait(), timeout=1.5)
            except Exception:
                pass
            self.process = None

        if self._reader_task:
            self._reader_task.cancel()
            self._reader_task = None
        if self._log_file_task:
            self._log_file_task.cancel()
            self._log_file_task = None

        # Verificación exhaustiva final de procesos
        remaining = self._get_all_pal_processes()
        if remaining:
            # Reintento final de terminación forzada
            for p in remaining:
                try:
                    p.kill()
                except Exception:
                    pass
            await asyncio.sleep(0.5)
            remaining = self._get_all_pal_processes()

        if remaining:
            self.status = "RUNNING"
            await self.broadcast_status("RUNNING")
            err_pids = ", ".join(str(p.pid) for p in remaining)
            err_msg = f"[Palworld Server] [ERROR] No se pudieron terminar los procesos con PID: {err_pids}."
            await self.broadcast_log(err_msg)
            return {"success": False, "message": err_msg}

        self.status = "OFFLINE"
        self.started_at = None
        await self.broadcast_log("[Palworld Server] Servidor de Palworld detenido exitosamente.")
        await self.broadcast_status("OFFLINE")

        # Notificar por webhook
        try:
            from app.core.webhook_manager import webhook_manager
            await webhook_manager.notify_stopped()
        except Exception:
            pass

        return {"success": True, "message": "Servidor detenido correctamente."}

    async def restart_server(self, grace_seconds: int = 15) -> Dict[str, Any]:
        """Reinicia el servidor."""
        await self.broadcast_log("[Palworld Server] Solicitud de reinicio recibida...")
        await self.stop_server(grace_seconds=grace_seconds)
        await asyncio.sleep(2)
        return await self.start_server()

    async def cancel_install(self) -> None:
        task = self._install_task
        if task is not None and not task.done():
            task.cancel()
        proc = self._install_process
        if proc is not None and proc.returncode is None:
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    if os.name != "nt":
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
                    await proc.wait()
            except Exception:
                pass
        self._install_process = None
        self._install_task = None
        self._installing_instance_id = None

    async def _run_steamcmd_install(self, validate: bool = True, instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Ejecuta SteamCMD (+force_install_dir <ruta> +login anonymous +app_update 2394010 [validate] +quit) emitiendo logs en vivo."""
        install_dir = self._get_install_dir(instance_id)
        install_dir.mkdir(parents=True, exist_ok=True)

        await self.broadcast_log("========================================================================")
        await self.broadcast_log(" INICIANDO DESCARGA / ACTUALIZACIÓN DE PALWORLD SERVER CON STEAMCMD ")
        await self.broadcast_log(f" Ruta de instalación: {install_dir} | AppID: 2394010")
        await self.broadcast_log("========================================================================")

        steamcmd_exe = "/home/steam/steamcmd/steamcmd.sh"
        if not os.path.exists(steamcmd_exe):
            steamcmd_exe = shutil.which("steamcmd") or "steamcmd"

        cmd = [
            steamcmd_exe,
            "+force_install_dir", str(install_dir),
            "+login", "anonymous",
            "+app_update", "2394010",
        ]
        if validate:
            cmd.append("validate")
        cmd.append("+quit")

        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                await self.broadcast_log(f"[SteamCMD] Reintentando descarga e instalación (Intento {attempt}/{max_attempts})...")
                await asyncio.sleep(3)

            try:
                sc_kwargs: Dict[str, Any] = {
                    "stdout": asyncio.subprocess.PIPE,
                    "stderr": asyncio.subprocess.STDOUT,
                }
                if os.name != "nt":
                    sc_kwargs["start_new_session"] = True
                proc = await asyncio.create_subprocess_exec(*cmd, **sc_kwargs)
                self._install_process = proc

                while proc.stdout and not proc.stdout.at_eof():
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    await self.broadcast_log(f"[SteamCMD] {line.decode('utf-8', errors='replace').rstrip()}")

                rc = await proc.wait()
                self._install_process = None
                if rc == 0:
                    await self.broadcast_log("========================================================================")
                    await self.broadcast_log(" INSTALACIÓN DE PALWORLD DEDICATED SERVER FINALIZADA CORRECTAMENTE ")
                    await self.broadcast_log("========================================================================")
                    return {"success": True, "message": "Instalación de Palworld completada con éxito."}

                if attempt < max_attempts:
                    await self.broadcast_log(f"[SteamCMD] Intento {attempt} finalizó con código {rc}. Reintentando automáticamente tras actualización de SteamCMD...")
                    continue

                await self.broadcast_log(f"[SteamCMD] Error: El proceso terminó con código {rc}")
                return {"success": False, "message": f"SteamCMD falló con código {rc}"}
            except FileNotFoundError:
                await self.broadcast_log("[SteamCMD] Binario 'steamcmd' no encontrado en el sistema. Asegúrate de ejecutar dentro del contenedor Docker.")
                return {"success": False, "message": "SteamCMD no encontrado en el sistema."}
            except Exception as e:
                if attempt < max_attempts:
                    await self.broadcast_log(f"[SteamCMD] Excepción en intento {attempt}: {e}. Reintentando...")
                    continue
                await self.broadcast_log(f"[SteamCMD] Error durante la instalación: {e}")
                return {"success": False, "message": str(e)}

        return {"success": False, "message": "Error desconocido en la instalación."}

    async def install_server(self, validate: bool = True, instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Instala o actualiza el servidor Palworld usando SteamCMD (acción manual de admin/owner desde el Hub)."""
        if self.is_installing():
            return {
                "success": False,
                "status": "INSTALLING",
                "message": "Ya hay una instalación o actualización de SteamCMD en progreso.",
            }
        if self.get_status(instance_id) in ("RUNNING", "STARTING"):
            return {"success": False, "message": f"No se puede instalar mientras el servidor está en estado {self.status}."}

        self._installing_instance_id = instance_id
        self._last_install_error = None
        await self.broadcast_status("INSTALLING", instance_id=instance_id)
        try:
            res = await self._run_steamcmd_install(validate=validate, instance_id=instance_id)
            if res.get("success"):
                await self.broadcast_status("OFFLINE", instance_id=instance_id)
            else:
                self._last_install_error = res.get("message")
                await self.broadcast_status("ERROR", instance_id=instance_id)
            return res
        finally:
            self._installing_instance_id = None

process_manager = ProcessManager()
