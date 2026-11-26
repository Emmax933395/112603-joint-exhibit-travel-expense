"""对账入口的常用模块名别名。"""

from joint_desk import SettlementBuilder, build_settlement, load_feeds, settle

__all__ = [
    "SettlementBuilder",
    "build_settlement",
    "load_feeds",
    "settle",
    "reconcile",
    "ReconciliationDesk",
]


def reconcile(source, at_day=None):
    return build_settlement(source, at_day=at_day)


class ReconciliationDesk(SettlementBuilder):
    """兼容可能的类命名。"""


if __name__ == "__main__":
    from joint_desk import main

    raise SystemExit(main())
