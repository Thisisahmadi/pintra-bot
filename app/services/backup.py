from __future__ import annotations

import asyncio
import gzip
import logging
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

from aiogram.types import FSInputFile

from app.config import get_settings
from app.db.database import dispose_engine, init_db
from app.utils import to_jalali_str

logger = logging.getLogger(__name__)

REQUIRED_TABLES = {"customers", "orders", "invoices", "plans", "vpn_accounts"}


def _sync_sqlite_backup_gz(db_path: Path, output_gz: Path) -> Path:
    output_gz.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        src = sqlite3.connect(str(db_path))
        dst = sqlite3.connect(str(tmp_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

        with open(tmp_path, "rb") as f_in, gzip.open(output_gz, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        return output_gz
    finally:
        tmp_path.unlink(missing_ok=True)


async def create_backup_file(
    db_path: Optional[Path] = None,
    backup_dir: Optional[Path] = None,
    prefix: str = "pintra_backup",
) -> Path:
    settings = get_settings()
    src_db = db_path or settings.sqlite_file_path
    if not src_db.exists():
        raise FileNotFoundError(f"فایل دیتابیس یافت نشد: {src_db}")

    out_dir = backup_dir or (src_db.parent / "backups")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_gz = out_dir / f"{prefix}_{stamp}.db.gz"
    return await asyncio.to_thread(_sync_sqlite_backup_gz, src_db, output_gz)


async def send_backup_to_telegram(
    bot,
    chat_id: Optional[str | int] = None,
    db_path: Optional[Path] = None,
    reason: str = "بکاپ خودکار شبانه",
) -> Tuple[bool, str]:
    settings = get_settings()
    target = str(chat_id or settings.backup_chat_id or (settings.admin_ids[0] if settings.admin_ids else "")).strip()
    if not target:
        return False, "شناسه چت بکاپ (BACKUP_CHAT_ID) تنظیم نشده است."
    if bot is None:
        return False, "ربات تلگرام فعال نیست."

    try:
        gz_path = await create_backup_file(db_path=db_path)
        size_kb = gz_path.stat().st_size / 1024
        caption = (
            f"💾 <b>{reason} — Pintra Bot</b>\n"
            f"📅 تاریخ: {to_jalali_str(datetime.now(timezone.utc))}\n"
            f"📦 حجم فایل: {size_kb:.1f} KB\n"
            f"🔁 برای بازیابی می‌توانید همین فایل را در پنل ادمین (بخش بکاپ و ریستور) آپلود کنید."
        )
        await bot.send_document(
            chat_id=int(target) if target.lstrip("-").isdigit() else target,
            document=FSInputFile(str(gz_path)),
            caption=caption,
            parse_mode="HTML",
        )
        return True, f"بکاپ با موفقیت ارسال شد ({gz_path.name})."
    except Exception as exc:
        logger.exception("Backup to Telegram failed: %s", exc)
        return False, f"خطا در ارسال بکاپ: {exc}"


def _validate_sqlite_file(candidate_db: Path) -> None:
    with open(candidate_db, "rb") as f:
        header = f.read(16)
    if header != b"SQLite format 3\x00":
        raise ValueError("فایل آپلودشده یک دیتابیس معتبر SQLite نیست.")

    conn = sqlite3.connect(str(candidate_db))
    try:
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cur.fetchall()}
        missing = REQUIRED_TABLES - tables
        if missing:
            raise ValueError(f"جداول ضروری در فایل بکاپ وجود ندارند: {', '.join(sorted(missing))}")
    finally:
        conn.close()


async def restore_from_bytes(
    raw_bytes: bytes,
    filename: str = "backup.db.gz",
    db_path: Optional[Path] = None,
) -> Tuple[bool, str]:
    """
    Validates uploaded .db or .db.gz backup, creates a pre-restore safety backup,
    and atomically replaces the live SQLite database.
    """
    settings = get_settings()
    target_db = db_path or settings.sqlite_file_path

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        candidate_path = Path(tmp.name)

    try:
        is_gz = filename.lower().endswith(".gz") or raw_bytes[:2] == b"\x1f\x8b"
        if is_gz:
            try:
                decompressed = gzip.decompress(raw_bytes)
            except Exception as exc:
                return False, f"فایل فشرده (.gz) خراب است: {exc}"
            candidate_path.write_bytes(decompressed)
        else:
            candidate_path.write_bytes(raw_bytes)

        await asyncio.to_thread(_validate_sqlite_file, candidate_path)

        # Safety backup before overwriting
        safety_name = ""
        if target_db.exists():
            safety_path = await create_backup_file(db_path=target_db, prefix="pre_restore")
            safety_name = safety_path.name

        await dispose_engine()
        target_db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidate_path, target_db)
        # Clean up any stale WAL/SHM files
        for suffix in ("-wal", "-shm"):
            Path(str(target_db) + suffix).unlink(missing_ok=True)

        await init_db()
        msg = "دیتابیس با موفقیت بازیابی شد."
        if safety_name:
            msg += f" (بکاپ ایمنی قبلی: {safety_name})"
        return True, msg
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:
        logger.exception("Restore failed: %s", exc)
        return False, f"خطا در بازیابی دیتابیس: {exc}"
    finally:
        candidate_path.unlink(missing_ok=True)
