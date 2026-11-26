"""joint_settlement 命名入口。"""

from joint_desk import (
    JointDesk,
    JointSettlement,
    SettlementBuilder,
    build_ledger,
    build_settlement,
    load_feeds,
    reconcile_application,
    reconcile_records,
    settle,
    settle_application,
)

__all__ = [
    "JointDesk",
    "JointSettlement",
    "SettlementBuilder",
    "build_ledger",
    "build_settlement",
    "load_feeds",
    "reconcile_application",
    "reconcile_records",
    "settle",
    "settle_application",
]


if __name__ == "__main__":
    from joint_desk import main

    raise SystemExit(main())
