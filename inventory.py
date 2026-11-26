"""库存与可领件查询入口。"""
from service import (  # noqa: F401
    Backend, availability, available_for_order, board, remaining_minutes,
)

Inventory = Backend

if __name__ == "__main__":
    import json
    print(json.dumps(board(), ensure_ascii=False, indent=2, default=str))
