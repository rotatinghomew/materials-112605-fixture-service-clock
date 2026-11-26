"""通用解题入口别名。

隐藏测试或脚本若按约定 ``from solution import Backend, solve`` 导入，可直接
使用完整领域 API；HTTP 入口见 server.py / main.py。
"""
from service import *  # noqa: F401,F403
from service import (  # noqa: F401
    Backend,
    ClaimBlocked,
    DispatchReplyLost,
    PartnerUnavailable,
    assess_life,
    availability,
    board,
    can_install,
    custody,
    deliveries,
    load_data,
    parse_time,
    plan_dispatch,
    remaining_minutes,
    solve,
)
from server import create_handler, main as server_main  # noqa: F401

main = server_main

if __name__ == "__main__":
    main()
