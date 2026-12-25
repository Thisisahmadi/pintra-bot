from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import jdatetime

PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
TEHRAN_TZ = ZoneInfo("Asia/Tehran")


def normalize_digits(text: str) -> str:
    return (text or "").translate(PERSIAN_DIGITS)


def normalize_mobile(raw: str) -> Optional[str]:
    """Normalize Iranian mobile formats (+989..., 00989..., 989..., 9..., 09...) -> 09xxxxxxxxx."""
    if not raw:
        return None
    cleaned = re.sub(r"[^\d+]", "", normalize_digits(raw).strip())
    if cleaned.startswith("+98"):
        cleaned = "0" + cleaned[3:]
    elif cleaned.startswith("0098"):
        cleaned = "0" + cleaned[4:]
    elif cleaned.startswith("98") and len(cleaned) == 12:
        cleaned = "0" + cleaned[2:]
    elif cleaned.startswith("9") and len(cleaned) == 10:
        cleaned = "0" + cleaned
    if re.fullmatch(r"09\d{9}", cleaned):
        return cleaned
    return None


def format_tomans(amount: int) -> str:
    return f"{int(amount):,} تومان"


def format_duration_fa(days: int) -> str:
    if days <= 0:
        return "نامحدود"
    month_map = {30: "۱ ماهه", 60: "۲ ماهه", 90: "۳ ماهه", 120: "۴ ماهه", 180: "۶ ماهه", 360: "۱ ساله", 365: "۱ ساله"}
    if days in month_map:
        return month_map[days]
    if days % 30 == 0 and days < 360:
        return f"{days // 30} ماهه"
    return f"{days} روزه"


def format_plan_label_fa(data_limit_gb: int, duration_days: int) -> str:
    vol = "حجم نامحدود" if data_limit_gb <= 0 else f"{data_limit_gb} گیگابایت"
    dur = format_duration_fa(duration_days)
    return f"{vol} - {dur}"


def format_bytes_gb(num_bytes: Optional[int]) -> str:
    if num_bytes is None or num_bytes <= 0:
        return "نامحدود"
    gb = num_bytes / (1024 ** 3)
    if gb >= 1:
        return f"{gb:.2f} گیگابایت"
    mb = num_bytes / (1024 ** 2)
    return f"{mb:.1f} مگابایت"


def to_jalali_str(dt: Optional[datetime], with_time: bool = True) -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone(TEHRAN_TZ)
    jdt = jdatetime.datetime.fromgregorian(datetime=local_dt)
    return jdt.strftime("%Y/%m/%d - %H:%M") if with_time else jdt.strftime("%Y/%m/%d")


def ts_to_jalali_str(ts: Optional[int | float | str], with_time: bool = True) -> str:
    if ts is None or ts == "" or ts == 0:
        return "نامحدود"
    try:
        if isinstance(ts, str):
            # ISO string from PasarGuard v2
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        else:
            dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        return to_jalali_str(dt, with_time=with_time)
    except Exception:
        return str(ts)


def generate_invoice_code() -> str:
    now_j = jdatetime.datetime.now(TEHRAN_TZ)
    rand_part = secrets.randbelow(90000) + 10000
    return f"PNT-{now_j.year}-{now_j.month:02d}{now_j.day:02d}-{rand_part}"


def generate_referral_code() -> str:
    return "PNT" + secrets.token_hex(4).upper()


def hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256 hash compatible with stdlib (easy to generate in install.sh)."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256$200000${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or not password:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = parts[2]
        expected_hex = parts[3]
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
    return hmac.compare_digest(dk.hex(), expected_hex)
