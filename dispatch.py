"""派工算法入口。"""
from service import (  # noqa: F401
    Backend, choose, choose_fixtures, dispatch_plan, plan_dispatch, solve,
)

if __name__ == "__main__":
    import json
    print(json.dumps(plan_dispatch(), ensure_ascii=False, indent=2, default=str))
