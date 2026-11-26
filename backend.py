"""兼容入口：核心领域逻辑见 :mod:`service`。"""
from service import *  # noqa: F401,F403
from service import Backend, PartnerUnavailable, parse_time  # noqa: F401
from server import create_handler, main, serve  # noqa: F401

BackendService = Backend
InventoryBackend = Backend

if __name__ == "__main__":
    main()
