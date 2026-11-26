# 联展差旅改签后的跨馆垫付与偿还

区间编号可以随改签换票，但 `origin_leg` 表示最初对应的行程。金额用各自币种的最小单位，人民币额度用分。支出凭据、退款预告和实际清算是不同来源事实。本地登记均为合成数据。

需要 Python 3.11.2，仅使用标准库。服务监听回环地址。

```sh
python3 -m unittest -v
python3 desk_source.py --port 8765
```

浏览器打开 <http://127.0.0.1:8765/> 可看到工作人员/财务视图和旅客本人视图。

## 原始来源接口

`records/` 下的 `program`、`tickets`、`payments` 来自不同业务经办方。文件里按该来源的登记顺序列出原始观察。字段 `id` 在本来源内唯一。报告收到的时刻与业务实际发生的时刻分别保留，查询不据此代替任何业务确认。

- `GET /sources` 返回可查询的来源名和各来源的记录数量。
- `GET /sources/来源名?offset=0&limit=20` 查询该来源的一页登记。读取下一页时用上一次返回的 `next_offset`，其为 null 时到达末尾。
- 不存在的来源返回 404。页长支持 1 至 50，非法页长或偏移返回 400。
- `--records` 可指定另一组登记。每个 JSON 文件使用记录数组，文件名是来源名。

## 对账后台

核心规则在 `joint_desk.py`，`settlement.py`、`reconcile.py`、`ledger.py` 是命名别名。也可以直接输出 JSON：

```sh
python3 joint_desk.py --records records
python3 joint_desk.py --records records --day 11 --person guest-a
```

常用只读接口：

- `GET /api`：接口索引。
- `GET /api/settlement`、`GET /settlement`：工作人员/两馆财务全量分段台账。
- `GET /api/staff/ledger`：分段承诺、实际支付和待付余额。
- `GET /api/staff/balances`：两馆预算余额和待核对金额。
- `GET /api/traveler/guest-a` 或 `GET /api/my/settlement?person=guest-a`：旅客本人的退补视图，不返回两馆预算。
- 上述清算接口支持 `?day=11`（或 `as_of_day=11`），只计算该业务日及以前已经发生的事实。

内存经办接口不会改写 `records/` 中的原始来源文件：

- `POST /api/claims/{claim_id}/pay`：登记某笔已批准旅客债权的偿还。
- `POST /api/payables/{payable_id}/pay`：按应付款编号登记偿还。
- `POST /api/settle`：把当前所有已批准待付款登记为已执行。
- `POST /api/review-items/{review_id}/resolve`：登记两馆核对结论；`decision` 可为 `joint` 或 `personal`，也可用 `joint_amount_cny` / `personal_amount_cny` 拆分。
- `POST /api/reimbursements`：追加偿还记录。
- `POST /api/events`：追加 `{"feed":"payments","record":{...}}` 形式的来源事实。

## 本组合成数据的对账结果

人民币分口径下：

- 旅客 `guest-a` 自付 `53000`，已收到 partner 偿还 `13500`。
- 本期可执行受偿为 `34500`：
  - leg-transfer：host 应付 `13500`，partner 的 `13500` 已付；
  - leg-home：host、partner 各应付 `10500`。
- ticket-48 的独立 transfer 凭据为 `27000`；`5000` 的合并服务费/个人绕行 residual 缺少可据实分拆凭据，列为两家博物馆核对项，暂不付给旅客。
- 因此旅客未报销余额 `39500 = 34500 可执行 + 5000 待核对`。
- ticket-41 的实际退款 `17100 CNY` 已由 host 收取；旅客债权为 0，不能再凭旧发票领款。`day=11` 时只能看到 `requested` 退款预告，实际人民币金额为空且状态为 `pending_investigation`。
- host 的预算预留参考值为 `112000 CNY`，外币实际扣款凭据为 `102900 CNY`，两者同时保留。按来源预算余额作为本申请开始前额度计算，host 本案确认占用 `67800`，余额 `502200`；partner 确认占用 `24000`，余额 `236000`。
- 若 `remaining_cny` 来源快照已经包含已执行交易，则使用各预算中的 `available_if_source_balance_already_includes_executed_cny`：host `546000`、partner `249500`。

多段外币票按原始航段金额比例展示分摊结果（arrive `68906`、transfer `33994`），同时保留原币和分摊依据；这只是台账展示，不替代两家博物馆对合并折扣、改签费的业务确认。
