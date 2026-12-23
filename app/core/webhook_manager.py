"""Gestor de webhooks multicanal (Discord, Telegram, SMTP) respaldado por SQLite."""

import asyncio
import html
import json
import logging
import os
import smtplib
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional

import httpx

from app.config import settings

logger = logging.getLogger("palworldmanager.webhooks")

DEFAULT_CONFIG: Dict[str, Any] = {
    "connection": {
        "custom_address_enabled": False,
        "display_address": "",
        "display_port": "",
    },
    "discord": {
        "enabled": False,
        "webhook_url": "",
    },
    "telegram": {
        "enabled": False,
        "bot_token": "",
        "chat_id": "",
    },
    "email": {
        "enabled": False,
        "smtp_host": "",
        "smtp_port": 587,
        "smtp_user": "",
        "smtp_password": "",
        "smtp_use_tls": True,
        "from_email": "",
        "to_emails": "",
    },
    "events": {
        "server_start": True,
        "server_stop": True,
        "server_crash": True,
        "backup_created": True,
        "task_executed": True,
        "player_join": True,
        "player_leave": True,
    },
}


class WebhookManager:
    def __init__(self) -> None:
        self.config: Dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))
        self.client = httpx.AsyncClient(timeout=10.0, follow_redirects=False)

    def _get_db_if_ready(self):
        try:
            from app.core.database import db
            if db._initialized or db.db_path.exists():
                return db
        except Exception:
            pass
        return None

    def load_config(self) -> Dict[str, Any]:
        config = json.loads(json.dumps(DEFAULT_CONFIG))
        env_discord = settings.runtime_config.get("discord_webhook_url", "") or os.getenv("DISCORD_WEBHOOK_URL", "")
        if env_discord:
            config["discord"]["webhook_url"] = env_discord
            config["discord"]["enabled"] = True

        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            saved = db_obj.get_meta_json("webhooks_config")
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if k in config and isinstance(v, dict):
                        config[k].update(v)
                    else:
                        config[k] = v
                if config["telegram"].get("bot_token"):
                    config["telegram"]["bot_token"] = db_obj.decrypt_value(str(config["telegram"]["bot_token"]))
                if config["email"].get("smtp_password"):
                    config["email"]["smtp_password"] = db_obj.decrypt_value(str(config["email"]["smtp_password"]))
                if config["discord"].get("webhook_url"):
                    config["discord"]["webhook_url"] = db_obj.decrypt_value(str(config["discord"]["webhook_url"]))
        self.config = config
        self.config["language"] = str(settings.runtime_config.get("discord_language") or self.config.get("language") or "es")
        self.config["server_info"] = self._get_server_info()
        return self.config

    def get_public_config(self) -> Dict[str, Any]:
        cfg = json.loads(json.dumps(self.config))
        discord_url = str(cfg.get("discord", {}).get("webhook_url") or "")
        tg_token = str(cfg.get("telegram", {}).get("bot_token") or "")
        smtp_pwd = str(cfg.get("email", {}).get("smtp_password") or "")
        cfg.setdefault("discord", {})["webhook_url"] = ""
        cfg["discord"]["has_webhook_url"] = bool(discord_url)
        cfg.setdefault("telegram", {})["bot_token"] = ""
        cfg["telegram"]["has_bot_token"] = bool(tg_token)
        cfg.setdefault("email", {})["smtp_password"] = ""
        cfg["email"]["has_smtp_password"] = bool(smtp_pwd)
        return cfg

    def save_config(self, new_config: Dict[str, Any]) -> Dict[str, Any]:
        from app.core.security import (
            reject_header_crlf,
            validate_discord_webhook_url,
            validate_outbound_host,
            validate_telegram_chat_id,
            validate_telegram_token,
        )

        # Hydrate persisted secrets before merging partial patches
        if self._get_db_if_ready() is not None:
            self.load_config()

        # Preserve existing secrets when omitted/empty on save
        prev_discord_url = str(self.config.get("discord", {}).get("webhook_url") or "")
        prev_tg_token = str(self.config.get("telegram", {}).get("bot_token") or "")
        prev_smtp_pwd = str(self.config.get("email", {}).get("smtp_password") or "")

        for section in ("connection", "discord", "telegram", "email", "events"):
            if section in new_config and isinstance(new_config[section], dict):
                self.config.setdefault(section, {}).update(new_config[section])

        disc_in = new_config.get("discord") if isinstance(new_config.get("discord"), dict) else {}
        if "webhook_url" in disc_in:
            raw_url = str(disc_in.get("webhook_url") or "").strip()
            if not raw_url:
                self.config["discord"]["webhook_url"] = prev_discord_url
            else:
                self.config["discord"]["webhook_url"] = validate_discord_webhook_url(raw_url)
                settings.runtime_config["discord_webhook_url"] = self.config["discord"]["webhook_url"]

        tg_in = new_config.get("telegram") if isinstance(new_config.get("telegram"), dict) else {}
        if "bot_token" in tg_in:
            raw_tok = str(tg_in.get("bot_token") or "").strip()
            self.config["telegram"]["bot_token"] = prev_tg_token if not raw_tok else validate_telegram_token(raw_tok)
        if "chat_id" in tg_in:
            self.config["telegram"]["chat_id"] = validate_telegram_chat_id(str(tg_in.get("chat_id") or ""))

        em_in = new_config.get("email") if isinstance(new_config.get("email"), dict) else {}
        if "smtp_password" in em_in and not str(em_in.get("smtp_password") or ""):
            self.config["email"]["smtp_password"] = prev_smtp_pwd
        if em_in.get("smtp_host"):
            host_val, port_val = validate_outbound_host(
                str(em_in.get("smtp_host") or ""),
                int(em_in.get("smtp_port", self.config["email"].get("smtp_port", 587)) or 587),
                resolve_dns=False,
            )
            self.config["email"]["smtp_host"] = host_val
            self.config["email"]["smtp_port"] = port_val
        if "from_email" in em_in:
            self.config["email"]["from_email"] = reject_header_crlf(str(em_in.get("from_email") or ""), "from_email").strip()
        if "to_emails" in em_in:
            self.config["email"]["to_emails"] = reject_header_crlf(str(em_in.get("to_emails") or ""), "to_emails").strip()

        from app.core.database import db
        from app.core.instance_context import get_current_instance_id

        stored = json.loads(json.dumps(self.config))
        if stored["discord"].get("webhook_url"):
            stored["discord"]["webhook_url"] = db.encrypt_value(str(stored["discord"]["webhook_url"]))
        if stored["telegram"].get("bot_token"):
            stored["telegram"]["bot_token"] = db.encrypt_value(str(stored["telegram"]["bot_token"]))
        if stored["email"].get("smtp_password"):
            stored["email"]["smtp_password"] = db.encrypt_value(str(stored["email"]["smtp_password"]))
        db.set_meta_json("webhooks_config", stored)

        if "language" in new_config and new_config["language"]:
            settings.runtime_config["discord_language"] = str(new_config["language"]).strip()

        active_iid = get_current_instance_id()
        if db.get_instance(active_iid) is not None:
            db.save_webhook(
                active_iid,
                {
                    "url": str(self.config["discord"].get("webhook_url") or ""),
                    "enabled": bool(self.config["discord"].get("enabled")),
                    "language": str(settings.runtime_config.get("discord_language") or "es"),
                    "events": self.config.get("events") or {},
                },
            )
        return self.config

    def _get_server_info(self) -> Dict[str, Any]:
        from app.core.instance_registry import instance_registry

        rt = instance_registry.resolve_runtime()
        name = (rt.name if rt is not None else None) or settings.server_name or "Palworld Dedicated Server"
        server_port = rt.server_port if rt is not None else settings.server_port
        inst_pub = (rt.public_address if rt is not None else "").strip()

        if inst_pub:
            return {
                "name": name,
                "port": inst_pub,
                "address": inst_pub,
                "is_custom": True,
            }

        conn_cfg = self.config.get("connection", {})
        custom_enabled = bool(conn_cfg.get("custom_address_enabled", False))
        display_addr = str(conn_cfg.get("display_address", "")).strip()
        display_port = str(conn_cfg.get("display_port", "")).strip()

        if custom_enabled and display_addr:
            full_addr = f"{display_addr}:{display_port}" if display_port else display_addr
            port_str = f"{display_port} UDP" if display_port else display_addr
        else:
            full_addr = f"127.0.0.1:{server_port}"
            port_str = f"{server_port} UDP"

        return {
            "name": name,
            "port": port_str,
            "address": full_addr,
            "is_custom": custom_enabled and bool(display_addr),
        }

    def _build_default_fields(self, event_type: str) -> List[Dict[str, Any]]:
        info = self._get_server_info()
        labels = {
            "server_stop": "Detenido",
            "server_crash": "Caída / Error",
            "STARTING": "Iniciando...",
            "backup_created": "Backup OK",
            "player_join": "Domador Conectado",
            "player_leave": "Domador Desconectado",
            "test": "Canal Verificado",
        }
        fields = [
            {"name": "Servidor", "value": f"`{info['name']}`", "inline": True},
            {"name": "Conexión" if info["is_custom"] else "Puerto", "value": f"`{info['address'] if info['is_custom'] else info['port']}`", "inline": True},
            {"name": "Estado", "value": labels.get(event_type, "En Línea"), "inline": True},
        ]
        return fields

    async def send_discord(self, title: str, message: str, color: int = 0x388BFD, fields: Optional[List[Dict[str, Any]]] = None) -> None:
        from app.core.security import validate_discord_webhook_url
        cfg = self.config.get("discord", {})
        url = cfg.get("webhook_url", "").strip() or settings.runtime_config.get("discord_webhook_url", "")
        if not url:
            raise ValueError("URL de Discord Webhook no configurada")
        safe_url = validate_discord_webhook_url(url)
        embed = {
            "title": title,
            "description": message,
            "color": color,
            "fields": fields if fields is not None else self._build_default_fields("info"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "footer": {"text": f"Palworld Server Manager • {datetime.now().strftime('%d/%m/%Y %H:%M')}"},
        }
        resp = await self.client.post(safe_url, json={"username": "Palworld Server Manager", "embeds": [embed]})
        if resp.status_code >= 400:
            raise RuntimeError(f"Discord API devolvió HTTP {resp.status_code}.")

    async def send_telegram(self, title: str, message: str, fields: Optional[List[Dict[str, Any]]] = None) -> None:
        from app.core.security import validate_telegram_chat_id, validate_telegram_token
        cfg = self.config.get("telegram", {})
        token = validate_telegram_token(cfg.get("bot_token", "").strip())
        chat_id = validate_telegram_chat_id(cfg.get("chat_id", "").strip())
        if not token or not chat_id:
            raise ValueError("Bot Token o Chat ID de Telegram no configurados")
        lines = [f"<b>{html.escape(str(title))}</b>", "", html.escape(str(message).replace("**", "")), ""]
        for f in (fields if fields is not None else self._build_default_fields("info")):
            lines.append(f"{html.escape(str(f.get('name', '')))}: <code>{html.escape(str(f.get('value', '')).replace('`', ''))}</code>")
        resp = await self.client.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": "\n".join(lines), "parse_mode": "HTML"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Telegram API devolvió HTTP {resp.status_code}.")

    def _send_email_sync(self, subject: str, body: str, color: int = 0x388BFD, fields: Optional[List[Dict[str, Any]]] = None) -> None:
        from app.core.security import reject_header_crlf, validate_outbound_host
        cfg = self.config.get("email", {})
        raw_host = cfg.get("smtp_host", "").strip()
        raw_port = int(cfg.get("smtp_port", 587) or 587)
        user = cfg.get("smtp_user", "").strip()
        pwd = cfg.get("smtp_password", "")
        use_tls = cfg.get("smtp_use_tls", True)
        from_email = reject_header_crlf(cfg.get("from_email", "").strip() or user, "from_email")
        to_raw = reject_header_crlf(cfg.get("to_emails", "").strip(), "to_emails")
        recipients = [e.strip() for e in to_raw.replace(";", ",").split(",") if e.strip()]
        if not raw_host or not recipients:
            raise ValueError("Host SMTP o destinatarios de correo no configurados")
        host, port = validate_outbound_host(raw_host, raw_port, resolve_dns=True)
        safe_subject = reject_header_crlf(f"[{self._get_server_info()['name']}] {subject}", "subject")

        msg = MIMEMultipart("alternative")
        msg["Subject"] = safe_subject
        msg["From"] = from_email
        msg["To"] = ", ".join(recipients)
        msg.attach(MIMEText(body.replace("**", ""), "plain", "utf-8"))

        html_body = html.escape(body.replace("**", "")).replace("\n", "<br>")
        msg.attach(MIMEText(f"<html><body><h3>{html.escape(subject)}</h3><p>{html_body}</p></body></html>", "html", "utf-8"))

        server = smtplib.SMTP_SSL(host, port, timeout=15) if port == 465 else smtplib.SMTP(host, port, timeout=15)
        try:
            if port != 465 and use_tls:
                server.starttls()
            if user and pwd:
                server.login(user, pwd)
            server.sendmail(from_email, recipients, msg.as_string())
        finally:
            try:
                server.quit()
            except Exception:
                pass

    async def send_email(self, title: str, message: str, color: int = 0x388BFD, fields: Optional[List[Dict[str, Any]]] = None) -> None:
        await asyncio.to_thread(self._send_email_sync, title, message, color, fields)

    async def test_channel(self, channel: str) -> Dict[str, Any]:
        self.load_config()
        name = self._get_server_info()["name"]
        title = "Prueba de Notificación — Palworld"
        msg = f"Conexión verificada correctamente para **{name}**."
        fields = self._build_default_fields("test")
        try:
            if channel == "discord":
                await self.send_discord(title, msg, color=0x5865F2, fields=fields)
            elif channel == "telegram":
                await self.send_telegram(title, msg, fields=fields)
            elif channel == "email":
                await self.send_email(title, msg, color=0x5865F2, fields=fields)
            else:
                return {"status": "error", "message": f"Canal desconocido: '{channel}'"}
            return {"status": "success", "message": f"Prueba enviada a {channel.capitalize()} con éxito."}
        except Exception as exc:
            msg_err = str(exc)
            tok = str(self.config.get("telegram", {}).get("bot_token") or "")
            if tok and tok in msg_err:
                msg_err = msg_err.replace(tok, "[REDACTED]")
            return {"status": "error", "message": msg_err}

    def dispatch(self, event_type: str, title: str, message: str, color: int = 0x388BFD, fields: Optional[List[Dict[str, Any]]] = None) -> None:
        if not self.config.get("events", {}).get(event_type, True):
            return
        eff_fields = fields if fields is not None else self._build_default_fields(event_type)
        try:
            asyncio.get_running_loop().create_task(self._async_dispatch_all(title, message, color, eff_fields))
        except RuntimeError:
            pass

    async def _async_dispatch_all(self, title: str, message: str, color: int, fields: Optional[List[Dict[str, Any]]]) -> None:
        tasks = []
        if self.config.get("discord", {}).get("enabled"):
            tasks.append(self.send_discord(title, message, color, fields))
        if self.config.get("telegram", {}).get("enabled"):
            tasks.append(self.send_telegram(title, message, fields))
        if self.config.get("email", {}).get("enabled"):
            tasks.append(self.send_email(title, message, color, fields))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def notify_starting(self) -> None:
        self.dispatch("server_start", "Servidor de Palworld Iniciando", f"**{settings.server_name}** está iniciando.", color=0xF59E0B)

    async def notify_started(self) -> None:
        info = self._get_server_info()
        extra = f"\nConéctate en: `{info['address']}`" if info["is_custom"] else ""
        self.dispatch("server_start", "Servidor de Palworld En Línea", f"**{settings.server_name}** está en línea.{extra}", color=0x10B981)

    async def notify_stopped(self) -> None:
        self.dispatch("server_stop", "Servidor de Palworld Detenido", f"**{settings.server_name}** se ha detenido.", color=0xEF4444)

    async def notify_crash(self) -> None:
        self.dispatch("server_crash", "Caída Detectada en Palworld", f"**{settings.server_name}** se detuvo inesperadamente.", color=0xD97706)

    async def notify_backup(self, filename: str, size_mb: float) -> None:
        self.dispatch("backup_created", "Copia de Seguridad Completada", f"Respaldo **{filename}** ({size_mb} MB) creado.", color=0x06B6D4)

    async def notify_player_join(self, player_name: str) -> None:
        self.dispatch("player_join", "Domador Conectado", f"**{player_name}** ha entrado al servidor.", color=0x3B82F6)

    async def notify_player_leave(self, player_name: str) -> None:
        self.dispatch("player_leave", "Domador Desconectado", f"**{player_name}** ha salido del servidor.", color=0x64748B)

    async def notify_task_executed(self, task_name: str, success: bool = True) -> None:
        self.dispatch(
            "task_executed",
            f"Tarea Programada: {task_name}",
            f"La tarea **{task_name}** {'se ejecutó correctamente' if success else 'falló'}.",
            color=0x10B981 if success else 0xEF4444,
        )

    async def notify_test(self) -> bool:
        return (await self.test_channel("discord")).get("status") == "success"


webhook_manager = WebhookManager()
