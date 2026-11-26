"""settlement 命名入口，核心实现见 :mod:`joint_desk`。"""

from joint_desk import SettlementBuilder, build_settlement, load_feeds, settle

__all__ = [
    "SettlementBuilder",
    "build_settlement",
    "load_feeds",
    "settle",
    "create_settlement",
]


def create_settlement(source, at_day=None):
    return build_settlement(source, at_day=at_day)


if __name__ == "__main__":
    from joint_desk import main

    raise SystemExit(main())
