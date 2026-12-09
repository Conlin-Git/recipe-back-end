"""统一成功响应封装：/api 下 2xx 的 JSON 响应自动包成 {"code": 0, "data": ..., "msg": ""}。

错误响应由 app.core.exceptions 的处理器包装成同一格式（code 非 0），
前后端只认这一种结构。SSE 流、图片二进制、204 No Content 原样放行。

用中间件而非自定义 APIRoute：FastAPI 0.141 起 include_router 改为惰性挂载
（_IncludedRouter），父 router 的 route_class 不会传导给子路由。
"""
from fastapi import FastAPI
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class EnvelopeMiddleware:
    prefix = b'{"code":0,"data":'
    suffix = b',"msg":""}'

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        wrap = False
        first_chunk = True

        async def send_response(message: Message):
            nonlocal wrap, first_chunk
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                wrap = (200 <= message["status"] < 300 and message["status"] not in (204, 205, 206)
                        and headers.get("content-type", "").split(";")[0] == "application/json"
                        and "content-encoding" not in headers)
                if wrap:
                    if "content-length" in headers:
                        headers["content-length"] = str(int(headers["content-length"]) + len(self.prefix) + len(self.suffix))
                    for validator in ("etag", "content-md5", "content-digest"):
                        if validator in headers:
                            del headers[validator]
            elif wrap and message["type"] == "http.response.body":
                body = message.get("body", b"")
                if first_chunk:
                    body = self.prefix + body
                    first_chunk = False
                if not message.get("more_body", False):
                    body += self.suffix
                message = {**message, "body": body}
            await send(message)

        await self.app(scope, receive, send_response)


def register_envelope_middleware(app: FastAPI) -> None:
    app.add_middleware(EnvelopeMiddleware)
