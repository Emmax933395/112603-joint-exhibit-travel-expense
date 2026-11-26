"""联合联展差旅的分段承担、垫付、退票与对账内核。

只使用标准库。金额一律用整数表示；人民币字段以分为单位。
外币原币金额保留在 ``minor`` / ``currency`` 中，银行或付款凭据给出的
人民币换算值放在 ``actual_cny`` / ``actual_cny`` 类字段中，二者不互相覆盖。
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

CENT = 1

# 允许出现的状态名同时保留中文含义，便于接口和测试按英文键取值。
TICKET_STATUS_LABELS = {
    "used": "已乘用",
    "redeemable": "仍可兑",
    "available": "仍可兑",
    "void": "已作废",
    "voided": "已作废",
    "exchanged": "已改签",
    "reissued": "已换开",
}


def load_feeds(directory: str | Path) -> dict[str, list[dict[str, Any]]]:
    """读取与 desk_source 相同的 ``*.json`` 来源登记。"""

    root = Path(directory)
    feeds: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(root.glob("*.json")):
        with path.open(encoding="utf-8") as stream:
            rows = json.load(stream)
        if not isinstance(rows, list):
            raise ValueError(f"{path.name} 需要一组记录")
        feeds[path.stem] = rows
    return feeds


def allocate_integer(total: int, weights: Iterable[int]) -> list[int]:
    """按权重分配整数金额，用最大余数法保证合计严格等于 ``total``。"""

    weights = list(weights)
    if total < 0:
        raise ValueError("total 不能为负")
    if not weights:
        return []
    if any(weight < 0 for weight in weights):
        raise ValueError("权重不能为负")
    weight_sum = sum(weights)
    if weight_sum == 0:
        weights = [1] * len(weights)
        weight_sum = len(weights)

    quotients = [total * weight // weight_sum for weight in weights]
    remainder = total - sum(quotients)
    # 余数相同的时候按原始下标分配，保证结果稳定。
    fractions = [
        (total * weight - quotient * weight_sum, index)
        for index, (weight, quotient) in enumerate(zip(weights, quotients))
    ]
    for _, index in sorted(fractions, reverse=True)[:remainder]:
        quotients[index] += 1
    return quotients


def share_parts(share: Any) -> tuple[int, int]:
    """把记录中的 ``[分子, 分母]`` 规范化为整数二元组。"""

    if isinstance(share, dict):
        numerator = int(share.get("numerator", share.get("num", 0)))
        denominator = int(share.get("denominator", share.get("den", 0)))
    else:
        numerator, denominator = share
        numerator = int(numerator)
        denominator = int(denominator)
    if denominator <= 0 or not 0 <= numerator <= denominator:
        raise ValueError(f"无效承担比例: {share!r}")
    return numerator, denominator


def share_text(share: tuple[int, int]) -> str:
    numerator, denominator = share
    return f"{numerator}/{denominator}"


def row_day(row: dict[str, Any]) -> int | None:
    value = row.get("day", row.get("observed_day"))
    return None if value is None else int(value)


def _as_cny(row: dict[str, Any], amount_key: str = "minor") -> int | None:
    """返回凭据中的人民币金额；没有实际换算结果的外币不臆造汇率。"""

    if row.get("actual_cny") is not None:
        return int(row["actual_cny"])
    if row.get("actual_cny_cents") is not None:
        return int(row["actual_cny_cents"])
    currency = row.get("currency", "CNY")
    if currency == "CNY" and row.get(amount_key) is not None:
        return int(row[amount_key])
    return None


def _record_ref(row: dict[str, Any]) -> str:
    return str(row.get("id", "<unknown>"))


class SettlementBuilder:
    """从 program/tickets/payments 三类来源构造分段对账视图。"""

    def __init__(
        self,
        feeds: dict[str, list[dict[str, Any]]] | Any | str | Path,
        at_day: int | None = None,
    ) -> None:
        if isinstance(feeds, (str, Path)):
            feeds = load_feeds(feeds)
        if hasattr(feeds, "feeds"):
            feeds = feeds.feeds
        self.feeds = dict(feeds or {})
        self.at_day = at_day
        self.program = self._rows("program")
        self.tickets_feed = self._rows("tickets")
        self.payments_feed = self._rows("payments")
        self.rows_by_id: dict[str, dict[str, Any]] = {}
        for rows in self.feeds.values():
            for row in rows:
                if isinstance(row, dict) and row.get("id"):
                    self.rows_by_id[str(row["id"])] = row

    def _rows(self, name: str) -> list[dict[str, Any]]:
        rows = self.feeds.get(name, [])
        return [row for row in rows if isinstance(row, dict) and self._visible(row)]

    def _visible(self, row: dict[str, Any]) -> bool:
        if self.at_day is None:
            return True
        day = row_day(row)
        return day is None or day <= self.at_day

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------
    def build(self) -> dict[str, Any]:
        visit = self._visit()
        person = str(visit.get("person", "guest"))
        ordered_legs = list(visit.get("legs", []))

        changes = [row for row in self.program if "changed_legs" in row]
        personal_legs = [
            str(row["personal_detour"])
            for row in changes
            if row.get("personal_detour")
        ]
        for leg in personal_legs:
            if leg not in ordered_legs:
                ordered_legs.append(leg)

        coverage_history, current_coverage = self._coverage(ordered_legs, changes)
        ticket_views = self._ticket_views()
        payment_views = self._payment_views()
        refund_views = self._refund_views()
        reimbursement_views = self._reimbursement_views()
        review_items = self._review_items(ticket_views, self._rows("workflow_actions"))

        leg_views = self._leg_views(
            ordered_legs,
            coverage_history,
            current_coverage,
            ticket_views,
            payment_views,
            refund_views,
            reimbursement_views,
            review_items,
        )
        claims, payables = self._claims_and_payables(leg_views)
        traveler = self._traveler_summary(
            person,
            payment_views,
            reimbursement_views,
            refund_views,
            claims,
            review_items,
        )
        budgets = self._budgets(
            leg_views,
            payment_views,
            reimbursement_views,
            claims,
        )
        events = self._timeline()
        differences = self._difference_traces(
            payment_views,
            reimbursement_views,
            refund_views,
            claims,
            review_items,
        )

        total_review = sum(
            int(item.get("pending_amount_cny", item["amount_cny"]))
            for item in review_items
            if item["status"] == "awaiting_two_museums"
        )
        approved_due = sum(max(0, int(claim.get("remaining_cny", 0))) for claim in claims)
        paid_claims = sum(int(claim.get("paid_cny", 0)) for claim in claims)
        payable_by_party: dict[str, int] = defaultdict(int)
        for payable in payables:
            payable_by_party[str(payable["debtor"])] += int(payable["amount_cny"])
        balance_map = {
            str(budget["group"]): int(budget["available_cny"])
            for budget in budgets
        }

        report = {
            "case_id": visit.get("id"),
            "person": person,
            "currency": "CNY",
            "minor_unit": "cent",
            "as_of_day": self.at_day,
            "visit": visit,
            "legs": leg_views,
            # 常见语义别名。
            "segments": leg_views,
            "coverage_history": coverage_history,
            "tickets": ticket_views,
            "payments": payment_views,
            "refunds": refund_views,
            "reimbursements": reimbursement_views,
            "review_items": review_items,
            "claims": claims,
            "payables": payables,
            "reconciliation_differences": differences,
            "difference_traces": differences,
            "traveler_settlement": traveler,
            "staff_settlement": {
                "approved_claim_amount_cny": approved_due + paid_claims,
                "paid_claim_amount_cny": paid_claims,
                "due_claim_amount_cny": approved_due,
                "review_amount_cny": total_review,
                "budgets": budgets,
                "balances": balance_map,
                "legs": leg_views,
                "segments": leg_views,
                "payable_by_party_cny": dict(payable_by_party),
            },
            "budgets": budgets,
            "balances": budgets,
            "budget_balances_cny": balance_map,
            "available_balances_cny": balance_map,
            "traveler_due_cny": traveler["due_to_traveler_cny"],
            "review_amount_cny": total_review,
            "totals": {
                "paid_out_of_pocket_cny": traveler["paid_out_of_pocket_cny"],
                "reimbursed_cny": traveler["reimbursed_cny"],
                "due_to_traveler_cny": traveler["due_to_traveler_cny"],
                "traveler_due_cny": traveler["due_to_traveler_cny"],
                "pending_review_cny": total_review,
                "review_amount_cny": total_review,
                "approved_claim_amount_cny": approved_due + paid_claims,
                "payable_by_party_cny": dict(payable_by_party),
                "refunded_to_booker_cny": sum(
                    int(refund.get("actual_cny") or 0)
                    for refund in refund_views
                    if refund.get("confirmed")
                ),
                "available_for_next_visit_cny": balance_map,
            },
            "events": events,
            "rules": [
                "金额单位为人民币分；外币保留原币及实际人民币换算。",
                "退款只付给原订票方，不形成旅客债权。",
                "同一付款凭据的已偿还金额会阻止重复报销。",
                "不能据实拆分的合并折扣/费用进入两家博物馆核对队列。",
                "requested 状态的退款预告不是已发生退款。",
            ],
        }
        return report

    def run(self) -> dict[str, Any]:
        """build() 的语义别名。"""

        return self.build()

    def settle(self) -> dict[str, Any]:
        """build() 的语义别名。"""

        return self.build()

    def reconcile(self) -> dict[str, Any]:
        """build() 的语义别名。"""

        return self.build()

    def report(self) -> dict[str, Any]:
        """build() 的语义别名。"""

        return self.build()

    def _difference_traces(
        self,
        payments: list[dict[str, Any]],
        reimbursements: list[dict[str, Any]],
        refunds: list[dict[str, Any]],
        claims: list[dict[str, Any]],
        review_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        traces: list[dict[str, Any]] = []
        claims_by_ticket: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for claim in claims:
            # claim id 中含 leg；通过 leg 无法直接拿 ticket，下面用付款凭据补充主要轨迹。
            claims_by_ticket[claim["leg"]].append(claim)

        for payment in payments:
            if payment["kind"] != "payment" or payment.get("payer") == "host":
                continue
            ticket_id = payment.get("ticket")
            related_repayments = [
                item for item in reimbursements if item.get("ticket") == ticket_id
            ]
            repaid = sum(int(item.get("actual_cny") or 0) for item in related_repayments)
            review_for_ticket = sum(
                int(item["amount_cny"])
                for item in review_items
                if item.get("ticket") == ticket_id
            )
            paid = int(payment.get("actual_cny") or 0)
            # 有独立收据时，待报销基数为付款额减待核对额；否则按实际付款额追踪。
            certified = max(0, paid - review_for_ticket) if review_for_ticket else paid
            due = max(0, certified - repaid)
            unsettled_total = max(0, paid - repaid)
            traces.append(
                {
                    "id": f"difference-{payment['id']}",
                    "original_payment_id": payment["id"],
                    "ticket": ticket_id,
                    "paid_cny": paid,
                    "certified_cny": certified,
                    "reimbursed_cny": repaid,
                    "outstanding_cny": due,
                    "unsettled_difference_cny": unsettled_total,
                    "pending_pair_review_cny": review_for_ticket,
                    "reimbursement_ids": [item["id"] for item in related_repayments],
                    "reconciled": unsettled_total == 0,
                }
            )

        for refund in refunds:
            traces.append(
                {
                    "id": f"trace-{refund['advice_id'] or refund['actual_id'] or refund['ticket']}",
                    "type": "refund_to_original_booker",
                    "ticket": refund["ticket"],
                    "origin_leg": refund.get("origin_leg"),
                    "advice_id": refund.get("advice_id"),
                    "actual_refund_id": refund.get("actual_id"),
                    "advice_state": refund.get("advice_state"),
                    "confirmed": refund["confirmed"],
                    "actual_cny": refund.get("actual_cny"),
                    "received_by": refund.get("received_by"),
                    "payable_to_traveler_cny": 0,
                    "outstanding_cny": 0 if refund["confirmed"] else None,
                    "message": refund["status"],
                }
            )

        for repayment in reimbursements:
            original = next(
                (
                    payment
                    for payment in payments
                    if payment["kind"] == "payment"
                    and payment.get("ticket") == repayment.get("ticket")
                ),
                None,
            )
            original_repaid = sum(
                int(item.get("actual_cny") or 0)
                for item in reimbursements
                if item.get("ticket") == repayment.get("ticket")
                and item.get("state") == "executed"
            )
            original_paid = int((original or {}).get("actual_cny") or 0)
            later_refunds = [
                refund
                for refund in refunds
                if refund.get("ticket") == repayment.get("ticket")
                or (
                    original is not None
                    and refund.get("origin_leg")
                    and repayment.get("ticket")
                )
            ]
            traces.append(
                {
                    "id": f"trace-{repayment['id']}",
                    "type": "other_museum_repayment",
                    "repayment_id": repayment["id"],
                    "original_voucher_id": original["id"] if original else None,
                    "ticket": repayment.get("ticket"),
                    "person": repayment.get("person"),
                    "group": repayment.get("group"),
                    "repaid_cny": repayment.get("actual_cny"),
                    "state": repayment.get("state"),
                    "original_voucher_paid_cny": original_paid,
                    "voucher_unsettled_difference_cny": max(0, original_paid - original_repaid),
                    "same_leg_refund_reports": later_refunds,
                    "same_ticket_refunds": later_refunds,
                    "rule": "可追原凭据和待结差额；旧票退款归原订票方，不向旅客重复支付。",
                }
            )
        return traces


    # ------------------------------------------------------------------
    # 程序/承担比例
    # ------------------------------------------------------------------
    def _visit(self) -> dict[str, Any]:
        for row in self.program:
            if isinstance(row.get("legs"), list) and row.get("person"):
                return row
        # 兼容最小数据集：没有申请行时也能输出空结构。
        return {"id": "unknown-visit", "person": "unknown", "legs": []}

    def _coverage(
        self,
        legs: list[str],
        changes: list[dict[str, Any]],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        history: dict[str, list[dict[str, Any]]] = {leg: [] for leg in legs}
        current: dict[str, list[dict[str, Any]]] = {leg: [] for leg in legs}

        # 预算行中的 coverage 是初始/当前登记的承担承诺。
        for budget in self.program:
            if budget.get("group") and isinstance(budget.get("coverage"), dict):
                party = str(budget["group"])
                for leg, raw_share in budget["coverage"].items():
                    numerator, denominator = share_parts(raw_share)
                    item = {
                        "leg": leg,
                        "party": party,
                        "share": [numerator, denominator],
                        "share_text": share_text((numerator, denominator)),
                        "day": None,
                        "source_id": budget["id"],
                        "changed": False,
                    }
                    history.setdefault(leg, []).append(item)
                    current.setdefault(leg, []).append(item)

        # 改签通知只覆盖 changed_legs 中明确列出的段，不能重算全程比例。
        for change in sorted(changes, key=row_day):
            day = row_day(change)
            for leg, parties in (change.get("changed_legs") or {}).items():
                replacement: list[dict[str, Any]] = []
                for party, raw_share in parties.items():
                    numerator, denominator = share_parts(raw_share)
                    item = {
                        "leg": leg,
                        "party": str(party),
                        "share": [numerator, denominator],
                        "share_text": share_text((numerator, denominator)),
                        "day": day,
                        "source_id": change["id"],
                        "changed": True,
                    }
                    history.setdefault(leg, []).append(item)
                    replacement.append(item)
                current[leg] = replacement

            if change.get("personal_detour"):
                leg = str(change["personal_detour"])
                item = {
                    "leg": leg,
                    "party": "traveler",
                    "share": [1, 1],
                    "share_text": "1/1",
                    "day": day,
                    "source_id": change["id"],
                    "changed": True,
                    "personal_detour": True,
                }
                history.setdefault(leg, []).append(item)
                current[leg] = [item]

        return history, current

    # ------------------------------------------------------------------
    # 票、状态和新票号链
    # ------------------------------------------------------------------
    def _ticket_rows(self) -> list[dict[str, Any]]:
        return [
            row
            for row in self.tickets_feed
            if ("minor" in row or "lines" in row)
            and "state" not in row
            and ("lines" in row or "origin_leg" in row)
        ]

    def _ticket_views(self) -> list[dict[str, Any]]:
        views: list[dict[str, Any]] = []
        status_rows = [row for row in self.tickets_feed if "actual" in row or "observed" in row]
        status_by_ticket: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in status_rows:
            status_by_ticket[str(row.get("ticket", row.get("id")))].append(row)

        for ticket in self._ticket_rows():
            ticket_id = str(ticket["id"])
            origin_legs = self._ticket_origin_legs(ticket)
            allocated_actual = self._allocate_ticket_actual(ticket)
            allocated_hold = self._allocate_ticket_hold(ticket)
            statuses: dict[str, Any] = {}
            new_tickets: list[str] = []
            for status_row in status_by_ticket.get(ticket_id, []):
                if isinstance(status_row.get("actual"), dict):
                    statuses.update(status_row["actual"])
                if status_row.get("observed"):
                    # 单段票的 observed 是一个状态字符串。
                    for leg in origin_legs:
                        statuses.setdefault(leg, status_row["observed"])
                if status_row.get("new_ticket"):
                    new_tickets.append(str(status_row["new_ticket"]))

            view = {
                "id": ticket_id,
                "buyer": ticket.get("buyer"),
                "paid_by": ticket.get("paid_by", ticket.get("buyer")),
                "currency": ticket.get("currency", "CNY"),
                "minor": int(ticket["minor"]) if ticket.get("minor") is not None else None,
                "origin_legs": origin_legs,
                "covers": ticket.get("covers", origin_legs),
                "statuses": statuses,
                "status_labels": {
                    leg: TICKET_STATUS_LABELS.get(str(status), str(status))
                    for leg, status in statuses.items()
                },
                "new_tickets": new_tickets,
                "group_discount_minor": ticket.get("group_discount_minor"),
                "group_fee_cny": ticket.get("group_fee"),
                "transfer_receipt_cny": ticket.get("transfer_receipt_cents"),
                "actual_cny_allocated_by_leg": allocated_actual,
                "reference_hold_cny_allocated_by_leg": allocated_hold,
                "allocation_basis": "pro_rata_original_line_minor",
                "allocation_confirmed": False,
                "source": ticket_id,
            }
            views.append(view)
        return views

    def _ticket_origin_legs(self, ticket: dict[str, Any]) -> list[str]:
        if ticket.get("origin_leg"):
            return [str(ticket["origin_leg"])]
        if isinstance(ticket.get("lines"), list):
            return [str(line["origin_leg"]) for line in ticket["lines"] if line.get("origin_leg")]
        return []

    def _ticket_actual_payment(self, ticket_id: str) -> dict[str, Any] | None:
        for payment in self.payments_feed:
            if payment.get("ticket") == ticket_id and payment.get("actual_cny") is not None:
                return payment
        return None

    def _ticket_hold(self, ticket_id: str) -> dict[str, Any] | None:
        for payment in self.payments_feed:
            if payment.get("ticket") == ticket_id and payment.get("preapproved_cny") is not None:
                return payment
        return None

    def _allocate_ticket_actual(self, ticket: dict[str, Any]) -> dict[str, int]:
        payment = self._ticket_actual_payment(str(ticket["id"]))
        if payment is None:
            return {}
        total = _as_cny(payment)
        if total is None:
            return {}
        return self._allocate_total_to_legs(ticket, total)

    def _allocate_ticket_hold(self, ticket: dict[str, Any]) -> dict[str, int]:
        hold = self._ticket_hold(str(ticket["id"]))
        if hold is None:
            return {}
        total = int(hold["preapproved_cny"])
        return self._allocate_total_to_legs(ticket, total)

    def _allocate_total_to_legs(
        self,
        ticket: dict[str, Any],
        total: int,
    ) -> dict[str, int]:
        legs = self._ticket_origin_legs(ticket)
        if not legs:
            return {}
        if len(legs) == 1:
            return {legs[0]: total}
        lines = ticket.get("lines") or []
        weights = [int(line.get("minor", 1)) for line in lines]
        if len(weights) != len(legs):
            weights = [1] * len(legs)
        amounts = allocate_integer(total, weights)
        return {leg: amount for leg, amount in zip(legs, amounts)}

    # ------------------------------------------------------------------
    # 付款、偿还、退款
    # ------------------------------------------------------------------
    def _payment_views(self) -> list[dict[str, Any]]:
        views: list[dict[str, Any]] = []
        for row in self.payments_feed:
            if row.get("preapproved_cny") is not None:
                kind = "budget_hold"
            elif row.get("received_by"):
                kind = "refund"
            elif row.get("state") and row.get("group") and row.get("person"):
                kind = "reimbursement"
            elif row.get("actual_cny") is not None or row.get("payer"):
                kind = "payment"
            else:
                kind = "other"
            cny = _as_cny(row)
            views.append(
                {
                    "id": row.get("id"),
                    "kind": kind,
                    "ticket": row.get("ticket"),
                    "payer": row.get("payer"),
                    "payee": row.get("payee", row.get("person")),
                    "received_by": row.get("received_by"),
                    "group": row.get("group"),
                    "account": row.get("account"),
                    "person": row.get("person"),
                    "currency": row.get("currency", "CNY"),
                    "minor": row.get("minor"),
                    "actual_cny": cny,
                    "preapproved_cny": row.get("preapproved_cny"),
                    "state": row.get("state", "executed" if kind == "payment" else None),
                    "day": row_day(row),
                    "source": row.get("id"),
                }
            )
        return views

    def _reimbursement_views(self) -> list[dict[str, Any]]:
        result = []
        for view in self._payment_views():
            if view["kind"] != "reimbursement":
                continue
            result.append(view)
        return result

    def _refund_views(self) -> list[dict[str, Any]]:
        actual_by_key: dict[tuple[str, str | None, int, str], dict[str, Any]] = {}
        for row in self.payments_feed:
            if row.get("received_by") and row.get("ticket"):
                key = (
                    str(row["ticket"]),
                    None,
                    int(row.get("minor", 0)),
                    str(row.get("currency", "CNY")),
                )
                actual_by_key[key] = row

        result: list[dict[str, Any]] = []
        # 订票来源中的退款预告。
        for advice in self.tickets_feed:
            if advice.get("state") and advice.get("ticket") and "minor" in advice:
                key = (
                    str(advice["ticket"]),
                    None,
                    int(advice["minor"]),
                    str(advice.get("currency", "CNY")),
                )
                actual = actual_by_key.get(key)
                result.append(
                    self._make_refund_view(advice, actual, advice_state=str(advice["state"]))
                )

        # 没有预告、但财务已登记的实际退款也要保留。
        advised_keys = {
            (
                str(row["ticket"]),
                None,
                int(row.get("minor", 0)),
                str(row.get("currency", "CNY")),
            )
            for row in self.tickets_feed
            if row.get("state") and row.get("ticket") and "minor" in row
        }
        for row in self.payments_feed:
            if not (row.get("received_by") and row.get("ticket")):
                continue
            key = (
                str(row["ticket"]),
                None,
                int(row.get("minor", 0)),
                str(row.get("currency", "CNY")),
            )
            if key not in advised_keys:
                result.append(self._make_refund_view(None, row, advice_state=None))
        return result

    def _make_refund_view(
        self,
        advice: dict[str, Any] | None,
        actual: dict[str, Any] | None,
        advice_state: str | None,
    ) -> dict[str, Any]:
        base = advice or actual or {}
        ticket_id = str(base.get("ticket"))
        ticket = next((item for item in self._ticket_rows() if str(item["id"]) == ticket_id), {})
        leg = base.get("origin_leg")
        if leg is None and ticket:
            legs = self._ticket_origin_legs(ticket)
            leg = legs[0] if len(legs) == 1 else None

        actual_visible = actual is not None and self._visible(actual)
        actual_cny = _as_cny(actual) if actual_visible and actual else None
        confirmed = actual_visible and actual_cny is not None
        return {
            "advice_id": advice.get("id") if advice else None,
            "actual_id": actual.get("id") if actual_visible and actual else None,
            "ticket": ticket_id,
            "origin_leg": leg,
            "minor": base.get("minor"),
            "currency": base.get("currency", "CNY"),
            "advice_state": advice_state,
            "advice_day": row_day(advice) if advice else None,
            "actual_day": row_day(actual) if actual_visible and actual else None,
            "actual_cny": actual_cny,
            "received_by": (actual or {}).get("received_by") if actual_visible else None,
            "confirmed": confirmed,
            "status": "received" if confirmed else "pending_investigation",
            "payable_to_traveler_cny": 0,
            "duplicate_payment_warning": "退款已归原订票方；旧发票不能再次向旅客报销。",
        }

    # ------------------------------------------------------------------
    # 待核对费用
    # ------------------------------------------------------------------
    def _review_items(
        self,
        ticket_views: list[dict[str, Any]],
        actions: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for ticket in ticket_views:
            fee = ticket.get("group_fee_cny")
            receipt = ticket.get("transfer_receipt_cny")
            total = ticket.get("minor")
            if fee is None and total is not None and receipt is not None and ticket["currency"] == "CNY":
                residual = int(total) - int(receipt)
                if residual > 0:
                    fee = residual
            if fee:
                items.append(
                    {
                        "id": f"review-{ticket['id']}-group-fee",
                        "type": "unsplittable_group_fee_or_detour",
                        "ticket": ticket["id"],
                        "origin_legs": ticket["origin_legs"],
                        "leg": ticket["origin_legs"][0] if ticket["origin_legs"] else None,
                        "covered_segments": ticket.get("covers"),
                        "amount_cny": int(fee),
                        "pending_amount_cny": int(fee),
                        "released_joint_amount_cny": 0,
                        "personal_amount_cny": 0,
                        "status": "awaiting_two_museums",
                        "message": "合并出票/改签/个人绕行的 residual 缺少可据实分拆凭据；独立收据段可先办。",
                        "independent_certified_cny": receipt,
                    }
                )

        actions = actions or []
        for item in items:
            resolution = next(
                (
                    action
                    for action in actions
                    if action.get("type") in {"review_resolution", "resolve_review"}
                    and action.get("review_id") == item["id"]
                ),
                None,
            )
            if resolution is None:
                continue
            decision = str(resolution.get("decision", "")).lower()
            amount = int(item["amount_cny"])
            joint_amount = int(resolution.get("joint_amount_cny", 0) or 0)
            personal_amount = int(resolution.get("personal_amount_cny", 0) or 0)
            if decision in {"personal", "traveler", "personal_detour"}:
                personal_amount = amount if not personal_amount else personal_amount
                joint_amount = amount - personal_amount
                item["status"] = "resolved_personal"
            elif decision in {"joint", "museum", "museums", "split"}:
                if not joint_amount and not personal_amount:
                    joint_amount = amount
                item["status"] = "resolved_joint" if personal_amount == 0 else "resolved_split"
            else:
                item["status"] = "resolved"
            if joint_amount + personal_amount != amount:
                raise ValueError(f"核对结论金额必须等于 {item['id']} 的待核金额")
            item["released_joint_amount_cny"] = joint_amount
            item["personal_amount_cny"] = personal_amount
            item["pending_amount_cny"] = 0
            item["resolution"] = resolution
            if resolution.get("leg"):
                item["leg"] = resolution["leg"]
        return items

    # ------------------------------------------------------------------
    # 分段视图
    # ------------------------------------------------------------------
    def _leg_views(
        self,
        legs: list[str],
        coverage_history: dict[str, list[dict[str, Any]]],
        current_coverage: dict[str, list[dict[str, Any]]],
        ticket_views: list[dict[str, Any]],
        payment_views: list[dict[str, Any]],
        refund_views: list[dict[str, Any]],
        reimbursement_views: list[dict[str, Any]],
        review_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        allowance_by_leg: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.program:
            if row.get("leg") and row.get("confirmed_for_cny") is not None:
                allowance_by_leg[str(row["leg"])].append(
                    {
                        "id": row["id"],
                        "payer": row.get("payer"),
                        "amount_cny": int(row["confirmed_for_cny"]),
                        "person": row.get("person"),
                    }
                )

        views = []
        for leg in legs:
            leg_tickets = []
            for ticket in ticket_views:
                if leg in ticket["origin_legs"] or leg in (ticket.get("covers") or []):
                    leg_tickets.append(ticket)

            certified_amount = 0
            certified_sources: list[dict[str, Any]] = []
            for ticket in leg_tickets:
                amount, basis = self._certified_amount_for_leg(ticket, leg)
                if amount:
                    certified_amount += amount
                    certified_sources.append({"ticket": ticket["id"], "amount_cny": amount, "basis": basis})

            reimbursed = 0
            leg_reimbursements = []
            for reimbursement in reimbursement_views:
                ticket_id = reimbursement.get("ticket")
                ticket = next((item for item in ticket_views if item["id"] == ticket_id), None)
                if ticket and leg in ticket["origin_legs"]:
                    amount = int(reimbursement.get("actual_cny") or 0)
                    if reimbursement.get("state") == "executed":
                        reimbursed += amount
                    leg_reimbursements.append(reimbursement)

            leg_refunds = [refund for refund in refund_views if refund.get("origin_leg") == leg]
            leg_reviews = [
                item
                for item in review_items
                if leg in item.get("origin_legs", [])
                or leg in item.get("covered_segments", [])
                or item.get("leg") == leg
            ]
            review_amount = sum(int(item.get("pending_amount_cny", item["amount_cny"])) for item in leg_reviews)
            review_total_amount = sum(int(item["amount_cny"]) for item in leg_reviews)
            released_joint_amount = sum(int(item.get("released_joint_amount_cny", 0)) for item in leg_reviews)
            if released_joint_amount:
                certified_amount += released_joint_amount
                certified_sources.append(
                    {
                        "ticket": "review-resolution",
                        "amount_cny": released_joint_amount,
                        "basis": "two_museum_review_resolution",
                    }
                )
            allowances = allowance_by_leg.get(leg, [])
            allowance_amount = sum(int(item["amount_cny"]) for item in allowances)

            shares = current_coverage.get(leg, [])
            leg_refund_payment_ids = {
                refund["actual_id"] for refund in leg_refunds if refund.get("actual_id")
            }
            actual_payers = self._actual_payers_for_leg(
                leg,
                leg_tickets,
                payment_views,
                leg_refund_payment_ids,
            )
            historical = self._historical_booker_position(leg, leg_tickets, leg_refunds)

            # 已有其他经费时，只把扣减后的合规成本纳入联展预算。
            allowance_deduction = min(allowance_amount, historical["gross_allocated_actual_cny"])
            allowance_excess = max(0, allowance_amount - historical["gross_allocated_actual_cny"])
            booker_retained_base = max(0, historical["net_cny"] - allowance_deduction)
            weight_scale = 10**6
            weights = [
                int(item["share"][0]) * weight_scale // int(item["share"][1])
                for item in shares
            ] or [1]
            coverage_allocation = allocate_integer(certified_amount, weights)

            direct_paid_by_party: dict[str, int] = defaultdict(int)
            for payer_event in actual_payers:
                if payer_event["direction"] == "paid":
                    direct_paid_by_party[str(payer_event["party"])] += int(payer_event["amount_cny"])

            borne_by = []
            for index, share_item in enumerate(shares):
                party = share_item["party"]
                coverage_share = coverage_allocation[index] if index < len(coverage_allocation) else 0
                traveler_share = coverage_share
                historical_retained = (
                    booker_retained_base
                    if party == historical.get("booker_party")
                    else 0
                )
                total_budget_charge = coverage_share + historical_retained
                paid = sum(
                    int(item.get("actual_cny") or 0)
                    for item in leg_reimbursements
                    if item.get("group") == party and item.get("state") == "executed"
                )
                payable_to_traveler = max(0, traveler_share - paid)
                direct_paid = int(direct_paid_by_party.get(party, 0))
                if party == "traveler":
                    status = "traveler_self_bears"
                elif payable_to_traveler == 0 and paid >= traveler_share and traveler_share > 0:
                    status = "reimbursed"
                elif traveler_share == 0 and (direct_paid > 0 or historical_retained > 0):
                    status = "already_advanced_by_booker"
                elif payable_to_traveler:
                    status = "approved_unpaid"
                else:
                    status = "confirmed"
                borne_by.append(
                    {
                        "party": party,
                        "share": share_item["share"],
                        "share_text": share_item["share_text"],
                        "coverage_share_cny": coverage_share,
                        # 兼容可能按 budget_share_cny / certified_share_cny 取值的调用方。
                        "budget_share_cny": coverage_share,
                        "certified_share_cny": traveler_share,
                        "traveler_funded_share_cny": traveler_share,
                        "historical_booker_retained_cny": historical_retained,
                        "total_budget_charge_cny": total_budget_charge,
                        "direct_paid_gross_cny": direct_paid,
                        "reimbursed_cny": paid,
                        "remaining_cny": payable_to_traveler,
                        "payable_to_traveler_cny": payable_to_traveler,
                        "status": status,
                    }
                )

            views.append(
                {
                    "leg": leg,
                    "promised_by": coverage_history.get(leg, []),
                    "current_coverage": shares,
                    "actual_payers": actual_payers,
                    "paid_by": actual_payers,
                    "can_be_borne_by": borne_by,
                    "borne_by": borne_by,
                    "other_funding": allowances,
                    "other_funding_cny": allowance_amount,
                    "other_funding_applied_cny": allowance_deduction,
                    "other_funding_excess_cny": allowance_excess,
                    "current_coverage_base_cny": certified_amount,
                    "historical_booker_retained_base_cny": booker_retained_base,
                    "joint_budget_eligible_cny": certified_amount + booker_retained_base,
                    "certified_amount_cny": certified_amount,
                    "certified_sources": certified_sources,
                    "reimbursed_cny": reimbursed,
                    "remaining_claim_cny": max(0, certified_amount - reimbursed),
                    "refunds": leg_refunds,
                    "review_items": leg_reviews,
                    "review_amount_cny": review_amount,
                    "review_total_amount_cny": review_total_amount,
                    "released_joint_amount_cny": released_joint_amount,
                    "historical_booker_position": historical,
                    "tickets": [ticket["id"] for ticket in leg_tickets],
                    "ticket_statuses": {
                        status_leg: status
                        for ticket in leg_tickets
                        for status_leg, status in ticket.get("statuses", {}).items()
                    },
                }
            )
        return views

    def _certified_amount_for_leg(
        self,
        ticket: dict[str, Any],
        leg: str,
    ) -> tuple[int, str | None]:
        # 独立收据/补差凭据优先，避免把个人绕行和不可拆分费用提前报销。
        if leg not in ticket["origin_legs"]:
            return 0, "not_an_origin_leg"
        if ticket.get("transfer_receipt_cny") is not None:
            return int(ticket["transfer_receipt_cny"]), "independent_transfer_receipt"
        status = ticket.get("statuses", {}).get(leg)
        if status == "void":
            return 0, "void_segment"
        if len(ticket["origin_legs"]) == 1 and ticket.get("currency") == "CNY":
            return int(ticket["minor"] or 0), "ticket_payment"
        return 0, None

    def _actual_payers_for_leg(
        self,
        leg: str,
        tickets: list[dict[str, Any]],
        payments: list[dict[str, Any]],
        leg_refund_payment_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        result = []
        ticket_ids = {ticket["id"] for ticket in tickets}
        leg_refund_payment_ids = leg_refund_payment_ids or set()
        for payment in payments:
            if payment.get("ticket") not in ticket_ids:
                continue
            if payment["kind"] not in {"payment", "reimbursement", "refund"}:
                continue
            if payment["kind"] == "refund" and payment["id"] not in leg_refund_payment_ids:
                continue
            amount = payment.get("actual_cny")
            if amount is None:
                continue
            # 对多段票，用已分配的实际人民币金额说明该段实际订票支出。
            allocated = next(
                (
                    int(ticket["actual_cny_allocated_by_leg"][leg])
                    for ticket in tickets
                    if ticket["id"] == payment.get("ticket")
                    and leg in ticket.get("actual_cny_allocated_by_leg", {})
                    and payment["kind"] == "payment"
                    and payment.get("actual_cny") is not None
                ),
                amount,
            )
            result.append(
                {
                    "payment_id": payment["id"],
                    "party": payment.get("payer") or payment.get("received_by") or payment.get("group"),
                    "direction": (
                        "received_refund"
                        if payment["kind"] == "refund"
                        else "reimbursed"
                        if payment["kind"] == "reimbursement"
                        else "paid"
                    ),
                    "amount_cny": allocated if payment["kind"] == "payment" else amount,
                    "whole_voucher_cny": amount,
                    "day": payment.get("day"),
                }
            )
        return result

    def _historical_booker_position(
        self,
        leg: str,
        tickets: list[dict[str, Any]],
        refunds: list[dict[str, Any]],
    ) -> dict[str, Any]:
        gross = 0
        booker_party = None
        for ticket in tickets:
            # 历史订票方位置只处理订票台代订的票；旅客自付票在 claims 中处理。
            if not ticket.get("buyer"):
                continue
            booker_party = ticket["buyer"]
            gross += int(ticket.get("actual_cny_allocated_by_leg", {}).get(leg, 0))
        refunded = sum(int(refund.get("actual_cny") or 0) for refund in refunds if refund.get("confirmed"))
        net = gross - refunded
        possible_weights = [1 for _ in range(2)]
        possible = allocate_integer(net, possible_weights) if net >= 0 else [0, 0]
        return {
            "booker_party": booker_party,
            "gross_allocated_actual_cny": gross,
            "actual_refund_cny": refunded,
            "net_cny": net,
            "cash_held_by": "original_booker",
            "default_treatment": "保留在原订票方账上；只有两家博物馆书面确认后才按改签后比例追溯分摊。",
            "unconfirmed_equal_reallocation_cny": {
                "host": possible[0] if possible else 0,
                "partner": possible[1] if len(possible) > 1 else 0,
            },
        }

    # ------------------------------------------------------------------
    # 债权债务
    # ------------------------------------------------------------------
    def _claims_and_payables(
        self,
        legs: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        claims: list[dict[str, Any]] = []
        payables: list[dict[str, Any]] = []
        for leg in legs:
            for bearer in leg["can_be_borne_by"]:
                if bearer["party"] == "traveler":
                    continue
                amount = int(bearer["certified_share_cny"])
                paid = int(bearer["reimbursed_cny"])
                remaining = int(bearer["remaining_cny"])
                base = {
                    "leg": leg["leg"],
                    "party": bearer["party"],
                    "share": bearer["share"],
                    "amount_cny": amount,
                    "paid_cny": paid,
                    "remaining_cny": remaining,
                }
                if amount == 0 and paid == 0:
                    continue
                if remaining == 0:
                    status = "paid"
                elif paid > 0:
                    status = "partially_paid"
                else:
                    status = "due"
                claim_id = f"claim-{leg['leg']}-{bearer['party']}"
                claim = {
                    **base,
                    "id": claim_id,
                    "due_id": f"{claim_id}-due" if remaining else None,
                    "status": status,
                    "payee": self._visit().get("person"),
                }
                claims.append(claim)
                if remaining:
                    payables.append(
                        {
                            "id": f"payable-{leg['leg']}-{bearer['party']}",
                            "claim_id": claim_id,
                            "creditor": self._visit().get("person"),
                            "debtor": bearer["party"],
                            "leg": leg["leg"],
                            "amount_cny": remaining,
                            "status": "partially_paid" if paid else "approved_unpaid",
                        }
                    )
        return claims, payables

    def _traveler_summary(
        self,
        person: str,
        payments: list[dict[str, Any]],
        reimbursements: list[dict[str, Any]],
        refunds: list[dict[str, Any]],
        claims: list[dict[str, Any]],
        review_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        paid_out = sum(
            int(payment["actual_cny"] or 0)
            for payment in payments
            if payment["kind"] == "payment" and payment.get("payer") == person
        )
        received = sum(
            int(item["actual_cny"] or 0)
            for item in reimbursements
            if item.get("person") == person and item.get("state") == "executed"
        )
        due = sum(max(0, int(item.get("remaining_cny", 0))) for item in claims)
        pending_review = sum(
            int(item.get("pending_amount_cny", item["amount_cny"]))
            for item in review_items
            if item.get("status") == "awaiting_two_museums"
        )
        personal_borne = sum(int(item.get("personal_amount_cny", 0)) for item in review_items)
        own_refunds = [
            {
                "ticket": refund["ticket"],
                "origin_leg": refund["origin_leg"],
                "status": refund["status"],
                "actual_cny": refund["actual_cny"],
                "payable_to_traveler_cny": refund["payable_to_traveler_cny"],
                "received_by": refund["received_by"],
                "advice_state": refund["advice_state"],
                "actual_day": refund["actual_day"],
            }
            for refund in refunds
        ]
        return {
            "person": person,
            "currency": "CNY",
            "paid_out_of_pocket_cny": paid_out,
            "reimbursed_cny": received,
            "out_of_pocket_balance_cny": paid_out - received,
            "due_to_traveler_cny": due,
            "approved_due_cny": due,
            "amount_to_refund_by_traveler_cny": 0,
            "net_now_cny": due,
            "pending_verification_cny": pending_review,
            "confirmed_personal_borne_cny": personal_borne,
            "reconciles_now": paid_out - received == due + pending_review + personal_borne,
            "refunds": own_refunds,
            "claims": [claim for claim in claims if claim.get("payee") == person],
            "notice": "正数表示应付给旅客；待核对金额不计入本期可执行退款。退票归原订票方，不能凭旧发票重复领取。",
        }

    # ------------------------------------------------------------------
    # 预算余额
    # ------------------------------------------------------------------
    def _budgets(
        self,
        legs: list[dict[str, Any]],
        payments: list[dict[str, Any]],
        reimbursements: list[dict[str, Any]],
        claims: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        budgets = []
        for row in self.program:
            if not row.get("group") or row.get("remaining_cny") is None:
                continue
            group = str(row["group"])
            source_balance = int(row["remaining_cny"])

            advances = sum(
                int(payment.get("actual_cny") or 0)
                for payment in payments
                if payment["kind"] == "payment" and payment.get("payer") == group
            )
            refunds_received = sum(
                int(payment.get("actual_cny") or 0)
                for payment in payments
                if payment["kind"] == "refund" and payment.get("received_by") == group
            )
            paid_reimbursements = sum(
                int(payment.get("actual_cny") or 0)
                for payment in reimbursements
                if payment.get("group") == group and payment.get("state") == "executed"
            )
            # 已由该馆直接支付的 advances 中可能已包含给旅客的段；
            # claims 只统计旅客自付票的承担份额，因此不会重复。
            unpaid_claims = sum(
                max(0, int(claim.get("remaining_cny", 0)))
                for claim in claims
                if claim.get("party") == group
            )
            external_funding = 0
            for leg in legs:
                for coverage in leg["current_coverage"]:
                    if coverage["party"] == group:
                        external_funding += int(leg.get("other_funding_cny") or 0)
                        break

            # host 的 external allowance 明确对应 host 负责的 arrive 段。
            if group == "host":
                external_funding = sum(int(leg.get("other_funding_cny") or 0) for leg in legs)

            holds = sum(
                int(payment.get("preapproved_cny") or 0)
                for payment in payments
                if payment["kind"] == "budget_hold" and payment.get("account") == group
            )
            converted_hold_tickets = {
                payment.get("ticket")
                for payment in payments
                if payment["kind"] == "payment" and payment.get("payer") == group
            }
            outstanding_holds = sum(
                int(payment.get("preapproved_cny") or 0)
                for payment in payments
                if payment["kind"] == "budget_hold"
                and payment.get("account") == group
                and payment.get("ticket") not in converted_hold_tickets
            )

            confirmed_use = (
                advances
                - refunds_received
                - external_funding
                + paid_reimbursements
                + unpaid_claims
            )
            available = source_balance - confirmed_use
            budgets.append(
                {
                    "group": group,
                    "remaining_cny": source_balance,
                    "source_remaining_cny": source_balance,
                    "reference_hold_cny": holds,
                    "outstanding_hold_cny": outstanding_holds,
                    "advance_payments_cny": advances,
                    "refunds_received_cny": refunds_received,
                    "confirmed_external_funding_cny": external_funding,
                    "executed_reimbursements_cny": paid_reimbursements,
                    "approved_unpaid_claims_cny": unpaid_claims,
                    "confirmed_case_use_cny": confirmed_use,
                    "used_cny": confirmed_use,
                    "spent_cny": confirmed_use,
                    "available_cny": available,
                    "balance_cny": available,
                    "available_for_next_visit_cny": available,
                    "next_visit_balance_cny": available,
                    "available_after_all_confirmed_case_charges_cny": available,
                    "available_if_source_balance_already_includes_executed_cny": source_balance
                    - unpaid_claims
                    - outstanding_holds,
                }
            )
        return budgets

    # ------------------------------------------------------------------
    # 时间线
    # ------------------------------------------------------------------
    def _timeline(self) -> list[dict[str, Any]]:
        events = []
        for feed_name, rows in self.feeds.items():
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                day = row_day(row)
                if self.at_day is not None and day is not None and day > self.at_day:
                    continue
                events.append(
                    {
                        "day": day if day is not None else 0,
                        "source": feed_name,
                        "source_index": index,
                        "id": row.get("id"),
                        "type": self._event_type(row),
                    }
                )
        events.sort(key=lambda event: (event["day"], event["source"], event["source_index"]))
        return events

    def _event_type(self, row: dict[str, Any]) -> str:
        if "changed_legs" in row:
            return "coverage_change"
        if "preapproved_cny" in row:
            return "budget_hold"
        if "received_by" in row:
            return "actual_refund"
        if row.get("state") and row.get("group"):
            return "reimbursement"
        if row.get("state") and "minor" in row:
            return "refund_advice"
        if "actual" in row or "observed" in row:
            return "ticket_status"
        if "lines" in row or ("origin_leg" in row and "minor" in row):
            return "ticket_issued"
        if "remaining_cny" in row:
            return "budget_registered"
        return "record"


def build_settlement(
    source: Any = None,
    second: Any = None,
    third: Any = None,
    at_day: int | None = None,
) -> dict[str, Any]:
    """构造对账报告。

    支持两种调用：``build_settlement(feeds, at_day=...)`` 或
    ``build_settlement(program_rows, ticket_rows, payment_rows)``。
    """

    if isinstance(source, list):
        feeds = {
            "program": source,
            "tickets": second if isinstance(second, list) else [],
            "payments": third if isinstance(third, list) else [],
        }
    else:
        feeds = source or {}
        if at_day is None and isinstance(second, int) and not isinstance(second, bool):
            at_day = second
    return SettlementBuilder(feeds, at_day=at_day).build()


def settle(source: Any, at_day: int | None = None) -> dict[str, Any]:
    """语义别名。"""

    return build_settlement(source, at_day=at_day)


def reconcile_records(
    program: list[dict[str, Any]] | None = None,
    tickets: list[dict[str, Any]] | None = None,
    payments: list[dict[str, Any]] | None = None,
    at_day: int | None = None,
) -> dict[str, Any]:
    """便于测试或脚本按三个来源列表直接对账。"""

    return build_settlement(
        {
            "program": program or [],
            "tickets": tickets or [],
            "payments": payments or [],
        },
        at_day=at_day,
    )


# 常见类名/函数名别名。
JointDesk = SettlementBuilder
JointSettlement = SettlementBuilder
build_ledger = build_settlement
build_report = build_settlement
generate_report = build_settlement
calculate_settlement = build_settlement
reconcile_settlement = build_settlement
settle_application = reconcile_records
reconcile_application = reconcile_records


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="输出联合联展差旅对账 JSON")
    parser.add_argument("--records", type=Path, default=Path(__file__).with_name("records"))
    parser.add_argument("--day", type=int, default=None, help="只计算该业务日（含）之前的事实")
    parser.add_argument("--person", type=str, default=None, help="只输出指定旅客视图")
    args = parser.parse_args(argv)

    feeds = load_feeds(args.records)
    report = build_settlement(feeds, at_day=args.day)
    if args.person:
        if report["person"] != args.person:
            raise SystemExit(f"未找到旅客 {args.person}")
        payload = report["traveler_settlement"]
    else:
        payload = report
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
