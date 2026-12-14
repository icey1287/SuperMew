from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import math
import threading
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar


T = TypeVar("T")
AwaitableFactory = Callable[[], Awaitable[T]]
CancellationProbe = Callable[[], bool]


class ProviderLoopBridge:
    """让同步检索和索引线程复用同一组异步模型资源。"""

    def __init__(
        self,
        *,
        thread_name: str = "provider-loop",
        cancellation_poll_seconds: float = 0.025,
        startup_timeout_seconds: float = 5.0,
        shutdown_timeout_seconds: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cancellation_poll_seconds <= 0 or not math.isfinite(
            cancellation_poll_seconds
        ):
            raise ValueError("cancellation_poll_seconds must be positive and finite")
        if startup_timeout_seconds <= 0 or not math.isfinite(startup_timeout_seconds):
            raise ValueError("startup_timeout_seconds must be positive and finite")
        if shutdown_timeout_seconds <= 0 or not math.isfinite(shutdown_timeout_seconds):
            raise ValueError("shutdown_timeout_seconds must be positive and finite")

        self._thread_name = thread_name
        self._poll_seconds = float(cancellation_poll_seconds)
        self._startup_timeout_seconds = float(startup_timeout_seconds)
        self._shutdown_timeout_seconds = float(shutdown_timeout_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._shutdown = asyncio.Event()
        self._state = "new"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._state == "running"

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._state == "closed"

    @property
    def thread_ident(self) -> int | None:
        with self._lock:
            return self._thread.ident if self._thread is not None else None

    def start(self) -> ProviderLoopBridge:
        """Start the background loop once and wait until it can accept work."""

        with self._lock:
            if self._state == "closed":
                raise RuntimeError("provider loop bridge is closed")
            if self._state == "closing":
                raise RuntimeError("provider loop bridge is closing")
            if self._state == "new":
                self._state = "starting"
                self._thread = threading.Thread(
                    target=self._run_loop,
                    name=self._thread_name,
                    daemon=True,
                )
                self._thread.start()
            ready = self._ready

        if not ready.wait(self._startup_timeout_seconds):
            self.close()
            raise RuntimeError("provider loop bridge did not start in time")

        with self._lock:
            if self._state != "running" or self._loop is None:
                raise RuntimeError("provider loop bridge failed to start")
        return self

    def call_sync(
        self,
        factory: AwaitableFactory[T],
        *,
        deadline: float | None = None,
        cancellation: CancellationProbe | None = None,
    ) -> T:
        """Run an awaitable factory from synchronous code.

        Calling this method while any event loop is running in the current
        thread is rejected: blocking that thread would deadlock or stall its
        loop. Use ``call_async`` or call the async provider Interface directly.
        """

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError(
                "call_sync cannot run inside a running event loop; use call_async"
            )

        resolved_deadline = self._validate_deadline(deadline)
        if not self.running:
            self.start()
        future = self._submit(factory)
        try:
            return self._wait_sync(
                future,
                deadline=resolved_deadline,
                cancellation=cancellation,
            )
        except BaseException:
            if not future.done():
                future.cancel()
            raise

    async def call_async(self, factory: AwaitableFactory[T]) -> T:
        """FastAPI 启停资源时，等待后台循环，不阻塞主循环。"""
        if not self.running:
            await asyncio.to_thread(self.start)
        return await asyncio.wrap_future(self._submit(factory))

    def close(self) -> None:
        with self._lock:
            if self._state == "closed":
                return
            if self._state == "new":
                self._state = "closed"
                return
            if self._state == "running" and self._loop is not None:
                self._loop.call_soon_threadsafe(self._shutdown.set)
            self._state = "closing"
            thread = self._thread

        if thread is not None and thread is not threading.current_thread():
            thread.join(self._shutdown_timeout_seconds)
            if thread.is_alive():
                raise RuntimeError("provider loop bridge did not stop in time")

    def _run_loop(self) -> None:
        try:
            # 整个线程只运行一次。退出时由 asyncio 取消任务、等待 finally、
            # 关闭异步生成器和线程池。重复 cancel 会打断协程里的清理操作。
            asyncio.run(self._serve())
        finally:
            with self._lock:
                self._loop = None
                self._state = "closed"
                self._ready.set()

    async def _serve(self) -> None:
        with self._lock:
            if self._state == "closing":
                return
            self._loop = asyncio.get_running_loop()
            self._state = "running"
            self._ready.set()
        await self._shutdown.wait()

    async def _invoke_factory(self, factory: AwaitableFactory[T]) -> T:
        produced = factory()
        if not inspect.isawaitable(produced):
            raise TypeError("provider loop factory must return an awaitable")
        return await produced

    def _submit(self, factory: AwaitableFactory[T]) -> concurrent.futures.Future[T]:
        with self._lock:
            if self._state != "running" or self._loop is None:
                raise RuntimeError("provider loop bridge is not accepting calls")
            return asyncio.run_coroutine_threadsafe(
                self._invoke_factory(factory), self._loop
            )

    def _wait_sync(
        self,
        future: concurrent.futures.Future[T],
        *,
        deadline: float | None,
        cancellation: CancellationProbe | None,
    ) -> T:
        while True:
            if cancellation is not None and cancellation():
                raise asyncio.CancelledError("provider bridge call cancelled")

            timeout = self._next_wait_timeout(deadline, cancellation)
            if timeout is not None and timeout <= 0:
                raise TimeoutError("provider loop bridge deadline exceeded")

            # exception() 只在等待本身超时时抛错。Provider 自己的 TimeoutError
            # 由下方 result() 原样传出，不能把已完成的 Future 继续轮询。
            try:
                future.exception(timeout=timeout)
            except concurrent.futures.TimeoutError:
                continue
            except concurrent.futures.CancelledError as exc:
                raise asyncio.CancelledError("provider bridge call cancelled") from exc
            return future.result()

    def _next_wait_timeout(
        self,
        deadline: float | None,
        cancellation: CancellationProbe | None,
    ) -> float | None:
        if deadline is None:
            return self._poll_seconds if cancellation is not None else None
        remaining = deadline - self._clock()
        if cancellation is None:
            return remaining
        return min(remaining, self._poll_seconds)

    @staticmethod
    def _validate_deadline(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        resolved = float(deadline)
        if not math.isfinite(resolved):
            raise ValueError("deadline must be a finite monotonic timestamp")
        return resolved


provider_loop_bridge = ProviderLoopBridge()


__all__ = ["ProviderLoopBridge", "provider_loop_bridge"]
