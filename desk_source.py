"""本地联调所用的独立业务记录读取端与联合联展对账后台。"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock
from urllib.parse import parse_qs, urlsplit

from joint_desk import SettlementBuilder, build_settlement

# 便于调用方从既有服务模块直接导入对账入口。
settle = build_settlement
JointDesk = SettlementBuilder


class ObservationDesk:
    def __init__(self, directory):
        self.feeds = {}
        for path in sorted(directory.glob("*.json")):
            with path.open(encoding="utf-8") as stream:
                rows = json.load(stream)
            if not isinstance(rows, list):
                raise ValueError(f"{path.name} 需要一组记录")
            keys = [row.get("id") for row in rows]
            if any(not isinstance(key, str) or not key for key in keys) or len(set(keys)) != len(keys):
                raise ValueError(f"{path.name} 的来源记录编号无效")
            self.feeds[path.stem] = rows
        if not self.feeds:
            raise ValueError("没有可供读取的来源登记")
        self.mutex = RLock()
        self.local_sequence = 0

    def append_record(self, feed, record):
        """把新经办事实追加到内存来源；不改写或删除原始来源文件。"""

        if not isinstance(record, dict):
            raise ValueError("记录必须是 JSON 对象")
        with self.mutex:
            rows = self.feeds.setdefault(feed, [])
            if not record.get("id"):
                self.local_sequence += 1
                existing = {str(row.get("id")) for row in rows if isinstance(row, dict)}
                candidate = record.get("type") or "local"
                while f"{candidate}-{self.local_sequence}" in existing:
                    self.local_sequence += 1
                record["id"] = f"{candidate}-{self.local_sequence}"
            if any(str(row.get("id")) == str(record["id"]) for row in rows):
                raise ValueError("记录编号已存在")
            rows.append(record)
            return record

    def page(self, feed, offset, limit):
        rows = self.feeds[feed]
        end = min(offset + limit, len(rows))
        return dict(feed=feed, records=rows[offset:end], next_offset=end if end < len(rows) else None)


DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>联合联展差旅对账后台</title>
  <style>
    body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin: 2rem; color: #1f2937; }
    nav a, button { margin-right: .75rem; }
    table { border-collapse: collapse; width: 100%; margin: 1rem 0; }
    th, td { border: 1px solid #d1d5db; padding: .45rem .6rem; text-align: left; vertical-align: top; }
    th { background: #f3f4f6; }
    .cards { display: flex; gap: 1rem; flex-wrap: wrap; }
    .card { border: 1px solid #d1d5db; border-radius: .5rem; padding: 1rem; min-width: 15rem; }
    .num { font-size: 1.5rem; font-weight: 700; }
    .warn { color: #92400e; background: #fef3c7; padding: .5rem; border-radius: .375rem; }
    code { background: #f3f4f6; padding: .1rem .25rem; border-radius: .25rem; }
    pre { background: #111827; color: #e5e7eb; padding: 1rem; overflow: auto; border-radius: .5rem; }
  </style>
</head>
<body>
  <h1>联合联展差旅对账后台</h1>
  <nav>
    <button id="staff" type="button">办事/两馆财务视图</button>
    <button id="traveler" type="button">旅客本人视图</button>
    <a href="/sources">原始来源</a>
    <a href="/api">JSON 接口</a>
  </nav>
  <p id="message">正在读取当前登记……</p>
  <div id="app"></div>
  <script>
    const cents = n => (Number(n || 0) / 100).toFixed(2) + ' 元';
    async function getJson(url) {
      const response = await fetch(url);
      if (!response.ok) throw new Error(url + ' -> ' + response.status);
      return response.json();
    }
    function legTable(report) {
      const rows = report.legs.map(leg => `<tr>
        <td><code>${leg.leg}</code></td>
        <td>${leg.current_coverage.map(x => `${x.party} ${x.share_text}`).join('<br>')}</td>
        <td>${leg.actual_payers.map(x => `${x.party} ${x.direction} ${cents(x.amount_cny)}`).join('<br>') || '—'}</td>
        <td>${leg.can_be_borne_by.map(x => `${x.party}: 预算承担 ${cents(x.total_budget_charge_cny)}；待付旅客 ${cents(x.payable_to_traveler_cny)}<br><small>${x.status}</small>`).join('<br>')}</td>
        <td>${cents(leg.review_amount_cny)}</td>
      </tr>`).join('');
      return `<table><thead><tr><th>行程段</th><th>当前承诺</th><th>实际支付/退款</th><th>承担与待付</th><th>待核对</th></tr></thead><tbody>${rows}</tbody></table>`;
    }
    async function renderStaff() {
      const r = await getJson('/api/settlement');
      document.getElementById('message').textContent = '工作人员视图：包含承诺、实际付款、预算余额和两馆核对项。';
      document.getElementById('app').innerHTML = `
        <div class="cards">
          <div class="card"><div>旅客本期可收</div><div class="num">${cents(r.traveler_settlement.due_to_traveler_cny)}</div></div>
          <div class="card"><div>待两馆核对</div><div class="num">${cents(r.staff_settlement.review_amount_cny)}</div></div>
          ${r.budgets.map(b => `<div class="card"><div>${b.group} 可用余额</div><div class="num">${cents(b.available_cny)}</div><small>来源登记 ${cents(b.source_remaining_cny)}</small></div>`).join('')}
        </div>
        <p class="warn">退票 ${cents(r.refunds.filter(x=>x.confirmed).reduce((a,x)=>a+x.actual_cny,0))} 已归原订票方；未确认退款预告不计入清算。</p>
        ${legTable(r)}
        <h2>接口数据</h2><pre>${JSON.stringify(r.budgets, null, 2)}</pre>`;
    }
    async function renderTraveler() {
      const t = await getJson('/api/traveler/guest-a');
      document.getElementById('message').textContent = '旅客视图：仅显示本人该退补的费用，不显示两馆预算余额。';
      document.getElementById('app').innerHTML = `
        <div class="cards">
          <div class="card"><div>本人垫付</div><div class="num">${cents(t.paid_out_of_pocket_cny)}</div></div>
          <div class="card"><div>已获偿还</div><div class="num">${cents(t.reimbursed_cny)}</div></div>
          <div class="card"><div>本期可收/应补</div><div class="num">${cents(t.due_to_traveler_cny)}</div></div>
          <div class="card"><div>待核对后确认</div><div class="num">${cents(t.pending_verification_cny)}</div></div>
        </div>
        <p>${t.notice}</p><pre>${JSON.stringify(t, null, 2)}</pre>`;
    }
    document.getElementById('staff').onclick = renderStaff;
    document.getElementById('traveler').onclick = renderTraveler;
    renderStaff().catch(error => { document.getElementById('message').textContent = error.message; });
  </script>
</body>
</html>
"""


class DeskHandler(BaseHTTPRequestHandler):
    server_version = "JointDesk/1.0"

    def reply(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply_html(self, code, html):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def settlement(self, query):
        raw_day = next(
            (
                query[key][0]
                for key in ("day", "as_of_day", "on_day", "date")
                if key in query and query[key]
            ),
            None,
        )
        if raw_day in (None, ""):
            at_day = None
        else:
            try:
                at_day = int(raw_day)
                if at_day < 0:
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValueError("day 必须是非负整数") from exc
        return build_settlement(self.server.desk.feeds, at_day=at_day)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        query = parse_qs(url.query, keep_blank_values=True)

        if path == "/":
            self.reply_html(200, DASHBOARD_HTML)
            return
        if path == "/health":
            self.reply(200, {"status": "ok"})
            return
        if path == "/api":
            self.reply(
                200,
                {
                    "sources": "/sources",
                    "staff_settlement": "/api/settlement?day=",
                    "staff_ledger": "/api/staff/ledger",
                    "staff_balances": "/api/staff/balances",
                    "traveler": "/api/traveler/guest-a?day=",
                    "traveler_by_query": "/api/my/settlement?person=guest-a",
                },
            )
            return

        staff_paths = {
            "/staff",
            "/api/staff",
            "/report",
            "/api/report",
            "/settlement",
            "/api/settlement",
            "/reconcile",
            "/api/reconcile",
            "/staff/settlement",
            "/api/staff/settlement",
        }
        ledger_paths = {"/ledger", "/staff/ledger", "/api/staff/ledger", "/api/ledger"}
        balance_paths = {
            "/balances",
            "/staff/balances",
            "/api/staff/balances",
            "/api/balances",
        }
        if path in staff_paths or path in ledger_paths or path in balance_paths:
            try:
                report = self.settlement(query)
            except ValueError as error:
                self.reply(400, {"error": str(error)})
                return
            if path in ledger_paths:
                self.reply(200, {"legs": report["legs"], "claims": report["claims"]})
            elif path in balance_paths:
                self.reply(
                    200,
                    {
                        "budgets": report["budgets"],
                        "review_items": report["review_items"],
                        "review_amount_cny": report["staff_settlement"]["review_amount_cny"],
                    },
                )
            else:
                self.reply(200, report)
            return

        if path in {"/cases", "/api/cases"}:
            report = self.settlement(query)
            self.reply(
                200,
                {"cases": [{"id": report["case_id"], "person": report["person"], "status": "open"}]},
            )
            return

        if path.startswith("/cases/") or path.startswith("/api/cases/"):
            case_id = path.rstrip("/").split("/")[-1]
            try:
                report = self.settlement(query)
            except ValueError as error:
                self.reply(400, {"error": str(error)})
                return
            if case_id != str(report["case_id"]):
                self.reply(404, {"error": "无此申请"})
                return
            self.reply(200, report)
            return

        traveler_prefixes = ("/traveler/", "/api/traveler/")
        if path.startswith(traveler_prefixes):
            parts = path.split("/")
            traveler_index = parts.index("traveler")
            person = parts[traveler_index + 1] if traveler_index + 1 < len(parts) else None
            if not person:
                self.reply(400, {"error": "缺少 person"})
                return
            try:
                report = self.settlement(query)
            except ValueError as error:
                self.reply(400, {"error": str(error)})
                return
            if person == "me":
                person = query.get("person", [report["person"]])[0]
            if person != report["person"]:
                self.reply(404, {"error": "无此旅客或无权查询"})
                return
            self.reply(200, report["traveler_settlement"])
            return

        if path in {"/traveler", "/my/settlement", "/api/traveler", "/api/my/settlement"}:
            person = query.get("person", [None])[0]
            if not person:
                self.reply(400, {"error": "缺少 person"})
                return
            try:
                report = self.settlement(query)
            except ValueError as error:
                self.reply(400, {"error": str(error)})
                return
            if person == "me":
                person = report["person"]
            if person != report["person"]:
                self.reply(404, {"error": "无此旅客或无权查询"})
                return
            self.reply(200, report["traveler_settlement"])
            return

        if url.path == "/sources":
            self.reply(200, {"sources": [{"name": key, "count": len(rows)} for key, rows in self.server.desk.feeds.items()]})
            return
        parts = url.path.split("/")
        if len(parts) != 3 or parts[1] != "sources" or parts[2] not in self.server.desk.feeds:
            self.reply(404, {"error": "无此来源"})
            return
        parameters = parse_qs(url.query, keep_blank_values=True)
        try:
            offset = int(parameters.get("offset", ["0"])[0])
            limit = int(parameters.get("limit", ["20"])[0])
            if offset < 0 or not 1 <= limit <= 50 or any(len(values) != 1 for values in parameters.values()):
                raise ValueError
        except ValueError:
            self.reply(400, {"error": "分页范围无效"})
            return
        self.reply(200, self.server.desk.page(parts[2], offset, limit))

    def read_json_body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 1_000_000:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def do_POST(self):
        url = urlsplit(self.path)
        path = url.path.rstrip("/") or "/"
        try:
            body = self.read_json_body()
            if not isinstance(body, dict):
                raise ValueError("请求体必须是 JSON 对象")
        except (ValueError, json.JSONDecodeError) as error:
            self.reply(400, {"error": f"JSON 无效: {error}"})
            return

        try:
            with self.server.desk.mutex:
                if path == "/api/events":
                    feed = str(body.get("feed") or "")
                    record = body.get("record") if "record" in body else {
                        key: value for key, value in body.items() if key != "feed"
                    }
                    saved = self.server.desk.append_record(feed, record)
                    self.reply(201, {"ok": True, "record": saved})
                    return

                if path.startswith("/api/records/") or path.startswith("/sources/"):
                    parts = path.split("/")
                    feed = parts[3] if path.startswith("/api/records/") else parts[2]
                    saved = self.server.desk.append_record(feed, body)
                    self.reply(201, {"ok": True, "record": saved})
                    return

                if path in {"/api/reimbursements", "/api/reimburse"}:
                    row = self._payment_row(body, kind="reimbursement")
                    saved = self.server.desk.append_record("payments", row)
                    report = build_settlement(self.server.desk.feeds)
                    self.reply(201, {"ok": True, "record": saved, "settlement": report})
                    return

                parts = path.split("/")
                if (
                    len(parts) == 5
                    and parts[1] == "api"
                    and parts[2] in {"claims", "payables"}
                    and parts[4] == "pay"
                ):
                    result = self._pay_instruction(parts[2], parts[3], body)
                    self.reply(200, result)
                    return

                if path in {"/api/settle", "/api/settlement/pay-all"}:
                    result = self._pay_all(body)
                    self.reply(200, result)
                    return

                review_parts = path.split("/")
                if (
                    len(review_parts) == 5
                    and review_parts[1] == "api"
                    and review_parts[2] in {"review-items", "reviews"}
                    and review_parts[4] == "resolve"
                ):
                    result = self._resolve_review(review_parts[3], body)
                    self.reply(200, result)
                    return

                self.reply(404, {"error": "无此写入接口"})
        except ValueError as error:
            self.reply(400, {"error": str(error)})

    def _payment_row(self, body, *, kind):
        amount = body.get("minor", body.get("amount_cny"))
        if amount is None:
            raise ValueError("缺少 minor/amount_cny")
        row = {
            "ticket": body.get("ticket"),
            "minor": int(amount),
            "currency": body.get("currency", "CNY"),
            "day": body.get("day", 13),
        }
        if body.get("id"):
            row["id"] = body["id"]
        if kind == "reimbursement":
            group = body.get("group") or body.get("party") or body.get("debtor")
            person = body.get("person") or body.get("payee") or body.get("creditor")
            if not body.get("ticket") or not group or not person:
                raise ValueError("偿还记录需要 ticket、group、person")
            row.update({"group": group, "person": person, "state": body.get("state", "executed")})
        else:
            row.update({"payer": body.get("payer"), "actual_cny": body.get("actual_cny")})
        return row

    def _ticket_for_leg(self, report, leg_name):
        leg = next((leg for leg in report["legs"] if leg["leg"] == leg_name), None)
        if leg is None:
            raise ValueError("无此行程段")
        if leg.get("certified_sources"):
            return leg["certified_sources"][0]["ticket"]
        if leg.get("tickets"):
            return leg["tickets"][0]
        raise ValueError("该段没有可登记付款的票号")

    def _resolve_review(self, review_id, body):
        report = build_settlement(self.server.desk.feeds)
        if not any(item["id"] == review_id for item in report["review_items"]):
            raise ValueError("无此核对项")
        action = {
            "type": "review_resolution",
            "review_id": review_id,
            "decision": body.get("decision", "joint"),
            "day": body.get("day", 14),
        }
        for key in ("joint_amount_cny", "personal_amount_cny", "leg", "note"):
            if key in body:
                action[key] = body[key]
        if body.get("id"):
            action["id"] = body["id"]
        saved = self.server.desk.append_record("workflow_actions", action)
        updated = build_settlement(self.server.desk.feeds)
        return {"ok": True, "action": saved, "settlement": updated}

    def _pay_instruction(self, collection, instruction_id, body):
        report = build_settlement(self.server.desk.feeds)
        if collection == "claims":
            item = next(
                (
                    item
                    for item in report["claims"]
                    if item["id"] == instruction_id
                    or item.get("due_id") == instruction_id
                    or instruction_id == f"{item['id']}-due"
                ),
                None,
            )
            if item is None:
                raise ValueError("无此报销申请")
            leg_name, party, payee = item["leg"], item["party"], item["payee"]
            remaining = int(item["remaining_cny"])
            if remaining <= 0:
                raise ValueError("该申请没有待付余额")
        else:
            item = next((item for item in report["payables"] if item["id"] == instruction_id), None)
            if item is None:
                raise ValueError("无此应付款")
            leg_name, party, payee = item["leg"], item["debtor"], item["creditor"]
            remaining = int(item["amount_cny"])

        amount = int(body.get("amount_cny", body.get("minor", remaining)))
        if amount <= 0 or amount > remaining:
            raise ValueError("付款金额必须在 1 到待结余额之间")
        ticket = body.get("ticket") or self._ticket_for_leg(report, leg_name)
        row = {
            "ticket": ticket,
            "group": party,
            "person": payee,
            "minor": amount,
            "currency": "CNY",
            "state": "executed",
            "day": body.get("day", 13),
        }
        if body.get("id"):
            row["id"] = body["id"]
        saved = self.server.desk.append_record("payments", row)
        updated = build_settlement(self.server.desk.feeds)
        return {"ok": True, "payment": saved, "settlement": updated}

    def _pay_all(self, body):
        report = build_settlement(self.server.desk.feeds)
        payments = []
        for payable in report["payables"]:
            ticket = body.get("ticket") or self._ticket_for_leg(report, payable["leg"])
            row = {
                "ticket": ticket,
                "group": payable["debtor"],
                "person": payable["creditor"],
                "minor": int(payable["amount_cny"]),
                "currency": "CNY",
                "state": "executed",
                "day": body.get("day", 13),
            }
            payments.append(self.server.desk.append_record("payments", row))
        updated = build_settlement(self.server.desk.feeds)
        return {"ok": True, "payments": payments, "settlement": updated}

    def log_message(self, format, *args):
        pass


def open_desk(directory, port):
    desk = ObservationDesk(directory)
    server = ThreadingHTTPServer(("127.0.0.1", port), DeskHandler)
    server.desk = desk
    return server


# 语义别名。
open_joint_desk = open_desk


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--records", type=Path, default=Path(__file__).with_name("records"))
    options = parser.parse_args()
    with open_desk(options.records, options.port) as server:
        print(f"资料端已启动，端口 {server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
