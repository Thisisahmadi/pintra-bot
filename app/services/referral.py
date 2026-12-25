from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Customer, Order, VpnAccount
from app.utils import normalize_mobile


async def find_referrer_by_mobile(session: AsyncSession, raw_mobile: str) -> Optional[Customer]:
    mobile = normalize_mobile(raw_mobile)
    if not mobile:
        return None
    stmt = select(Customer).where(
        Customer.mobile == mobile,
        Customer.is_approved.is_(True),
        Customer.is_banned.is_(False),
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def get_ancestry_chain(session: AsyncSession, customer_id: int) -> List[Customer]:
    """
    Returns ancestry chain ordered from Root #1 down to the target customer:
    [root_customer, ..., direct_referrer, target_customer]
    Guards against cycles just in case.
    """
    chain: List[Customer] = []
    visited: set[int] = set()
    curr_id: Optional[int] = customer_id

    while curr_id is not None and curr_id not in visited:
        visited.add(curr_id)
        cust = await session.get(Customer, curr_id)
        if cust is None:
            break
        chain.append(cust)
        curr_id = cust.referred_by_id

    chain.reverse()
    return chain


async def build_referral_tree(session: AsyncSession) -> List[Dict[str, Any]]:
    """
    Builds a full nested tree of all approved/root customers for the Admin Panel.
    Each node includes direct_count, total_descendants, accounts_count, and total_spent_tomans.
    """
    customers = (
        await session.execute(select(Customer).order_by(Customer.id.asc()))
    ).scalars().all()

    # Aggregate VPN accounts per customer
    acc_rows = (
        await session.execute(
            select(VpnAccount.customer_id, func.count(VpnAccount.id)).group_by(VpnAccount.customer_id)
        )
    ).all()
    acc_counts = {cid: cnt for cid, cnt in acc_rows}

    # Aggregate paid/provisioned spending per customer
    spend_rows = (
        await session.execute(
            select(Order.customer_id, func.coalesce(func.sum(Order.total_tomans), 0))
            .where(Order.status.in_(["paid", "provisioned"]))
            .group_by(Order.customer_id)
        )
    ).all()
    spend_map = {cid: int(total) for cid, total in spend_rows}

    nodes: Dict[int, Dict[str, Any]] = {}
    for c in customers:
        nodes[c.id] = {
            "id": c.id,
            "full_name": c.full_name or "بدون نام",
            "mobile": c.mobile or "—",
            "telegram_id": c.telegram_id,
            "telegram_username": c.telegram_username,
            "is_root": c.is_root,
            "is_approved": c.is_approved,
            "is_banned": c.is_banned,
            "referred_by_id": c.referred_by_id,
            "accounts_count": acc_counts.get(c.id, 0),
            "total_spent": spend_map.get(c.id, 0),
            "children": [],
            "direct_count": 0,
            "total_descendants": 0,
        }

    roots: List[Dict[str, Any]] = []
    for c in customers:
        node = nodes[c.id]
        parent_id = c.referred_by_id
        if parent_id is not None and parent_id in nodes and parent_id != c.id:
            nodes[parent_id]["children"].append(node)
        else:
            roots.append(node)

    def compute_counts(node: Dict[str, Any], visited: set[int]) -> int:
        if node["id"] in visited:
            return 0
        visited.add(node["id"])
        total = 0
        for child in node["children"]:
            total += 1 + compute_counts(child, visited)
        node["direct_count"] = len(node["children"])
        node["total_descendants"] = total
        return total

    for root in roots:
        compute_counts(root, set())

    return roots
