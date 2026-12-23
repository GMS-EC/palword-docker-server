"""Gestor de jugadores para Palworld respaldado por SQLite con cooldown anti-bloqueo."""

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.core.instance_context import get_current_instance_id
from app.core.pal_api_client import pal_api_client

logger = logging.getLogger("palworldmanager.players")

HISTORY_SAVE_DEBOUNCE_SECONDS = 20
HISTORY_MAX_ENTRIES = 2000
HISTORY_MAX_AGE_DAYS = 365
REMOTE_QUERY_COOLDOWN_SECONDS = 10.0


class PlayerManager:
    def __init__(self) -> None:
        self._player_history: Dict[str, Dict[str, Any]] = {}
        self._current_online: Dict[str, str] = {}
        self._monitor_running: bool = False
        self._monitor_task: Optional[asyncio.Task] = None
        self._history_dirty: bool = False
        self._last_history_save: float = 0.0
        self._cooldown_until: Dict[str, float] = {}

    def _get_db_if_ready(self):
        try:
            from app.core.database import db
            if db._initialized or db.db_path.exists():
                return db
        except Exception:
            pass
        return None

    def _load_history(self, instance_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        iid = instance_id or get_current_instance_id()
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                loaded = db_obj.load_players(iid)
                if iid == "main":
                    self._player_history = loaded
                return loaded
            except Exception:
                pass
        return self._player_history

    def _save_history(self, instance_id: Optional[str] = None) -> None:
        iid = instance_id or get_current_instance_id()
        self._prune_history()
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                db_obj.save_players(iid, self._player_history)
                self._history_dirty = False
                self._last_history_save = time.time()
            except Exception as exc:
                logger.debug("Error guardando historial de jugadores en SQLite: %s", exc)

    def _prune_history(self) -> None:
        cutoff = time.time() - (HISTORY_MAX_AGE_DAYS * 86400)
        pruned = {
            pid: rec
            for pid, rec in self._player_history.items()
            if rec.get("banned") or rec.get("last_ts", rec.get("last_timestamp", 0)) >= cutoff
        }
        if len(pruned) > HISTORY_MAX_ENTRIES:
            ordered = sorted(
                pruned.values(),
                key=lambda r: r.get("last_ts", r.get("last_timestamp", 0)),
                reverse=True,
            )[:HISTORY_MAX_ENTRIES]
            keep_ids = {r.get("steam_id") for r in ordered}
            pruned = {sid: rec for sid, rec in pruned.items() if sid in keep_ids}
        self._player_history = pruned

    def _schedule_save(self, instance_id: Optional[str] = None) -> None:
        self._history_dirty = True
        if time.time() - self._last_history_save >= HISTORY_SAVE_DEBOUNCE_SECONDS:
            self._save_history(instance_id)

    def start_monitor(self) -> None:
        if not self._monitor_running:
            self._monitor_running = True
            self._load_history("main")
            self._monitor_task = asyncio.create_task(self._monitor_loop())

    def stop_monitor(self) -> None:
        self._monitor_running = False
        if self._monitor_task:
            self._monitor_task.cancel()
        if self._history_dirty:
            self._save_history("main")

    async def _monitor_loop(self) -> None:
        from app.core.process_manager import process_manager
        while self._monitor_running:
            try:
                if process_manager.get_status() == "RUNNING":
                    current_players = await self.get_online_players()
                    new_online = {p.get("steam_id") or p.get("name"): p.get("name") for p in current_players}
                    for pid, name in new_online.items():
                        if pid not in self._current_online:
                            try:
                                from app.core.webhook_manager import webhook_manager
                                await webhook_manager.notify_player_join(name)
                            except Exception:
                                pass
                    for pid, name in self._current_online.items():
                        if pid not in new_online:
                            try:
                                from app.core.webhook_manager import webhook_manager
                                await webhook_manager.notify_player_leave(name)
                            except Exception:
                                pass
                    self._current_online = new_online
                else:
                    self._current_online.clear()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Error en monitor de jugadores: %s", exc)
            await asyncio.sleep(10)

    async def get_online_players(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        from app.core.process_manager import process_manager
        iid = instance_id or get_current_instance_id()
        if process_manager.get_status(iid) != "RUNNING":
            return []

        now_mono = time.monotonic()
        if now_mono < self._cooldown_until.get(iid, 0.0):
            return []

        try:
            raw_players = await pal_api_client.get_online_players()
        except Exception as exc:
            self._cooldown_until[iid] = now_mono + REMOTE_QUERY_COOLDOWN_SECONDS
            logger.debug("Error consultando jugadores en %s (cooldown 10s): %s", iid, exc)
            return []

        now_str = datetime.now().strftime("%d/%m/%Y %H:%M")
        now_ts = time.time()
        history_updated = False
        enriched_players: List[Dict[str, Any]] = []

        for p in raw_players or []:
            name = (p.get("name") or "Pal Tamer").strip()
            steam_id = (p.get("steam_id") or p.get("player_uid") or p.get("player_id") or "Desconocido").strip()
            if not name and not steam_id:
                continue
            if steam_id and steam_id != "Desconocido":
                rec = self._player_history.get(steam_id)
                if rec is None:
                    self._player_history[steam_id] = {
                        "name": name,
                        "steam_id": steam_id,
                        "first_seen": now_str,
                        "last_seen": now_str,
                        "last_ts": now_ts,
                        "last_timestamp": now_ts,
                        "banned": False,
                        "level": p.get("level", 1),
                    }
                else:
                    rec["name"] = name
                    rec["last_seen"] = now_str
                    rec["last_ts"] = now_ts
                    rec["last_timestamp"] = now_ts
                    if "level" in p:
                        rec["level"] = p["level"]
                history_updated = True
            enriched_players.append({
                "name": name,
                "player_id": p.get("player_id") or p.get("player_uid") or "-",
                "steam_id": steam_id,
                "ip": p.get("ip", "-"),
                "ping": p.get("ping", 0),
                "level": p.get("level", 1),
                "status": "online",
                "last_seen": now_str,
            })

        if history_updated:
            await asyncio.to_thread(self._schedule_save, iid)
        return enriched_players

    def get_player_history(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return list(self._load_history(instance_id).values())

    async def kick_player(self, player_id: str, reason: str = "Expulsado por el administrador") -> bool:
        return await pal_api_client.kick_player(player_id, message=reason)

    async def ban_player(self, player_id: str, reason: str = "Baneado por el administrador") -> bool:
        ok = await pal_api_client.ban_player(player_id, message=reason)
        if ok and player_id in self._player_history:
            self._player_history[player_id]["banned"] = True
            self._player_history[player_id]["ban_reason"] = reason
            await asyncio.to_thread(self._schedule_save)
        return ok

    async def unban_player(self, player_id: str) -> bool:
        ok = await pal_api_client.unban_player(player_id)
        if player_id in self._player_history:
            self._player_history[player_id]["banned"] = False
            await asyncio.to_thread(self._schedule_save)
        return ok

    async def list_players(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        online = await self.get_online_players(instance_id)
        online_ids = {p.get("steam_id") or p.get("name") for p in online}
        history = self.get_player_history(instance_id)

        players_res = [
            {
                "name": p.get("name", "Pal Tamer"),
                "player_id": p.get("player_id", "-"),
                "steam_id": p.get("steam_id", "-"),
                "is_online": True,
                "level": p.get("level", 1),
                "ping": p.get("ping", 0),
                "ip": p.get("ip", "-"),
                "last_connection": p.get("last_seen", "-"),
            }
            for p in online
        ]
        for h in history:
            sid = h.get("steam_id") or h.get("name")
            if sid not in online_ids and not h.get("banned", False):
                players_res.append({
                    "name": h.get("name", "Pal Tamer"),
                    "player_id": sid,
                    "steam_id": sid,
                    "is_online": False,
                    "level": h.get("level", 1),
                    "ping": 0,
                    "ip": "-",
                    "last_connection": h.get("last_seen", "-"),
                })

        banned_res = [
            {
                "name": h.get("name", "Pal Tamer"),
                "player_id": h.get("steam_id", "-"),
                "steam_id": h.get("steam_id", "-"),
                "reason": h.get("ban_reason", "Baneado por el administrador"),
                "date": h.get("last_seen", "-"),
            }
            for h in history
            if h.get("banned", False)
        ]
        return {"players": players_res, "banned": banned_res, "total": len(players_res)}


player_manager = PlayerManager()
