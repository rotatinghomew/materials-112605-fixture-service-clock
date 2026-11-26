"""ASGI/WSGI 无关的 HTTP 应用入口；标准库服务见 server.py。"""
from server import create_handler, main, serve  # noqa: F401
from service import Backend, board, plan_dispatch, assess_life  # noqa: F401

application = create_handler(Backend())
app = application

if __name__ == "__main__":
    main()
