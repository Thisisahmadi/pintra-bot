from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from app.config import reset_settings_cache
from app.db.database import dispose_engine, get_session_factory, init_db
from app.db.models import CustomPlanConfig, Customer, Invoice, Order, VpnAccount
from app.main import create_app
from app.services.backup import create_backup_file, restore_from_bytes
from app.services.monitor import check_all_accounts_for_next_plan
from app.services.novinopay import PaymentVerifyResult
from app.services.pricing import CustomPlanValidationError, calculate_custom_plan_price
from app.services.referral import build_referral_tree, get_ancestry_chain
from app.utils import generate_referral_code, hash_password, normalize_mobile, verify_password


class FakeBot:
    def __init__(self) -> None:
        self.sent: List[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
        self.sent.append((chat_id, text))


class FakePasarGuardClient:
    def __init__(self, users: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        self.users: Dict[str, Dict[str, Any]] = users or {}
        self.created: List[str] = []

    async def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        return self.users.get(username)

    async def create_user(self, username: str, data_limit_gb: int, duration_days: int, **kwargs: Any) -> Dict[str, Any]:
        self.created.append(username)
        u = {
            "username": username,
            "status": "active",
            "data_limit": data_limit_gb * (1024 ** 3),
            "used_traffic": 0,
            "expire": 1800000000,
            "subscription_url": f"https://sub.example.com/{username}",
            "next_plan": None,
        }
        self.users[username] = u
        return u

    def build_subscription_url(self, user_data: Dict[str, Any]) -> str:
        return str(user_data.get("subscription_url") or "")


class FakeNovinoPayClient:
    async def verify_payment(self, authority: str, amount_rials: int) -> PaymentVerifyResult:
        return PaymentVerifyResult(
            success=True,
            ref_id="REF-998877",
            card_pan="6037-99**-****-1234",
            status_code="100",
            message="OK",
        )


@pytest.fixture
async def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_pintra.db"
    pw_hash = hash_password("SuperSecret123")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD_HASH", pw_hash)
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret-xyz")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("ADMIN_PATH", "/admin")
    monkeypatch.setenv("BOT_TOKEN", "")
    reset_settings_cache()
    await dispose_engine()
    await init_db()
    yield db_file
    await dispose_engine()
    reset_settings_cache()


def test_mobile_and_password_utils():
    assert normalize_mobile("۰۹۱۲۳۴۵۶۷۸۹") == "09123456789"
    assert normalize_mobile("+98 912 345 6789") == "09123456789"
    assert normalize_mobile("00989351112233") == "09351112233"
    assert normalize_mobile("9120001122") == "09120001122"
    assert normalize_mobile("12345") is None

    h = hash_password("MyP@ss2026")
    assert verify_password("MyP@ss2026", h) is True
    assert verify_password("wrong", h) is False


def test_custom_plan_pricing():
    cfg = CustomPlanConfig(
        id=1,
        enabled=True,
        price_per_gb=15000,
        price_per_day=3000,
        base_price=10000,
        min_gb=5,
        max_gb=500,
        min_days=7,
        max_days=365,
    )
    bd = calculate_custom_plan_price(cfg, gb=20, days=30)
    assert bd.gb_cost == 300_000
    assert bd.days_cost == 90_000
    assert bd.total_tomans == 400_000

    with pytest.raises(CustomPlanValidationError):
        calculate_custom_plan_price(cfg, gb=2, days=30)
    with pytest.raises(CustomPlanValidationError):
        calculate_custom_plan_price(cfg, gb=20, days=3)


async def test_referral_tree_and_ancestry_chain(isolated_env: Path):
    factory = get_session_factory()
    async with factory() as session:
        root = Customer(
            full_name="ریشه اول",
            mobile="09120000001",
            is_root=True,
            is_approved=True,
            referral_code=generate_referral_code(),
        )
        session.add(root)
        await session.flush()

        lvl2 = Customer(
            full_name="نفر دوم",
            mobile="09120000002",
            referred_by_id=root.id,
            is_approved=True,
            referral_code=generate_referral_code(),
        )
        session.add(lvl2)
        await session.flush()

        lvl3 = Customer(
            full_name="نفر سوم",
            mobile="09120000003",
            referred_by_id=lvl2.id,
            is_approved=True,
            referral_code=generate_referral_code(),
        )
        session.add(lvl3)
        await session.commit()

        chain = await get_ancestry_chain(session, lvl3.id)
        assert [c.mobile for c in chain] == ["09120000001", "09120000002", "09120000003"]

        tree = await build_referral_tree(session)
        assert len(tree) == 1
        assert tree[0]["mobile"] == "09120000001"
        assert tree[0]["direct_count"] == 1
        assert tree[0]["total_descendants"] == 2
        assert tree[0]["children"][0]["children"][0]["mobile"] == "09120000003"


async def test_next_plan_monitor_notifies_once(isolated_env: Path):
    factory = get_session_factory()
    bot = FakeBot()
    async with factory() as session:
        c = Customer(
            telegram_id=555001,
            full_name="تست نوتیف",
            mobile="09121112233",
            is_approved=True,
            referral_code=generate_referral_code(),
        )
        session.add(c)
        await session.flush()
        acc = VpnAccount(
            customer_id=c.id,
            pasarguard_username="user_np_1",
            last_status="active",
            last_expire="1700000000",
            last_data_limit=50 * (1024 ** 3),
            last_used_traffic=48 * (1024 ** 3),
            had_next_plan=True,
        )
        session.add(acc)
        await session.commit()

        # Simulate PasarGuard after next_plan activated (next_plan is now None, expire extended, traffic reset)
        pg = FakePasarGuardClient(
            users={
                "user_np_1": {
                    "username": "user_np_1",
                    "status": "active",
                    "expire": 1702592000,
                    "data_limit": 100 * (1024 ** 3),
                    "used_traffic": 0,
                    "next_plan": None,
                    "subscription_url": "https://sub.example.com/user_np_1",
                }
            }
        )

        sent_1 = await check_all_accounts_for_next_plan(session, pg, bot=bot)
        assert sent_1 == 1
        assert len(bot.sent) == 1
        assert "پلن بعدی سرویس شما فعال شد" in bot.sent[0][1]

        # Second poll must NOT double-notify
        sent_2 = await check_all_accounts_for_next_plan(session, pg, bot=bot)
        assert sent_2 == 0
        assert len(bot.sent) == 1


async def test_backup_and_restore(isolated_env: Path, tmp_path: Path):
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            Customer(
                full_name="کاربر بکاپ",
                mobile="09129998877",
                is_root=True,
                is_approved=True,
                referral_code=generate_referral_code(),
            )
        )
        await session.commit()

    gz_path = await create_backup_file(db_path=isolated_env, backup_dir=tmp_path / "bkp")
    assert gz_path.exists()
    gz_bytes = gz_path.read_bytes()

    # Add another customer after backup
    async with factory() as session:
        session.add(
            Customer(
                full_name="کاربر بعد از بکاپ",
                mobile="09129990000",
                is_approved=True,
                referral_code=generate_referral_code(),
            )
        )
        await session.commit()

    # Restore backup -> second customer should disappear, first customer remains
    ok, msg = await restore_from_bytes(gz_bytes, filename=gz_path.name, db_path=isolated_env)
    assert ok is True, msg

    factory2 = get_session_factory()
    async with factory2() as session:
        from sqlalchemy import select
        mobiles = [c.mobile for c in (await session.execute(select(Customer))).scalars().all()]
        assert "09129998877" in mobiles
        assert "09129990000" not in mobiles

    # Invalid file must be rejected
    ok_bad, _ = await restore_from_bytes(b"not a sqlite db", filename="bad.db", db_path=isolated_env)
    assert ok_bad is False


async def test_novinopay_callback_and_admin_auth(isolated_env: Path):
    factory = get_session_factory()
    async with factory() as session:
        ref = Customer(
            telegram_id=1001,
            full_name="معرف",
            mobile="09127770001",
            is_root=True,
            is_approved=True,
            referral_code=generate_referral_code(),
        )
        session.add(ref)
        await session.flush()

        buyer = Customer(
            telegram_id=1002,
            full_name="خریدار",
            mobile="09127770002",
            referred_by_id=ref.id,
            is_approved=True,
            referral_code=generate_referral_code(),
        )
        session.add(buyer)
        await session.flush()

        order = Order(
            customer_id=buyer.id,
            order_type="new",
            plan_title="پلن تست ۱ ماهه",
            data_limit_gb=50,
            duration_days=30,
            total_tomans=180_000,
            payable_tomans=180_000,
            status="pending",
        )
        session.add(order)
        await session.flush()

        inv = Invoice(
            order_id=order.id,
            invoice_code="PNT-1405-TEST1",
            authority="AUTH-TEST-12345",
            amount_tomans=180_000,
            amount_rials=1_800_000,
            status="pending",
        )
        session.add(inv)
        await session.commit()

    app = create_app(start_background=False)
    with TestClient(app) as client:
        fake_bot = FakeBot()
        fake_pg = FakePasarGuardClient()
        app.state.bot = fake_bot
        app.state.pg_client = fake_pg
        app.state.novino_client = FakeNovinoPayClient()

        # 1. NovinoPay callback triggers verification + PasarGuard user creation + invoice msg
        r = client.get("/pay/callback?Authority=AUTH-TEST-12345&PaymentStatus=OK")
        assert r.status_code == 200
        assert "پرداخت با موفقیت انجام شد" in r.text
        assert "REF-998877" in r.text
        assert len(fake_pg.created) == 1

        # 2. Idempotent repeat callback does NOT create a second PasarGuard user
        r2 = client.get("/pay/callback?Authority=AUTH-TEST-12345&PaymentStatus=OK")
        assert r2.status_code == 200
        assert len(fake_pg.created) == 1

        # 3. Admin Panel requires login
        r_unauth = client.get("/admin", follow_redirects=False)
        assert r_unauth.status_code == 303
        assert "/admin/login" in r_unauth.headers["location"]

        # 4. Admin login + access Referral Tree lookup
        r_login = client.post(
            "/admin/login",
            data={"username": "admin", "password": "SuperSecret123"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303
        r_tree = client.get("/admin/tree?lookup=09127770002")
        assert r_tree.status_code == 200
        assert "09127770001" in r_tree.text
        assert "09127770002" in r_tree.text
        # Security headers present
        assert r_tree.headers.get("x-frame-options") == "DENY"
        assert r_tree.headers.get("x-content-type-options") == "nosniff"
        assert r_tree.headers.get("x-robots-tag") == "noindex, nofollow"

        # 5. Headless AJAX save returns instant JSON without full-page redirect
        r_ajax = client.post(
            "/admin/plans/custom",
            data={"enabled": "on", "price_per_gb": "16000", "price_per_day": "3500"},
            headers={"X-Pintra-Ajax": "1"},
        )
        assert r_ajax.status_code == 200
        j = r_ajax.json()
        assert j["ok"] is True
        assert j["refresh"] is False

        # 6. Admin Broadcast & Single Message via headless AJAX
        r_msg = client.post(
            "/admin/messages/send",
            data={"target": "all", "text": "<b>اطلاعیه تست</b>"},
            headers={"X-Pintra-Ajax": "1"},
        )
        assert r_msg.status_code == 200
        assert r_msg.json()["ok"] is True
        assert any("اطلاعیه تست" in m[1] for m in fake_bot.sent)


async def test_low_traffic_thresholds_1gb_500mb_300mb(isolated_env: Path):
    factory = get_session_factory()
    bot = FakeBot()
    limit_10gb = 10 * (1024 ** 3)

    async with factory() as session:
        c = Customer(
            telegram_id=777001,
            full_name="تست هشدار حجم",
            mobile="09123334455",
            is_approved=True,
            referral_code=generate_referral_code(),
        )
        session.add(c)
        await session.flush()
        session.add(VpnAccount(customer_id=c.id, pasarguard_username="user_low_1"))
        await session.commit()

        # 1. 900 MB remaining -> triggers 1 GB (1024 MB) alert once
        pg = FakePasarGuardClient(
            users={
                "user_low_1": {
                    "username": "user_low_1",
                    "status": "active",
                    "expire": 1900000000,
                    "data_limit": limit_10gb,
                    "used_traffic": limit_10gb - (900 * 1024 * 1024),
                    "next_plan": None,
                }
            }
        )
        assert await check_all_accounts_for_next_plan(session, pg, bot=bot) == 1
        assert "1 گیگابایت" in bot.sent[-1][1]
        # Repeat at 850 MB -> should NOT duplicate 1 GB alert
        pg.users["user_low_1"]["used_traffic"] = limit_10gb - (850 * 1024 * 1024)
        assert await check_all_accounts_for_next_plan(session, pg, bot=bot) == 0

        # 2. 450 MB remaining -> triggers 500 MB alert
        pg.users["user_low_1"]["used_traffic"] = limit_10gb - (450 * 1024 * 1024)
        assert await check_all_accounts_for_next_plan(session, pg, bot=bot) == 1
        assert "500 مگابایت" in bot.sent[-1][1]

        # 3. 250 MB remaining -> triggers 300 MB alert
        pg.users["user_low_1"]["used_traffic"] = limit_10gb - (250 * 1024 * 1024)
        assert await check_all_accounts_for_next_plan(session, pg, bot=bot) == 1
        assert "300 مگابایت" in bot.sent[-1][1]


async def test_webhook_secret_protection(isolated_env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "top-secret-wh")
    reset_settings_cache()
    app = create_app(start_background=False)
    with TestClient(app) as client:
        assert client.post("/webhook/pasarguard", json={"username": "x"}).status_code == 403
        r_ok = client.post(
            "/webhook/pasarguard",
            json={"username": "x"},
            headers={"X-Webhook-Secret": "top-secret-wh"},
        )
        assert r_ok.status_code == 200


async def test_customer_web_portal_invite_only_and_dashboard(isolated_env: Path):
    factory = get_session_factory()
    async with factory() as session:
        session.add(
            Customer(
                full_name="ریشه پورتال",
                mobile="09128880001",
                is_root=True,
                is_approved=True,
                referral_code=generate_referral_code(),
            )
        )
        await session.commit()

    app = create_app(start_background=False)
    with TestClient(app) as client:
        app.state.pg_client = FakePasarGuardClient()

        # 1. Unauthenticated /portal redirects to /portal/login
        r0 = client.get("/portal", follow_redirects=False)
        assert r0.status_code == 303
        assert "/portal/login" in r0.headers["location"]

        # 2. Register with invalid referrer fails
        r_bad = client.post(
            "/portal/register",
            data={
                "full_name": "کاربر وب",
                "mobile": "09128880002",
                "referrer_mobile": "09120009999",
                "password": "userpass123",
            },
        )
        assert r_bad.status_code == 400
        assert "ثبت نشده است" in r_bad.text

        # 3. Register with valid referrer succeeds and logs in
        r_ok = client.post(
            "/portal/register",
            data={
                "full_name": "کاربر وب",
                "mobile": "09128880002",
                "referrer_mobile": "09128880001",
                "password": "userpass123",
            },
            follow_redirects=False,
        )
        assert r_ok.status_code == 303

        # 4. Access portal dashboard & shop
        r_dash = client.get("/portal")
        assert r_dash.status_code == 200
        assert "کاربر وب" in r_dash.text

        r_shop = client.get("/portal/shop")
        assert r_shop.status_code == 200
        assert "ساخت پلن دلخواه" in r_shop.text

        # 5. PWA manifest, service worker, and icon
        r_m = client.get("/portal/manifest.json")
        assert r_m.status_code == 200
        assert r_m.json()["display"] == "standalone"
        assert client.get("/portal/sw.js").status_code == 200
        assert client.get("/portal/icon.svg").status_code == 200

        # 6. SMS OTP login rejects non-bot-approved numbers and logs in approved ones
        class FakeSms:
            is_configured = True
            last_code = ""
            async def send_pattern_otp(self, mobile: str, code: str):
                self.last_code = code
                return True, "sent"

        fake_sms = FakeSms()
        app.state.sms_client = fake_sms
        r_rej = client.post("/portal/otp/send", data={"mobile": "09120000999"})
        assert r_rej.status_code == 403

        r_sent = client.post("/portal/otp/send", data={"mobile": "09128880001"})
        assert r_sent.status_code == 200
        assert len(fake_sms.last_code) == 6

        r_ver = client.post("/portal/otp/verify", data={"mobile": "09128880001", "code": fake_sms.last_code})
        assert r_ver.status_code == 200
        assert r_ver.json()["ok"] is True

        # 7. Telegram Magic Link auto-login + Add-to-Home-Screen IP handoff + sliding cookie
        from app.web.auth import create_magic_login_token
        client.cookies.clear()
        magic_t = create_magic_login_token(1)
        r_magic = client.get(f"/portal/magic?t={magic_t}", follow_redirects=False)
        assert r_magic.status_code == 303
        assert "pintra_user_session" in r_magic.cookies

        # Simulate brand-new iOS PWA container (empty cookies, same IP within 15 min)
        client.cookies.clear()
        r_pwa = client.get("/portal", follow_redirects=False)
        assert r_pwa.status_code == 200
        assert "pintra_user_session" in r_pwa.cookies


async def test_renew_carries_over_remaining_traffic_and_resets_expiry():
    from datetime import datetime, timezone
    from app.services.pasarguard import PasarGuardClient

    client = PasarGuardClient()
    calls: list[tuple[str, str, Any]] = []
    gb = 1024 ** 3

    async def fake_get_user(username: str):
        return {
            "username": username,
            "status": "active",
            "data_limit": 10 * gb,
            "used_traffic": 6 * gb,  # 4 GB remaining
            "expire": 1700000000,
        }

    async def fake_request(method: str, path: str, **kwargs: Any):
        calls.append((method, path, kwargs.get("json")))
        return {"username": "u1", "status": "active", **(kwargs.get("json") or {})}

    client.get_user = fake_get_user  # type: ignore[method-assign]
    client._request = fake_request  # type: ignore[method-assign]

    now_before = int(datetime.now(timezone.utc).timestamp())
    res = await client.renew_user_now("u1", data_limit_gb=30, duration_days=30)

    # Must reset usage and add 4 GB remaining to 30 GB -> 34 GB
    assert calls[0][0] == "POST" and calls[0][1] == "/api/user/u1/reset"
    assert calls[1][0] == "PUT" and calls[1][1] == "/api/user/u1"
    assert res["data_limit"] == 34 * gb
    # Expiry must be ~30 days from today (renewal day)
    assert res["expire"] >= now_before + (30 * 86400) - 5


async def test_admin_preapprove_user_by_numeric_tg_id(isolated_env: Path):
    from sqlalchemy import select
    from app.bot.handlers.menu import _preapprove_user_by_tg_id

    reply = await _preapprove_user_by_tg_id(tg_id=987654321, admin_tg_id=142619551, vpn_username="legacy_user_1")
    assert "987654321" in reply
    assert "legacy_user_1" in reply

    factory = get_session_factory()
    async with factory() as session:
        cust = (await session.execute(select(Customer).where(Customer.telegram_id == 987654321))).scalar_one()
        assert cust.is_approved is True
        assert cust.mobile is None
        acc = (await session.execute(select(VpnAccount).where(VpnAccount.pasarguard_username == "legacy_user_1"))).scalar_one()
        assert acc.customer_id == cust.id


def test_cli_env_update_preserves_other_keys(tmp_path: Path):
    from app.cli import read_env, update_env_values

    env_f = tmp_path / ".env"
    env_f.write_text("# comment\nAPP_PORT=8080\nADMIN_USERNAME=admin\nBOT_TOKEN=abc\n", encoding="utf-8")
    update_env_values({"ADMIN_USERNAME": "boss", "ADMIN_PATH": "/panel-9999"}, env_path=env_f)
    parsed = read_env(env_f)
    assert parsed["APP_PORT"] == "8080"
    assert parsed["BOT_TOKEN"] == "abc"
    assert parsed["ADMIN_USERNAME"] == "boss"
    assert parsed["ADMIN_PATH"] == "/panel-9999"


async def test_bulk_create_usernames_and_qr_delivery(isolated_env: Path):
    from app.services.bulk import execute_bulk_create_and_send, generate_bulk_usernames

    names = generate_bulk_usernames("1-10-", "M-N31-", start_number=1, count=3)
    assert names == ["1-10-M-N31-1", "1-10-M-N31-2", "1-10-M-N31-3"]

    class FakeBulkBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.docs: List[tuple[int, str]] = []

        async def send_document(self, chat_id: int, document: Any, caption: str = "", **kwargs: Any) -> None:
            self.docs.append((chat_id, caption))

    fake_pg = FakePasarGuardClient()
    fake_bot = FakeBulkBot()
    factory = get_session_factory()
    async with factory() as session:
        res = await execute_bulk_create_and_send(
            session,
            fake_pg,
            template_name="1 Month - 10GB",
            prefix="1-10-",
            base_username="M-N31-",
            start_number=1,
            count=3,
            data_limit_gb=10,
            duration_days=30,
            group_ids=[1],
            status_mode="on_hold",
            recipient_chat_id=6162287462,
            recipient_name="Mammad",
            main_bot=fake_bot,
        )

    assert len(res.created_items) == 3
    assert res.sent_count == 3
    assert len(fake_bot.docs) == 3
    assert "1-10-M-N31-1" in fake_bot.docs[0][1]






