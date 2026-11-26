"""联合联展差旅对账规则与后台接口测试。"""

import json
from pathlib import Path
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from desk_source import open_desk
from joint_desk import allocate_integer, build_settlement, load_feeds


RECORDS = Path(__file__).with_name("records")


class SettlementRuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.feeds = load_feeds(RECORDS)
        cls.report = build_settlement(cls.feeds)

    def leg(self, name):
        return next(leg for leg in self.report["legs"] if leg["leg"] == name)

    def test_integer_allocation_never_loses_a_cent(self):
        self.assertEqual(allocate_integer(10, [1, 1, 1]), [3, 3, 4])
        self.assertEqual(sum(allocate_integer(102900, [15000, 7400])), 102900)

    def test_allowance_reduces_only_arrival_joint_budget(self):
        arrive = self.leg("leg-arrive")
        self.assertEqual(arrive["other_funding_cny"], 42000)
        self.assertEqual(arrive["actual_payers"][0]["amount_cny"], 68906)
        self.assertEqual(arrive["joint_budget_eligible_cny"], 26906)
        host = next(item for item in arrive["can_be_borne_by"] if item["party"] == "host")
        self.assertEqual(host["coverage_share_cny"], 0)
        self.assertEqual(host["historical_booker_retained_cny"], 26906)
        self.assertEqual(host["total_budget_charge_cny"], 26906)
        self.assertEqual(host["payable_to_traveler_cny"], 0)
        self.assertEqual(host["status"], "already_advanced_by_booker")

    def test_reroute_changes_only_transfer_ratio(self):
        transfer = self.leg("leg-transfer")
        parties = {item["party"]: item for item in transfer["can_be_borne_by"]}
        self.assertEqual(parties["host"]["share"], [1, 2])
        self.assertEqual(parties["partner"]["share"], [1, 2])
        arrive = self.leg("leg-arrive")
        self.assertEqual(arrive["current_coverage"][0]["share"], [1, 1])

    def test_independent_transfer_receipt_continues_while_group_fee_waits(self):
        transfer = self.leg("leg-transfer")
        self.assertEqual(transfer["certified_amount_cny"], 27000)
        self.assertEqual(transfer["review_amount_cny"], 5000)
        self.assertEqual(self.report["review_items"][0]["status"], "awaiting_two_museums")
        extra = self.leg("extra-1")
        self.assertEqual(extra["certified_amount_cny"], 0)
        self.assertEqual(extra["current_coverage"][0]["party"], "traveler")

    def test_reimbursement_is_linked_and_prevents_duplicate(self):
        transfer = self.leg("leg-transfer")
        shares = {item["party"]: item for item in transfer["can_be_borne_by"]}
        self.assertEqual(shares["partner"]["reimbursed_cny"], 13500)
        self.assertEqual(shares["partner"]["payable_to_traveler_cny"], 0)
        self.assertEqual(shares["host"]["payable_to_traveler_cny"], 13500)

        trace = next(
            item for item in self.report["reconciliation_differences"]
            if item.get("original_payment_id") == "paid-48"
        )
        self.assertEqual(trace["paid_cny"], 32000)
        self.assertEqual(trace["reimbursed_cny"], 13500)
        self.assertEqual(trace["outstanding_cny"], 13500)
        self.assertEqual(trace["unsettled_difference_cny"], 18500)
        self.assertEqual(trace["pending_pair_review_cny"], 5000)

    def test_traveler_bottom_line(self):
        traveler = self.report["traveler_settlement"]
        self.assertEqual(traveler["paid_out_of_pocket_cny"], 53000)
        self.assertEqual(traveler["reimbursed_cny"], 13500)
        self.assertEqual(traveler["due_to_traveler_cny"], 34500)
        self.assertEqual(traveler["pending_verification_cny"], 5000)
        self.assertEqual(traveler["amount_to_refund_by_traveler_cny"], 0)
        self.assertTrue(traveler["reconciles_now"])

    def test_refund_belongs_to_original_booker_not_traveler(self):
        refund = self.report["refunds"][0]
        self.assertTrue(refund["confirmed"])
        self.assertEqual(refund["actual_cny"], 17100)
        self.assertEqual(refund["received_by"], "host")
        self.assertEqual(refund["payable_to_traveler_cny"], 0)

    def test_requested_refund_is_not_actual_at_day_eleven(self):
        day11 = build_settlement(self.feeds, at_day=11)
        refund = day11["refunds"][0]
        self.assertFalse(refund["confirmed"])
        self.assertIsNone(refund["actual_cny"])
        self.assertEqual(refund["status"], "pending_investigation")
        self.assertEqual(day11["traveler_settlement"]["due_to_traveler_cny"], 34500)

        day9 = build_settlement(self.feeds, at_day=9)
        self.assertEqual(day9["traveler_settlement"]["reimbursed_cny"], 0)
        self.assertEqual(day9["traveler_settlement"]["due_to_traveler_cny"], 48000)

    def test_foreign_hold_reference_and_actual_conversion_both_remain(self):
        host_budget = next(item for item in self.report["budgets"] if item["group"] == "host")
        self.assertEqual(host_budget["reference_hold_cny"], 112000)
        self.assertEqual(host_budget["advance_payments_cny"], 102900)
        ticket41 = next(ticket for ticket in self.report["tickets"] if ticket["id"] == "ticket-41")
        self.assertEqual(ticket41["reference_hold_cny_allocated_by_leg"]["leg-arrive"], 75000)
        self.assertEqual(ticket41["actual_cny_allocated_by_leg"]["leg-arrive"], 68906)

    def test_budget_balances_for_next_interview(self):
        balances = self.report["budget_balances_cny"]
        self.assertEqual(balances, {"host": 502200, "partner": 236000})
        # 若来源 remaining 已包含已执行交易，调用方还可使用仅扣未付款的口径。
        host = next(item for item in self.report["budgets"] if item["group"] == "host")
        self.assertEqual(
            host["available_if_source_balance_already_includes_executed_cny"],
            546000,
        )
        partner = next(item for item in self.report["budgets"] if item["group"] == "partner")
        self.assertEqual(
            partner["available_if_source_balance_already_includes_executed_cny"],
            249500,
        )


class SettlementHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = open_desk(RECORDS, 0)
        cls.thread = Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01})
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def get(self, path):
        with urlopen(self.origin + path, timeout=2) as response:
            self.assertEqual(response.headers.get_content_charset(), "utf-8")
            return json.load(response)

    def test_staff_endpoint_has_full_ledger(self):
        report = self.get("/api/settlement")
        self.assertIn("legs", report)
        self.assertIn("budgets", report)
        self.assertIn("review_items", report)
        self.assertEqual(report["traveler_due_cny"], 34500)

    def test_traveler_endpoint_is_scoped_to_person(self):
        traveler = self.get("/api/traveler/guest-a")
        self.assertEqual(traveler["person"], "guest-a")
        self.assertNotIn("budgets", traveler)
        with self.assertRaises(HTTPError) as missing:
            self.get("/api/traveler/guest-b")
        self.assertEqual(missing.exception.code, 404)

    def test_invalid_day_is_bad_request(self):
        with self.assertRaises(HTTPError) as invalid:
            self.get("/api/settlement?day=nope")
        self.assertEqual(invalid.exception.code, 400)


class WorkflowHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = open_desk(RECORDS, 0)
        cls.thread = Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01})
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def post(self, path, payload=None):
        body = json.dumps(payload or {}).encode("utf-8")
        request = Request(
            self.origin + path,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=2) as response:
            return response.status, json.load(response)

    def test_recording_payment_clears_payable_in_memory(self):
        status, result = self.post("/api/settle")
        self.assertEqual(status, 200)
        self.assertEqual(len(result["payments"]), 3)
        traveler = result["settlement"]["traveler_settlement"]
        self.assertEqual(traveler["due_to_traveler_cny"], 0)
        self.assertEqual(traveler["pending_verification_cny"], 5000)


class ReviewWorkflowHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = open_desk(RECORDS, 0)
        cls.thread = Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01})
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def post(self, path, payload=None):
        body = json.dumps(payload or {}).encode("utf-8")
        request = Request(
            self.origin + path,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=2) as response:
            return json.load(response)

    def test_personal_resolution_closes_review_without_claim(self):
        result = self.post(
            "/api/review-items/review-ticket-48-group-fee/resolve",
            {"decision": "personal"},
        )
        traveler = result["settlement"]["traveler_settlement"]
        self.assertEqual(traveler["due_to_traveler_cny"], 34500)
        self.assertEqual(traveler["pending_verification_cny"], 0)
        self.assertEqual(traveler["confirmed_personal_borne_cny"], 5000)
        self.assertTrue(traveler["reconciles_now"])


if __name__ == "__main__":
    unittest.main()
