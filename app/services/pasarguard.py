from __future__ import annotations

import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


class PasarGuardError(Exception):
    pass


class PasarGuardClient:
    """Async REST API client for remote PasarGuard panel (Germany server)."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0

    @property
    def base_url(self) -> str:
        raw = self.settings.pasarguard_url.strip().rstrip("/")
        parsed = urlparse(raw)
        if parsed.scheme and parsed.netloc:
            # Strip accidental dashboard/login/docs path pasted from browser
            path = parsed.path.rstrip("/")
            if path and not path.startswith("/api"):
                return f"{parsed.scheme}://{parsed.netloc}"
        return raw

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            verify=self.settings.pasarguard_verify_ssl,
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=False,
        )

    async def _ensure_token(self, force_refresh: bool = False) -> str:
        now = time.monotonic()
        if not force_refresh and self._token and now < self._token_expires_at:
            return self._token
        if not self.base_url or not self.settings.pasarguard_username:
            raise PasarGuardError("تنظیمات اتصال به پنل پاسارگارد کامل نیست.")

        async with self._client() as client:
            resp = await client.post(
                "/api/admin/token",
                data={
                    "username": self.settings.pasarguard_username,
                    "password": self.settings.pasarguard_password,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        if resp.status_code != 200:
            raise PasarGuardError(
                f"احراز هویت پاسارگارد ({self.base_url}/api/admin/token) ناموفق بود "
                f"(HTTP {resp.status_code}): {resp.text[:200]}"
            )

        data = resp.json()
        token = data.get("access_token")
        if not token:
            raise PasarGuardError("توکن دسترسی از پاسارگارد دریافت نشد.")
        self._token = token
        # Refresh proactively every 20 minutes
        self._token_expires_at = now + 1200
        return token

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        api_key = self.settings.pasarguard_api_key.strip()
        has_user_pass = bool(self.settings.pasarguard_username.strip() and self.settings.pasarguard_password.strip())

        # If API key is configured, try x-api-key header first; fall back to JWT user/pass if 401/403
        if api_key:
            base_headers = dict(kwargs.get("headers") or {})
            base_headers["x-api-key"] = api_key
            req_kwargs = {k: v for k, v in kwargs.items() if k != "headers"}
            async with self._client() as client:
                resp = await client.request(method, path, headers=base_headers, **req_kwargs)
            if resp.status_code < 400:
                if resp.status_code == 204 or not resp.content:
                    return None
                return resp.json()
            if resp.status_code not in (401, 403) or not has_user_pass:
                raise PasarGuardError(f"PasarGuard {method} {path} failed ({resp.status_code}): {resp.text[:300]}")
            logger.warning("PasarGuard x-api-key returned %s on %s; falling back to JWT login.", resp.status_code, path)

        for attempt in range(2):
            token = await self._ensure_token(force_refresh=(attempt == 1))
            headers = dict(kwargs.get("headers") or {})
            headers["Authorization"] = f"Bearer {token}"
            req_kwargs = {k: v for k, v in kwargs.items() if k != "headers"}
            async with self._client() as client:
                resp = await client.request(method, path, headers=headers, **req_kwargs)
            if resp.status_code == 401 and attempt == 0:
                continue
            if resp.status_code >= 400:
                raise PasarGuardError(f"PasarGuard {method} {path} failed ({resp.status_code}): {resp.text[:300]}")
            if resp.status_code == 204 or not resp.content:
                return None
            return resp.json()
        raise PasarGuardError("درخواست به پاسارگارد پس از تلاش مجدد ناموفق بود.")

    async def ping(self) -> bool:
        try:
            await self._ensure_token(force_refresh=True)
            return True
        except Exception as exc:
            logger.warning("PasarGuard ping failed: %s", exc)
            return False

    async def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        try:
            return await self._request("GET", f"/api/user/{username}")
        except PasarGuardError as exc:
            if "(404)" in str(exc):
                return None
            raise

    async def list_users(self, offset: int = 0, limit: int = 100, search: str = "") -> Dict[str, Any]:
        params: Dict[str, Any] = {"offset": offset, "limit": limit}
        if search:
            params["search"] = search
        return await self._request("GET", "/api/users", params=params)

    @staticmethod
    def _extract_list(res: Any, keys: tuple[str, ...]) -> List[Dict[str, Any]]:
        if isinstance(res, list):
            return [x for x in res if isinstance(x, dict)]
        if isinstance(res, dict):
            for k in keys:
                val = res.get(k)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
        return []

    async def get_user_templates(self) -> List[Dict[str, Any]]:
        for path in ("/api/user_templates", "/api/user_templates/simple"):
            try:
                res = await self._request("GET", path)
                items = self._extract_list(res, ("templates", "user_templates", "items", "data"))
                if items:
                    return items
            except Exception as exc:
                logger.warning("Could not fetch %s: %s", path, exc)
        return []

    async def get_groups(self) -> List[Dict[str, Any]]:
        for path in ("/api/groups", "/api/groups/simple"):
            try:
                res = await self._request("GET", path)
                items = self._extract_list(res, ("groups", "items", "data"))
                if items:
                    return items
            except Exception as exc:
                logger.warning("Could not fetch %s: %s", path, exc)
        return []

    @staticmethod
    def parse_group_ids(raw: str) -> List[int]:
        ids: List[int] = []
        for part in (raw or "").replace(";", ",").split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
        return ids

    @staticmethod
    def generate_username(prefix: str = "pnt") -> str:
        return f"{prefix}_{secrets.token_hex(4)}"

    async def create_user(
        self,
        username: str,
        data_limit_gb: int,
        duration_days: int,
        group_ids: Optional[List[int]] = None,
        note: str = "",
        duration_hours: Optional[int] = None,
        status: str = "active",
    ) -> Dict[str, Any]:
        data_limit_bytes = int(data_limit_gb) * (1024 ** 3) if data_limit_gb > 0 else 0
        now = datetime.now(timezone.utc)

        payload: Dict[str, Any] = {
            "username": username,
            "status": status,
            "data_limit": data_limit_bytes,
            "data_limit_reset_strategy": "no_reset",
            "note": note,
        }

        if status == "on_hold":
            hold_seconds = (
                int(duration_hours) * 3600
                if (duration_hours is not None and duration_hours > 0)
                else int(duration_days) * 86400
            )
            payload["on_hold_expire_duration"] = max(0, hold_seconds)
        else:
            if duration_hours is not None and duration_hours > 0:
                expire_dt = now + timedelta(hours=duration_hours)
            elif duration_days > 0:
                expire_dt = now + timedelta(days=duration_days)
            else:
                expire_dt = None
            payload["expire"] = int(expire_dt.timestamp()) if expire_dt else 0

        if group_ids:
            payload["group_ids"] = group_ids

        return await self._request("POST", "/api/user", json=payload)

    async def renew_user_now(
        self,
        username: str,
        data_limit_gb: int,
        duration_days: int,
        carry_over_remaining: bool = True,
    ) -> Dict[str, Any]:
        """
        Renews an existing PasarGuard user:
          - Carries over any unused remaining traffic onto the new plan's data_limit.
          - Resets used_traffic to 0 so the full (new + remaining) quota is clean.
          - Calculates new expiry from the renewal day (now + duration_days).
        """
        remaining_bytes = 0
        if carry_over_remaining and data_limit_gb > 0:
            try:
                current = await self.get_user(username)
                if current:
                    old_limit = int(current.get("data_limit") or 0)
                    old_used = int(current.get("used_traffic") or 0)
                    if old_limit > 0:
                        remaining_bytes = max(0, old_limit - old_used)
            except Exception as exc:
                logger.warning("Could not fetch remaining traffic for %s: %s", username, exc)

        try:
            await self._request("POST", f"/api/user/{username}/reset")
        except PasarGuardError as exc:
            logger.warning("Reset usage failed for %s (continuing): %s", username, exc)

        new_plan_bytes = int(data_limit_gb) * (1024 ** 3) if data_limit_gb > 0 else 0
        total_limit_bytes = (new_plan_bytes + remaining_bytes) if data_limit_gb > 0 else 0
        expire_ts = int((datetime.now(timezone.utc) + timedelta(days=duration_days)).timestamp()) if duration_days > 0 else 0

        payload: Dict[str, Any] = {
            "status": "active",
            "data_limit": total_limit_bytes,
            "expire": expire_ts,
        }
        return await self._request("PUT", f"/api/user/{username}", json=payload)

    async def set_next_plan(
        self,
        username: str,
        data_limit_gb: int,
        duration_days: int,
        template_id: Optional[int] = None,
        add_remaining_traffic: bool = False,
    ) -> Dict[str, Any]:
        data_limit_bytes = int(data_limit_gb) * (1024 ** 3) if data_limit_gb > 0 else 0
        next_plan_obj: Dict[str, Any] = {
            "data_limit": data_limit_bytes,
            "expire": int(duration_days) * 86400 if duration_days > 0 else 0,
            "add_remaining_traffic": add_remaining_traffic,
        }
        if template_id is not None:
            next_plan_obj["user_template_id"] = template_id

        payload = {"next_plan": next_plan_obj}
        return await self._request("PUT", f"/api/user/{username}", json=payload)

    def build_subscription_url(self, user_data: Dict[str, Any]) -> str:
        sub = user_data.get("subscription_url") or ""
        if sub.startswith("http://") or sub.startswith("https://"):
            return sub
        if sub:
            return f"{self.base_url}/{sub.lstrip('/')}"
        return ""
