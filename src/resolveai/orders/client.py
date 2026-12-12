from __future__ import annotations

import json
import logging
import random
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from resolveai.db.session import set_tenant_context
from resolveai.orders.models import (
    CANCELLABLE_STATUSES,
    NON_REFUNDABLE_STATUSES,
    Approval,
    Customer,
    Escalation,
    Order,
    Refund,
)

logger = logging.getLogger(__name__)


class OrderNotFoundError(Exception):
    pass


class OrderNotCancellableError(Exception):
    pass


class OrderNotRefundableError(Exception):
    pass


class ApprovalExpiredError(Exception):
    pass


class SimulatedOmsError(Exception):
    """Raised when the injected failure rate fires, simulating a flaky order system."""


@dataclass
class OrderSnapshot:
    order_id: int
    customer_id: int
    customer_name: str
    customer_email: str
    product_name: str
    amount: float
    status: str
    created_at: datetime
    organization_id: str | None = None


class OrdersClient:
    """Tenant-aware order management client over SQLAlchemy sessions with row locking & atomic approvals."""

    def __init__(self, session_factory: sessionmaker[Session], failure_rate: float, approval_timeout_hours: int):
        self.session_factory = session_factory
        self.failure_rate = failure_rate
        self.approval_timeout_hours = approval_timeout_hours
        self._rng = random.Random()

    def _maybe_fail(self, operation: str) -> None:
        if self.failure_rate <= 0:
            return
        time.sleep(self._rng.uniform(0.005, 0.02))
        if self._rng.random() < self.failure_rate:
            logger.warning("Simulated OMS failure during %s", operation)
            raise SimulatedOmsError(f"Order system temporarily unavailable during {operation}")

    @staticmethod
    def _assert_tenant(entity_org: str | None, organization_id: str | None, label: str, entity_id: object) -> None:
        if organization_id is not None and entity_org != organization_id:
            raise OrderNotFoundError(f"No {label} found with id {entity_id}")

    @staticmethod
    def _get_order_locked(session: Session, order_id: int) -> Order | None:
        q = session.query(Order).filter(Order.id == order_id)
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            q = q.with_for_update()
        return q.one_or_none()

    def lookup_order(self, order_id: int, organization_id: str | None = None) -> OrderSnapshot:
        self._maybe_fail("order_lookup")
        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            order = session.get(Order, order_id)
            if order is None:
                raise OrderNotFoundError(f"No order found with id {order_id}")
            self._assert_tenant(order.organization_id, organization_id, "order", order_id)
            customer = session.get(Customer, order.customer_id)
            return OrderSnapshot(
                order_id=order.id,
                customer_id=order.customer_id,
                customer_name=customer.name if customer else "Unknown",
                customer_email=customer.email if customer else "",
                product_name=order.product_name,
                amount=order.amount,
                status=order.status,
                created_at=order.created_at,
                organization_id=order.organization_id,
            )

    def cancel_order(self, order_id: int, organization_id: str | None = None) -> OrderSnapshot:
        self._maybe_fail("cancel_order")
        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            order = self._get_order_locked(session, order_id)
            if order is None:
                raise OrderNotFoundError(f"No order found with id {order_id}")
            self._assert_tenant(order.organization_id, organization_id, "order", order_id)
            if order.status not in CANCELLABLE_STATUSES:
                raise OrderNotCancellableError(
                    f"Order {order_id} has status '{order.status}' and can no longer be cancelled"
                )
            order.status = "cancelled"
            session.commit()
            customer = session.get(Customer, order.customer_id)
            return OrderSnapshot(
                order_id=order.id,
                customer_id=order.customer_id,
                customer_name=customer.name if customer else "Unknown",
                customer_email=customer.email if customer else "",
                product_name=order.product_name,
                amount=order.amount,
                status=order.status,
                created_at=order.created_at,
                organization_id=order.organization_id,
            )

    def get_or_create_refund(
        self,
        order_id: int,
        amount: float,
        idempotency_key: str,
        reason: str,
        organization_id: str | None = None,
    ) -> Refund:
        """Idempotent by `idempotency_key`, enforcing positive amount, order eligibility, and total cap."""
        if amount is None or amount <= 0:
            raise OrderNotRefundableError("Refund amount must be greater than zero")

        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            existing = session.query(Refund).filter_by(idempotency_key=idempotency_key).one_or_none()
            if existing is not None:
                if organization_id is not None and existing.organization_id != organization_id:
                    raise OrderNotFoundError(f"No order found with id {order_id}")
                logger.info("Refund idempotency key %s already exists; returning existing refund", idempotency_key)
                return existing

            self._maybe_fail("refund_initiate")
            order = self._get_order_locked(session, order_id)
            if order is None:
                raise OrderNotFoundError(f"No order found with id {order_id}")
            self._assert_tenant(order.organization_id, organization_id, "order", order_id)

            if order.status in NON_REFUNDABLE_STATUSES:
                raise OrderNotRefundableError(
                    f"Order {order_id} has status '{order.status}' and cannot be refunded"
                )

            # Prevent exceeding original order total or creating concurrent duplicate pending refunds
            active_refunds = (
                session.query(Refund)
                .filter(
                    Refund.order_id == order_id,
                    Refund.status.in_(("pending_approval", "completed")),
                )
                .all()
            )
            already_allocated = sum(r.amount for r in active_refunds)
            if round(already_allocated + amount, 2) > round(order.amount, 2):
                raise OrderNotRefundableError(
                    f"Refund of ${amount:.2f} exceeds remaining refundable amount "
                    f"(${max(0.0, order.amount - already_allocated):.2f}) for order {order_id}"
                )

            refund = Refund(
                organization_id=organization_id or order.organization_id,
                order_id=order_id,
                amount=amount,
                idempotency_key=idempotency_key,
                status="pending_approval",
                reason=reason,
            )
            session.add(refund)
            session.flush()
            session.commit()
            return refund

    def complete_refund(self, refund_id: int) -> Refund:
        with self.session_factory() as session:
            # Refund completion may be called inside LangGraph resume without explicit org context
            set_tenant_context(session, None, is_super_admin=True)
            refund = session.get(Refund, refund_id)
            if refund is None:
                raise ValueError(f"No refund found with id {refund_id}")
            if refund.status == "completed":
                return refund
            if refund.status == "rejected":
                raise ValueError(f"Refund {refund_id} was rejected and cannot be completed")
            refund.status = "completed"
            refund.completed_at = datetime.now(timezone.utc)
            order = session.get(Order, refund.order_id)
            if order is not None:
                order.status = "refunded"
            session.flush()
            session.commit()
            return refund

    def reject_refund(self, refund_id: int) -> Refund:
        with self.session_factory() as session:
            set_tenant_context(session, None, is_super_admin=True)
            refund = session.get(Refund, refund_id)
            if refund is None:
                raise ValueError(f"No refund found with id {refund_id}")
            if refund.status == "completed":
                raise ValueError(f"Refund {refund_id} is already completed")
            refund.status = "rejected"
            session.flush()
            session.commit()
            return refund

    def get_or_create_approval(
        self,
        thread_id: str,
        refund_id: int | None,
        order_id: int | None,
        amount: float,
        *,
        organization_id: str | None = None,
        action_type: str = "refund",
        payload: dict | None = None,
        reason: str = "",
    ) -> Approval:
        """Idempotent by `refund_id` to prevent duplicate approvals on LangGraph resume."""
        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            if refund_id is not None:
                existing = session.query(Approval).filter_by(refund_id=refund_id).one_or_none()
                if existing is not None:
                    return existing

            approval = Approval(
                id=str(uuid.uuid4()),
                organization_id=organization_id,
                thread_id=thread_id,
                refund_id=refund_id,
                order_id=order_id,
                action_type=action_type,
                payload_json=json.dumps(payload or {}),
                reason=reason,
                amount=amount,
                status="pending",
                expires_at=datetime.now(timezone.utc) + timedelta(hours=self.approval_timeout_hours),
            )
            session.add(approval)
            session.flush()
            session.commit()
            return approval

    def get_approval(self, approval_id: str, organization_id: str | None = None) -> Approval | None:
        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            approval = session.get(Approval, approval_id)
            if approval is None:
                return None
            if organization_id is not None and approval.organization_id != organization_id:
                return None
            return approval

    def list_approvals(
        self,
        *,
        status: str | None = "pending",
        organization_id: str | None = None,
    ) -> list[Approval]:
        self.expire_stale_approvals(organization_id=organization_id)
        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            q = session.query(Approval)
            if organization_id is not None:
                q = q.filter(Approval.organization_id == organization_id)
            if status:
                q = q.filter(Approval.status == status)
            return q.order_by(Approval.created_at.desc()).all()

    def list_pending_approvals(self, organization_id: str | None = None) -> list[Approval]:
        return self.list_approvals(status="pending", organization_id=organization_id)

    def decide_approval(
        self,
        approval_id: str,
        approved: bool,
        *,
        decided_by: str | None = None,
        decision_reason: str | None = None,
        organization_id: str | None = None,
    ) -> Approval:
        """Atomic conditional update ensuring at most one concurrent caller can decide an approval."""
        self.expire_stale_approvals(organization_id=organization_id)
        now = datetime.now(timezone.utc)
        target_status = "approved" if approved else "rejected"

        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            approval = session.get(Approval, approval_id)
            if approval is None or (organization_id is not None and approval.organization_id != organization_id):
                raise ValueError(f"No approval found with id {approval_id}")
            if approval.status == "expired":
                raise ApprovalExpiredError(f"Approval {approval_id} has expired")
            if approval.status != "pending":
                raise ValueError(f"Approval {approval_id} already {approval.status}")

            stmt = (
                update(Approval)
                .where(Approval.id == approval_id, Approval.status == "pending")
                .values(
                    status=target_status,
                    decided_at=now,
                    decided_by=decided_by,
                    decision_reason=decision_reason,
                )
            )
            if organization_id is not None:
                stmt = stmt.where(Approval.organization_id == organization_id)

            res = session.execute(stmt)
            if res.rowcount != 1:
                session.rollback()
                raise ValueError(f"Approval {approval_id} was already decided concurrently")

            session.commit()
            updated = session.get(Approval, approval_id)
            assert updated is not None
            return updated

    def verify_approved_in_db(self, approval_id: str) -> bool:
        """Backend verification gate: never trust LLM claims of approval."""
        self.expire_stale_approvals()
        with self.session_factory() as session:
            set_tenant_context(session, None, is_super_admin=True)
            approval = session.get(Approval, approval_id)
            return bool(approval is not None and approval.status == "approved")

    def expire_stale_approvals(self, organization_id: str | None = None) -> list[Approval]:
        now = datetime.now(timezone.utc)
        expired: list[Approval] = []
        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            q = session.query(Approval).filter_by(status="pending")
            if organization_id is not None:
                q = q.filter(Approval.organization_id == organization_id)
            for approval in q.all():
                expires_at = approval.expires_at
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at < now:
                    approval.status = "expired"
                    approval.decided_at = now
                    expired.append(approval)
            if expired:
                session.commit()
        return expired

    def create_escalation(
        self,
        thread_id: str,
        reason: str,
        order_id: int | None = None,
        organization_id: str | None = None,
    ) -> Escalation:
        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            escalation = Escalation(
                organization_id=organization_id,
                thread_id=thread_id,
                order_id=order_id,
                reason=reason,
            )
            session.add(escalation)
            session.flush()
            session.commit()
            return escalation
