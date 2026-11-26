"""HTTP API 别名，实现见 server.py。"""
from server import create_handler, main, serve  # noqa: F401
from service import Backend  # noqa: F401

handler = create_handler(Backend())

if __name__ == "__main__":
    main()
