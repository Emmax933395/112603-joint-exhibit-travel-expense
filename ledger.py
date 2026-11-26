"""ledger 命名入口，核心实现见 :mod:`joint_desk`。"""

from joint_desk import SettlementBuilder, build_settlement, load_feeds, settle

Ledger = SettlementBuilder
build_ledger = build_settlement
create_ledger = build_settlement

__all__ = [
    "Ledger",
    "SettlementBuilder",
    "build_ledger",
    "build_settlement",
    "create_ledger",
    "load_feeds",
    "settle",
]


if __name__ == "__main__":
    from joint_desk import main

    raise SystemExit(main())
