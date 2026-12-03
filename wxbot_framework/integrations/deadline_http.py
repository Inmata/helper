"""带硬截止时间的 urllib opener：Jev 与 Magpie 共用。

``urlopen`` 的 timeout 只约束单次 socket 操作，服务端每次小口发送都会重新计时，
慢速发送响应头或正文时一次请求可以远超时限，调用线程和它持有的锁也就一直放不掉。
这里在 TCP 套接字一建立就启动看门狗，到截止时间关闭连接，代理 CONNECT、
响应头和正文里阻塞中的读取都随即以 ``OSError`` 结束。不设 timeout 的请求改由
``HTTP_CANCEL`` 里的事件触发同样的关闭。截止时间从创建连接对象时起算，
等于本次请求的 timeout。另外不跟随重定向：每一跳都会重新计时。
"""
from __future__ import annotations

from contextvars import ContextVar
import _socket
import http.client
import threading
import time
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, build_opener

HTTP_CANCEL = ContextVar("http_cancel", default=None)


def _abort(watched):
    """关闭连接当前使用的套接字句柄，阻塞中的读取随即以 ``OSError`` 结束。

    Windows 上 shutdown 只向对端发 FIN，唤不醒本端阻塞的 recv，关闭复制出的句柄也不行，
    必须关闭同一个句柄。这里绕过 ``socket.close`` 对 makefile 引用的延迟关闭；对象记着
    自己已关闭，之后所有者再关闭或看门狗晚到都只是空操作。
    """
    _socket.socket.close(watched[0])


class _DeadlineConnection:
    """从 TCP 套接字建立起盯住连接：TLS 包装后改盯包装后的套接字。

    包装会 detach 原套接字，TLS 握手期间看门狗关不到连接，握手只受套接字超时约束。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._watched = None
        timeout = self.timeout
        deadline = time.monotonic() + timeout if type(timeout) in (int, float) else None
        cancel = HTTP_CANCEL.get() if deadline is None else None
        if deadline is None and cancel is None:
            return
        watched = self._watched = [None]
        create = self._create_connection

        def create_watched(*create_args, **create_kwargs):
            watched[0] = sock = create(*create_args, **create_kwargs)
            if deadline is None:
                def close_when_cancelled():
                    cancel.wait()
                    _abort(watched)

                threading.Thread(target=close_when_cancelled, name="http-cancel", daemon=True).start()
            else:
                timer = threading.Timer(max(0.0, deadline - time.monotonic()), _abort, args=(watched,))
                timer.daemon = True
                timer.start()
            return sock

        self._create_connection = create_watched

    def connect(self):
        super().connect()
        if self._watched is not None:
            self._watched[0] = self.sock


class _HTTPConnection(_DeadlineConnection, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_DeadlineConnection, http.client.HTTPSConnection):
    pass


class _HTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HTTPSConnection, req, context=self._context)


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def build_deadline_opener(proxies=None):
    """``proxies`` 缺省按环境变量取代理（与 urllib 默认一致）；测试可显式指定。"""
    handlers = [_NoRedirectHandler, _HTTPHandler, _HTTPSHandler]
    if proxies is not None:
        handlers.append(ProxyHandler(proxies))
    return build_opener(*handlers)
