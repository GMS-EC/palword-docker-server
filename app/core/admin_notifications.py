"""Notificaciones administrativas por Telegram y SMTP con historial en SQLite."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Tuple

import httpx

from app.core.mailer import mailer

logger = logging.getLogger("palworldmanager.notifications")

TELEGRAM_META_KEY = "admin_telegram_config"

DEFAULT_TELEGRAM_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "bot_token": "",
    "chat_id": "",
    "notify_crashes": True,
    "notify_security": True,
}


class AdminNotificationsService:
    def _get_db(self):
        from app.core.database import db
        return db

    def get_telegram_raw_config(self) -> Dict[str, Any]:
        db_obj = self._get_db()
        stored = {}
        try:
            if db_obj._initialized or db_obj.db_path.exists():
                val = db_obj.get_meta_json(TELEGRAM_META_KEY, default={})
                if isinstance(val, dict):
                    stored = val
        except Exception as exc:
            logger.debug("No se pudo leer configuración Telegram: %s", exc)

        cfg = dict(DEFAULT_TELEGRAM_CONFIG)
        cfg.update(stored)
        raw_tok = str(cfg.get("bot_token") or "")
        if raw_tok:
            try:
                cfg["bot_token"] = db_obj.decrypt_value(raw_tok)
            except Exception:
                cfg["bot_token"] = ""
        cfg["enabled"] = bool(cfg.get("enabled", False))
        cfg["notify_crashes"] = bool(cfg.get("notify_crashes", True))
        cfg["notify_security"] = bool(cfg.get("notify_security", True))
        return cfg

    def get_telegram_public_config(self) -> Dict[str, Any]:
        cfg = self.get_telegram_raw_config()
        return {
            "enabled": cfg["enabled"],
            "chat_id": cfg["chat_id"],
            "notify_crashes": cfg["notify_crashes"],
            "notify_security": cfg["notify_security"],
            "has_bot_token": bool(cfg.get("bot_token")),
        }

    def save_telegram_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        db_obj = self._get_db()
        current = self.get_telegram_raw_config()

        from app.core.security import validate_telegram_chat_id, validate_telegram_token
        new_tok = payload.get("bot_token")
        plain_tok = current.get("bot_token", "") if (new_tok is None or str(new_tok).strip() == "") else validate_telegram_token(str(new_tok).strip())
        chat_id = validate_telegram_chat_id(str(payload.get("chat_id", current["chat_id"]) or "").strip())

        to_store = {
            "enabled": bool(payload.get("enabled", current["enabled"])),
            "bot_token": db_obj.encrypt_value(plain_tok) if plain_tok else "",
            "chat_id": chat_id,
            "notify_crashes": bool(payload.get("notify_crashes", current["notify_crashes"])),
            "notify_security": bool(payload.get("notify_security", current["notify_security"])),
        }
        db_obj.set_meta_json(TELEGRAM_META_KEY, to_store)
        return self.get_telegram_public_config()

    async def send_telegram(self, text: str, force: bool = False) -> Tuple[bool, str, str]:
        cfg = self.get_telegram_raw_config()
        chat_id = str(cfg.get("chat_id") or "").strip()
        if not force and not cfg.get("enabled"):
            return False, "Telegram está deshabilitado.", chat_id
        bot_token = str(cfg.get("bot_token") or "").strip()
        if not bot_token or not chat_id:
            return False, "Falta Bot Token o Chat ID de Telegram.", chat_id

        from app.core.security import validate_telegram_chat_id, validate_telegram_token
        try:
            bot_token = validate_telegram_token(bot_token)
            chat_id = validate_telegram_chat_id(chat_id)
        except ValueError as exc:
            return False, str(exc), chat_id
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                res = await client.post(url, json={"chat_id": chat_id, "text": text})
            if res.status_code == 200:
                return True, "", chat_id
            detail = ""
            try:
                detail = str(res.json().get("description") or "")
            except Exception:
                detail = ""
            return False, f"Telegram HTTP {res.status_code}: {detail}".strip(), chat_id
        except Exception as exc:
            msg_err = str(exc)
            if bot_token and bot_token in msg_err:
                msg_err = msg_err.replace(bot_token, "[REDACTED]")
            return False, msg_err, chat_id

    async def send_test_smtp(self, recipient: str = "") -> Dict[str, Any]:
        subject = "[Palworld Server Manager] Correo de prueba SMTP"
        body = "Esta es una notificación de prueba enviada desde Palworld Server Manager (SMTP)."
        ok, err, to_addr = await mailer.send_email(subject=subject, body=body, recipient=recipient, force=True)
        self._get_db().append_notification_log(
            channel="smtp",
            recipient=to_addr,
            subject=subject,
            message=body,
            status="sent" if ok else "failed",
            error=err,
        )
        return {"success": ok, "error": err, "recipient": to_addr}

    async def send_test_telegram(self) -> Dict[str, Any]:
        subject = "Prueba Telegram"
        body = "[Palworld Server Manager] Notificación de prueba de Telegram recibida correctamente."
        ok, err, chat_id = await self.send_telegram(body, force=True)
        self._get_db().append_notification_log(
            channel="telegram",
            recipient=chat_id,
            subject=subject,
            message=body,
            status="sent" if ok else "failed",
            error=err,
        )
        return {"success": ok, "error": err, "chat_id": chat_id}

    async def notify_admin(self, subject: str, message: str) -> Dict[str, Any]:
        results: Dict[str, Any] = {}
        if mailer.get_raw_config().get("enabled"):
            ok, err, to_addr = await mailer.send_email(subject=subject, body=message, force=False)
            self._get_db().append_notification_log(
                channel="smtp",
                recipient=to_addr,
                subject=subject,
                message=message,
                status="sent" if ok else "failed",
                error=err,
            )
            results["smtp"] = {"success": ok, "error": err}

        if self.get_telegram_raw_config().get("enabled"):
            ok, err, chat_id = await self.send_telegram(f"{subject}\n\n{message}", force=False)
            self._get_db().append_notification_log(
                channel="telegram",
                recipient=chat_id,
                subject=subject,
                message=message,
                status="sent" if ok else "failed",
                error=err,
            )
            results["telegram"] = {"success": ok, "error": err}
        return results

    def list_logs(self, limit: int = 100) -> List[Dict[str, Any]]:
        return self._get_db().list_notification_logs(limit=limit)

    def clear_logs(self) -> int:
        return self._get_db().clear_notification_logs()


admin_notifications = AdminNotificationsService()
