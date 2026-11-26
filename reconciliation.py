"""reconciliation 命名入口，核心实现见 :mod:`joint_desk`。"""

from joint_desk import (
    SettlementBuilder,
    build_settlement,
    load_feeds,
    reconcile_application,
    reconcile_records,
    settle,
)

__all__ = [
    "SettlementBuilder",
    "build_settlement",
    "load_feeds",
    "reconcile_application",
    "reconcile_records",
    "settle",
]


if __name__ == "__main__":
    from joint_desk import main

    raise SystemExit(main())
