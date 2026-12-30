"""
run_service.py 是 Agent 后端服务的启动入口，主要负责初始化环境变量、配置日志系统、处理异步事件循环兼容性，
并使用 Uvicorn 启动 FastAPI 应用。其中，Uvicorn 是 ASGI 服务器，
负责监听网络连接和处理 HTTP 协议；FastAPI 负责请求路由、参数校验和业务接口；
真正的 Agent 推理与工具调用则由后续的 LangGraph 工作流完成。
asyncio 为异步 I/O 提供事件循环与协程调度机制，使服务器能够在等待模型 API、数据库等外部操作时并发处理其他请求。

"""
# 这段代码并不负责执行 Agent，也不负责调用大模型，而是负责初始化运行环境，
# 并通过 Uvicorn 启动 FastAPI 服务，让外部请求能够进入 Agent 系统。
# FastAPI 是连接前端与后端业务逻辑的入口，而不是 Agent 本身。
import asyncio # 异步运行
import logging
import sys

import uvicorn
from dotenv import load_dotenv
# from core import settings 会先触发 core 包及相关模块的导入和初始化。因此，后面的 load_dotenv() 并不一定是环境变量第一次被读取的时刻。
from core import settings

load_dotenv()

if __name__ == "__main__":
    root_logger = logging.getLogger()
    if root_logger.handlers:
        print(
            f"Warning: Root logger already has {len(root_logger.handlers)} handler(s) configured. "
            f"basicConfig() will be ignored. Current level: {logging.getLevelName(root_logger.level)}"
        )

    logging.basicConfig(level=settings.LOG_LEVEL.to_logging_level())
    # Set Compatible event loop policy on Windows Systems.
    # On Windows systems, the default ProactorEventLoop can cause issues with
    # certain async database drivers like psycopg (PostgreSQL driver).
    # The WindowsSelectorEventLoopPolicy provides better compatibility and prevents
    # "RuntimeError: Event loop is closed" errors when working with database connections.
    # This needs to be set before running the application server.
    # Refer to the documentation for more information.
    # https://www.psycopg.org/psycopg3/docs/advanced/async.html#asynchronous-operations
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    uvicorn.run(
        "service:app", # 导入名为 service 的 Python 模块或包，并获取其中名为 app 的 ASGI 应用对象。
        host=settings.HOST, # 监听的主机地址，通常是服务器的 IP 地址或域名。默认值为 "0.0.0.0"，表示监听所有可用的网络接口，允许外部设备访问服务。
        port=settings.PORT, # 端口用于区分同一台服务器上运行的不同网络服务。默认8080端口是HTTP协议的标准端口，常用于Web服务器。8080端口通常用于开发和测试环境，避免与80端口冲突。
        reload=settings.is_dev(),
        timeout_graceful_shutdown=settings.GRACEFUL_SHUTDOWN_TIMEOUT,
    )
