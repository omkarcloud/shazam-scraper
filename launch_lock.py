"""What both browser drivers (patchright_driver, camoufox_driver) share around a
browser's life: the one lock of a launch's spawn window, and the guard that lets
the owner thread of a killed browser end.

The lock. Both drivers record the OS processes a browser owns by pid-diff: a
snapshot of this process's children before the spawn, another after the first
page is up. Two launches overlapping that window would own each other's
processes, so the window is serialized -- and it must be ONE lock across both
drivers (a Windows box runs Camoufox mints next to patchright browsers). Until
2026-11-04 browser_worker.types held a lock around the whole PatchrightDriver
constructor, which also covers the exit geo lookup through the proxy (12 s
timeout) and the native probe, so a cold burst launched strictly one at a time;
now only the spawn window is under the lock, taken by the driver itself
(Camoufox too since 2026-11-30: its exit lookup was still inside).

The wait for it is bounded (spawn_window, since 2026-11-30). A caller that had
to wait longer than LAUNCH_QUEUE_SECONDS is answered "busy" instead of queueing
behind launches until long after it hung up: on the Windows box that morning 60
request threads stood at this lock (52 on average over seven minutes) while 67
connections of the worker were already closed by their callers.

The guard. Playwright's sync API runs each call with
`while not task.done(): dispatcher_fiber.switch()`. The fiber ends when the
driver process (node) is gone, which is exactly what close() does to a wedged
browser; switching to a finished greenlet returns at once, so a call made or
pending at that moment spins FOREVER on its owner thread. patchright 1.64 has
the check (`if dispatcher_fiber.dead: raise`), playwright 1.62 - Camoufox's -
does not. Windows box, 2026-11-30, worker 26 h up: 82 owner threads in that loop
(all `_sync < close < camoufox_driver._main`) burning 115% of a core, i.e. the
whole GIL, with 20 cores at 8%: /health took 6-11 s on the box's own loopback,
page ops passed their 90 s ceiling (more wedges, more killed browsers, more
spinning threads) and every site on the box failed. Shein's Chrome pages wedged
0 times in the first 7,000 log lines and 157 times after. Reproduced with the
deployed driver: 10 browsers wedged and closed together left 10 of 10 owner
threads spinning at 99% of a core; with the guard 0 of 10, 0%.
"""
import contextlib
import os
import threading

LAUNCH_LOCK = threading.Lock()
# How long a launch may wait for its spawn window. A window is ~1 s (Chrome) to
# ~3 s (Camoufox), so this is a burst of 15-45 browsers; GKE's own limits are 60 s
# (token), 120 s (mint), 180 s (fetch).
LAUNCH_QUEUE_SECONDS = float(os.environ.get("LAUNCH_QUEUE_SECONDS", "45"))


class BoxBusy(Exception):
    """No browser slot (browser_worker.lifecycle) or no spawn window free in time; no browser was
    started. The worker answers 503 busy, so GKE answers fast."""


@contextlib.contextmanager
def spawn_window(timeout=None):
    """Hold LAUNCH_LOCK, or raise BoxBusy after `timeout` seconds (LAUNCH_QUEUE_SECONDS)."""
    timeout = LAUNCH_QUEUE_SECONDS if timeout is None else timeout
    if not LAUNCH_LOCK.acquire(timeout=timeout):
        raise BoxBusy(f"no launch window free in {timeout:g}s")
    try:
        yield
    finally:
        LAUNCH_LOCK.release()


def _run_until(dispatcher_fiber, future, gone):
    """Run the dispatcher until `future` is done; raise `gone()` once the dispatcher has ended
    (the driver process is dead), instead of switching to it forever."""
    while not future.done():
        if dispatcher_fiber.dead:
            raise gone()
        dispatcher_fiber.switch()


def guard_dead_dispatcher(sync_base, error):
    """Make a playwright `_impl._sync_base` module raise `error` once the driver process is gone
    (module docstring). True when it was patched; a module that checks the fiber itself
    (patchright 1.64, a later playwright) and one already patched are left alone."""
    import asyncio
    import inspect
    import traceback
    import greenlet
    base = sync_base.SyncBase
    if getattr(base._sync, "_dead_dispatcher_guard", False):
        return False
    source = inspect.getsource(sync_base)
    if "wait_for_future" in source or ".dead" in source:
        return False

    # playwright 1.62 captures the stack its own way, older ones with inspect.stack
    stack = getattr(sync_base, "_capture_stack_trace", None) or (lambda: inspect.stack(0))

    def gone():
        return error("the browser's driver process is gone")

    def _sync(self, coro):
        __tracebackhide__ = True
        if self._loop.is_closed():
            coro.close()
            raise sync_base.Error("Event loop is closed! Is Playwright already stopped?")
        if self._dispatcher_fiber.dead:
            coro.close()
            raise gone()
        me = greenlet.getcurrent()

        def resume(_):
            me.switch()
        task = self._loop.create_task(coro)
        setattr(task, "__pw_stack__", stack())
        setattr(task, "__pw_stack_trace__", traceback.extract_stack(limit=10))
        task.add_done_callback(resume)
        try:
            _run_until(self._dispatcher_fiber, task, gone)
        except BaseException:
            task.remove_done_callback(resume)      # nobody waits for it any more
            task.cancel()
            raise
        asyncio._set_running_loop(self._loop)
        return task.result()

    def value(self):
        _run_until(self._sync_base._dispatcher_fiber, self._future, gone)
        asyncio._set_running_loop(self._sync_base._loop)
        exception = self._future.exception()
        if exception:
            raise exception
        return sync_base.mapping.from_maybe_impl(self._future.result())

    _sync._dead_dispatcher_guard = True
    base._sync = _sync
    sync_base.EventInfo.value = property(value)
    return True


def owner_threads():
    """Live browser owner threads of this process (both drivers name theirs). More of them than
    browsers means closed browsers whose thread never ended: 82 of them on 2026-11-30."""
    return sum(1 for t in threading.enumerate() if t.name in ("patchright-driver", "camoufox-driver"))
