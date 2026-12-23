"""Registro de auditoría persistido en SQLite por instancia."""

import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.core.instance_context import get_current_instance_id


class ActivityManager:
    """Registra actividades del panel en SQLite con caché acotado en memoria."""

    def __init__(self, max_entries: int = 1500) -> None:
        self.max_entries = max_entries
        self._entries: deque = deque(maxlen=max_entries)

    def _get_db_if_ready(self):
        try:
            from app.core.database import db
            if db._initialized or db.db_path.exists():
                return db
        except Exception:
            pass
        return None

    def log(
        self,
        category: str,
        message: str,
        *,
        action: str = "",
        user: str = "Sistema",
        level: str = "info",
        instance_id: Optional[str] = None,
    ) -> None:
        now = time.time()
        iid = instance_id or get_current_instance_id()
        entry: Dict[str, Any] = {
            "instance_id": iid,
            "timestamp": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
            "datetime": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
            "iso": datetime.now(timezone.utc).isoformat(),
            "created_at": now,
            "category": str(category or "Sistema"),
            "action": str(action or ""),
            "message": str(message or ""),
            "user": str(user or "Sistema"),
            "level": str(level or "info"),
        }
        self._entries.appendleft(entry)
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                db_obj.add_activity_log(entry, instance_id=iid, max_entries=self.max_entries)
            except Exception:
                pass

    def get_recent(
        self,
        limit: int = 50,
        category: Optional[str] = None,
        instance_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        iid = instance_id or get_current_instance_id()
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                rows = db_obj.load_activity_logs(instance_id=iid, category=category, limit=limit)
                for r in rows:
                    r.setdefault("datetime", r.get("timestamp", ""))
                return rows
            except Exception:
                pass
        items = list(self._entries)
        if category:
            cat_low = category.lower()
            items = [e for e in items if str(e.get("category", "")).lower() == cat_low]
        if instance_id:
            items = [e for e in items if e.get("instance_id") == instance_id]
        return items[:limit]

    def clear(self, instance_id: Optional[str] = None) -> int:
        iid = instance_id or get_current_instance_id()
        if instance_id is None:
            self._entries.clear()
        else:
            self._entries = deque(
                [e for e in self._entries if e.get("instance_id") != iid],
                maxlen=self.max_entries,
            )
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                return db_obj.clear_activity_logs(instance_id=iid)
            except Exception:
                return 0
        return 0


activity_manager = ActivityManager()
