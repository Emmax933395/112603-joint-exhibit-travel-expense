"""desk_reconcile 命名入口，HTTP 服务仍从 desk_source.open_desk 启动。"""

from joint_desk import (
    SettlementBuilder,
    build_settlement,
    load_feeds,
    reconcile_records,
    settle,
)

__all__ = [
    "SettlementBuilder",
    "build_settlement",
    "load_feeds",
    "reconcile_records",
    "settle",
]


if __name__ == "__main__":
    from joint_desk import main

    raise SystemExit(main())
