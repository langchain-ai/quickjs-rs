"""Context. See README.md"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable
from types import TracebackType
from typing import Any, NoReturn

import quickjs_rs._engine as _engine
from quickjs_rs.errors import (
    ConcurrentEvalError,
    DeadlockError,
    HostError,
    InterruptError,
    JSError,
    MarshalError,
    MemoryLimitError,
    QuickJSError,
    TimeoutError,
    sync_eval_async_call_error,
    sync_eval_handle_async_call_error,
)
from quickjs_rs.globals import Globals
from quickjs_rs.handle import Handle
from quickjs_rs.runtime import Runtime
from quickjs_rs.snapshot import Snapshot
from quickjs_rs.transforms import TransformFlagsProvider

_HOST_ERROR_SANITIZED_MESSAGE = "Host function failed"


def _public_engine_error(exc: Exception) -> Exception:
    """Map an internal `_engine.*` exception to its public `errors.*`
    counterpart so a settle failure can leave the eval boundary as part of the
    public API. The same internal→public conversion `eval_handle` performs
    for sync evals. Non-engine exceptions are returned unchanged.
    """
    if isinstance(exc, _engine.MarshalError):
        return MarshalError(str(exc))
    if isinstance(exc, _engine.QuickJSError):
        return QuickJSError(str(exc))
    return exc


def _detect_is_async(fn: Callable[..., Any]) -> bool:
    """Infer async-ness of a registered host function.

    Uses ``inspect.iscoroutinefunction`` directly. If it says False
    but the ``__wrapped__`` chain reveals a coroutine function
    underneath (common when a decorator dropped the coroutine
    marker), raise ``TypeError`` rather than silently register as
    sync — the sync path fails at runtime in confusing ways. The
    error message tells the user to pass ``is_async=True``.

    C extensions, callable classes with async ``__call__``, and
    anything else iscoroutinefunction can't see fall through to
    False here; the ``is_async=True/False`` override is the
    escape hatch.
    """
    if inspect.iscoroutinefunction(fn):
        return True
    probe: Any = fn
    for _ in range(5):
        wrapped = getattr(probe, "__wrapped__", None)
        if wrapped is None:
            break
        probe = wrapped
        if inspect.iscoroutinefunction(probe):
            raise TypeError(
                f"could not auto-detect async/sync for {fn!r}: the "
                "callable is not itself a coroutine function but its "
                "__wrapped__ chain contains one. This usually means "
                "a decorator dropped the coroutine marker. Pass "
                "is_async=True explicitly to ctx.register / "
                "@ctx.function(is_async=True)."
            )
    return False


class Context:
    """A JS execution context — globals, eval, host functions.

    One runtime can own many contexts; each has its own global object
    but shares the runtime's heap and interrupt handler.
    """

    def __init__(
        self,
        runtime: Runtime,
        *,
        timeout: float = 5.0,
        propagate: tuple[type[BaseException], ...] = (),
    ) -> None:
        if runtime._closed:
            raise QuickJSError("runtime is closed")
        self._runtime = runtime
        try:
            self._engine_ctx = _engine.QjsContext(runtime._engine_rt)
        except _engine.QuickJSError as e:
            raise QuickJSError(str(e)) from e
        self._timeout = timeout
        self._closed = False
        # The globals proxy holds a QjsHandle to globalThis. Built
        # lazily so a context created solely for eval() with no
        # globals access doesn't pay for the handle allocation.
        self._globals: Globals | None = None

        # Host function registry. fn_id -> Python callable.
        # Monotonically-increasing ints, never reused. The
        # dispatcher looks up fn_id here.
        self._host_registry: dict[int, Callable[..., Any]] = {}
        self._next_fn_id: int = 1
        # Host-exception side channel: when a host fn raises, the
        # dispatcher stashes the Python exception here so the eval
        # boundary can re-raise the original (uncaught path) or thread
        # it via __cause__ on a synthesized HostError (the rare path
        # where JS hand-throws a HostError-named error).
        self._last_host_exception: BaseException | None = None
        # Host exceptions of these types are control flow (e.g. a
        # framework interrupt): the first one raised during an eval is
        # re-raised when the eval ends, even if JS caught the rejection.
        self._propagate = propagate
        self._propagated: BaseException | None = None

        # Async machinery. _eval_async_in_flight is the
        # concurrent-eval guard — only one eval_async / await_promise
        # at a time per context. _pending_tasks tracks the asyncio
        # tasks we've spawned for async host calls so the driving loop
        # knows when to wait vs raise DeadlockError.
        # _pending_completed is the wake-up event the driving loop
        # waits on between tasks. _active_task_group is set during
        # _run_inside_task_group so the async host dispatcher schedules
        # into it instead of loop.create_task.
        self._eval_async_in_flight = False
        self._pending_tasks: dict[int, asyncio.Task[Any]] = {}
        # Async host calls whose result could NOT be delivered into the guest
        # (resolve_pending/reject_pending both raised). Kept so the driving
        # loop can surface a clear error rather than a bare DeadlockError.
        self._failed_settles: dict[int, BaseException] = {}
        self._pending_completed: asyncio.Event | None = None
        self._active_task_group: asyncio.TaskGroup | None = None

        # Wire the Rust-side dispatchers to our Python methods.
        self._engine_ctx.set_host_call_dispatcher(self._dispatch_host_call)
        self._engine_ctx.set_async_host_dispatcher(self._dispatch_async_host_call)

    @property
    def globals(self) -> Globals:
        """Dict-like proxy for `globalThis`. See Globals for semantics."""
        if self._closed:
            raise QuickJSError("context is closed")
        if self._globals is None:
            engine_handle = self._engine_ctx.global_object()
            self._globals = Globals(self, Handle(self, engine_handle))
        return self._globals

    def __enter__(self) -> Context:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        # Dispose the globals handle before closing the engine ctx —
        # otherwise the still-alive Persistent<Value> inside it would
        # outlive its runtime and trip QuickJS's gc_obj_list assertion
        # at JS_FreeRuntime time.
        if self._globals is not None:
            self._globals._handle.dispose()
            self._globals = None
        self._engine_ctx.close()
        self._runtime._unregister_context(self)
        self._closed = True

    def _assert_snapshot_quiescent(self) -> None:
        """A whole-memory snapshot must be taken at a quiescent point — no
        in-flight eval_async and no pending async host tasks — or the captured
        heap (mid-suspension, with a half-driven job queue) would be incoherent.
        Module-mode contexts are V1-unsupported."""
        if self._closed:
            raise QuickJSError("context is closed")
        if self._eval_async_in_flight:
            raise ConcurrentEvalError(
                "cannot snapshot while eval_async is in flight on this context"
            )
        if self._pending_tasks:
            raise QuickJSError("cannot snapshot while async host tasks are pending")
        if self._engine_ctx.module_touched:
            raise NotImplementedError(
                "snapshot of a context that ran module=True eval is not supported in V1"
            )

    def eval_handle(
        self,
        code: str,
        *,
        module: bool = False,
        strict: bool = False,
        filename: str = "<eval>",
        transform_flags: TransformFlagsProvider | None = None,
    ) -> Handle:
        """Evaluate JS code and return the result as an opaque Handle.

        Unlike :meth:`eval`, the result is never marshaled — functions,
        symbols, promises, and other opaque values all come back as
        Handles. ``transform_flags`` overrides the runtime transform policy for
        this call; pass ``SourceTransform.NONE`` to disable transforms.
        """
        if self._closed:
            raise QuickJSError("context is closed")

        self._last_host_exception = None
        self._propagated = None
        self._engine_ctx.take_sync_eval_hit_async_call()
        self._engine_ctx.set_in_sync_eval(True)
        deadline = time.monotonic() + self._timeout
        self._runtime._deadline = deadline
        inner: _engine.QjsHandle
        try:
            inner = self._engine_ctx.eval_handle(
                code,
                module=module,
                strict=strict,
                filename=filename,
                transform_flags=transform_flags,
            )
        except _engine.JSError as e:
            name, message, stack = e.args
            if self._engine_ctx.take_sync_eval_hit_async_call():
                raise sync_eval_handle_async_call_error() from None
            self._raise_classified(name, message, stack, deadline)
        except _engine.MarshalError as e:
            if self._engine_ctx.take_sync_eval_hit_async_call():
                raise sync_eval_handle_async_call_error() from None
            raise MarshalError(str(e)) from None
        finally:
            self._engine_ctx.set_in_sync_eval(False)
            self._runtime._deadline = None
        if self._engine_ctx.take_sync_eval_hit_async_call():
            raise sync_eval_handle_async_call_error()
        handle = Handle(self, inner)
        if self._propagated is not None:
            handle.dispose()
            self._raise_propagated()
        return handle

    def eval(
        self,
        code: str,
        *,
        module: bool = False,
        strict: bool = False,
        filename: str = "<eval>",
        transform_flags: TransformFlagsProvider | None = None,
    ) -> Any:
        """Evaluate JS code and return the result as a Python value.

        The wall-clock timeout is measured from the start of
        each call. The runtime's interrupt handler reads the deadline
        written here and aborts execution when it elapses. ``transform_flags``
        overrides the runtime transform policy for this call; pass
        ``SourceTransform.NONE`` to disable transforms.
        """
        if self._closed:
            raise QuickJSError("context is closed")

        # Clear the side channel at each sync-eval entry so a
        # swallowed raise from an earlier eval can't attach itself as
        # __cause__ on an unrelated later HostError. Preserves the
        # implementation tripwire test_swallowed_host_raise_does_not_leak_cause.
        self._last_host_exception = None
        self._propagated = None
        # Clear any stale sync-eval-hit-async-call flag left
        # from a prior eval that itself raised before consuming it.
        self._engine_ctx.take_sync_eval_hit_async_call()
        self._engine_ctx.set_in_sync_eval(True)

        deadline = time.monotonic() + self._timeout
        self._runtime._deadline = deadline
        result: Any
        try:
            result = self._engine_ctx.eval(
                code,
                module=module,
                strict=strict,
                filename=filename,
                transform_flags=transform_flags,
            )
        except _engine.JSError as e:
            name, message, stack = e.args
            # If an async host fn fired during this sync eval,
            # the user's real bug is "sync eval on a context with
            # async host fns". Surface that instead of whatever
            # downstream error the async-rejected promise produced.
            if self._engine_ctx.take_sync_eval_hit_async_call():
                raise sync_eval_async_call_error() from None
            self._raise_classified(name, message, stack, deadline)
        except _engine.MarshalError as e:
            if self._engine_ctx.take_sync_eval_hit_async_call():
                raise sync_eval_async_call_error() from None
            raise MarshalError(str(e)) from None
        finally:
            self._engine_ctx.set_in_sync_eval(False)
            self._runtime._deadline = None

        # Normal return: still check the flag. An async host fn that
        # fired and whose rejection was caught by JS wouldn't raise,
        # but it's still a bug — the user's code ignored an async-
        # host result.
        if self._engine_ctx.take_sync_eval_hit_async_call():
            raise sync_eval_async_call_error()
        if self._propagated is not None:
            self._raise_propagated()
        return result

    def create_snapshot(self) -> Snapshot:
        """Capture a snapshot of this context.

        The entire guest heap — every object, the atom table, the job queue /
        pending promises, closures, and aliasing — is captured as a flat image.
        Restoring it into a fresh context reconstitutes the full VM
        state, which the old selective-value model could not do.

        Must be taken at a quiescent point (no in-flight ``eval_async``, no
        pending async host tasks).

        Returns:
            A :class:`quickjs_rs.Snapshot` wrapping the memory image.

        Raises:
            NotImplementedError: If this context ran any ``module=True`` eval
                (module-mode snapshot is unsupported in V1).
            ConcurrentEvalError: If ``eval_async`` is in flight.
            QuickJSError: If the context is closed or async host tasks pend.
        """
        self._assert_snapshot_quiescent()
        return Snapshot(self._engine_ctx.create_snapshot())

    async def create_snapshot_async(self, *, timeout: float | None = None) -> Snapshot:
        """Async-compatible snapshot. Same capture as
        :meth:`create_snapshot`; provided so callers in async code can snapshot
        without dropping to the sync API. The capture itself is synchronous (a
        memory copy) — the quiescence guard ensures no async work is mid-flight.
        """
        self._assert_snapshot_quiescent()
        return Snapshot(self._engine_ctx.create_snapshot())

    def _raise_classified(
        self,
        name: str,
        message: str,
        stack: str | None,
        deadline: float | None,
    ) -> NoReturn:
        """Raise the exception that should surface for this rejection.

        For an uncaught host-callback rejection (name == "HostError"
        with a stashed Python exception in the side channel), re-raise
        the original Python exception so callers see the underlying
        ValueError / RuntimeError / etc. directly. Otherwise classify
        the JS error and raise the synthesized QuickJSError.

        JS-visible behavior is unaffected: this only runs when a
        rejection has bubbled past JS try/catch to the eval boundary.
        A pending ``propagate`` exception wins over whatever JS threw.
        """
        if self._propagated is not None:
            self._raise_propagated()
        if (
            name == "HostError"
            and message == _HOST_ERROR_SANITIZED_MESSAGE
            and self._last_host_exception is not None
        ):
            # The (name, message) shape matches what the bridge
            # produces, so this rejection is from a host raise rather
            # than a JS hand-thrown HostError-named error with a
            # different message. ``from None`` so the caught
            # _engine.JSError doesn't show up as ``__context__``
            # ("During handling of the above exception") and leak
            # QuickJS internals into the user's traceback.
            original = self._last_host_exception
            self._last_host_exception = None
            raise original from None
        classified = self._classify_jserror(name, message, stack, deadline)
        raise classified from classified.__cause__

    def _raise_propagated(self) -> NoReturn:
        """Re-raise the ``propagate`` exception a host fn raised during
        this eval. JS may have caught its rejection; it still ends the eval.
        """
        exc = self._propagated
        assert exc is not None
        self._propagated = None
        self._last_host_exception = None
        raise exc from None

    def _classify_jserror(
        self,
        name: str,
        message: str,
        stack: str | None,
        deadline: float | None,
    ) -> QuickJSError:
        """Promote a raw (name, message, stack) triple into the
        right public exception class.

        - name == "HostError": threaded with __cause__ from
          self._last_host_exception so the original Python traceback
          shows up for the user. (Only reached when JS code synthesizes
          a HostError-named throw without an underlying host raise; an
          actual host raise is unwrapped earlier in _raise_classified.)
        - name == "InternalError" with message "interrupted":
          TimeoutError. The runtime's only source of interrupts is
          the wall-clock deadline we install from eval entry; any
          "interrupted" signal therefore means the deadline elapsed.
          A defensive guard against misclassification: if somehow the
          deadline hasn't actually passed, surface as the more
          general InterruptError instead of lying about a timeout.
        - name == "InternalError" with message "out of memory":
          MemoryLimitError. QuickJS raises this from
          JS_ThrowOutOfMemory when an allocation fails past the
          memory limit set by JS_SetMemoryLimit.
        - Everything else falls through to plain JSError. Deep
          recursion never gets here: it traps the wasm instance
          (see the test_stack_overflow_is_jserror_not_memory xfail).
        """
        if name == "HostError":
            cause = self._last_host_exception
            host_err = HostError(name, message, stack)
            if cause is not None:
                host_err.__cause__ = cause
            return host_err
        if name == "InternalError":
            if "interrupted" in message:
                # Our only interrupt source is the deadline. Prefer
                # TimeoutError if it actually elapsed; fall back to
                # InterruptError otherwise so misclassification is
                # loud rather than a false timeout claim.
                if deadline is not None and time.monotonic() >= deadline:
                    return TimeoutError(message)
                return InterruptError(message)
            if "out of memory" in message:
                return MemoryLimitError(message)
        return JSError(name, message, stack)

    # ---- Host function registration ---------------------------------

    def register(
        self,
        name: str,
        fn: Callable[..., Any],
        *,
        is_async: bool | None = None,
    ) -> Callable[..., Any]:
        """Register a Python callable as a JS global function under
        ``name``. Async/sync is auto-detected via
        ``inspect.iscoroutinefunction`` unless ``is_async`` is passed.

        Returns ``fn`` unchanged so ``@ctx.function``-style use
        preserves callable identity.
        """
        if self._closed:
            raise QuickJSError("context is closed")

        if is_async is None:
            is_async = _detect_is_async(fn)

        fn_id = self._next_fn_id
        self._next_fn_id += 1
        self._host_registry[fn_id] = fn
        self._engine_ctx.register_host_function(name, fn_id, is_async)
        return fn

    def function(
        self,
        fn: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        is_async: bool | None = None,
    ) -> Any:
        """Decorator form — registers the decorated function as a JS
        global. Usable bare::

            @ctx.function
            def add(a, b): return a + b

        or as a factory::

            @ctx.function(name="jsName")
            def py_name(x): ...

        The JS name defaults to ``fn.__name__``; override with
        ``name=``. Async/sync auto-detected via
        ``inspect.iscoroutinefunction`` unless ``is_async=`` is
        passed.
        """
        if fn is not None:
            # Bare @ctx.function (no parens).
            js_name = name if name is not None else getattr(fn, "__name__", None)
            if not js_name:
                raise QuickJSError("host function has no __name__; use @ctx.function(name=...)")
            return self.register(js_name, fn, is_async=is_async)

        # Factory form.
        def decorator(f: Callable[..., Any]) -> Callable[..., Any]:
            js_name = name if name is not None else getattr(f, "__name__", None)
            if not js_name:
                raise QuickJSError("host function has no __name__; use @ctx.function(name=...)")
            return self.register(js_name, f, is_async=is_async)

        return decorator

    # ---- Async eval --------------------------------------------------

    async def eval_async(
        self,
        code: str,
        *,
        module: bool = False,
        strict: bool = False,
        filename: str = "<eval>",
        timeout: float | None = None,
        transform_flags: TransformFlagsProvider | None = None,
    ) -> Any:
        """Evaluate code with top-level await + async host-call support.

        Two modes:

        * ``module=False`` (default): script-mode eval with
          JS_EVAL_FLAG_ASYNC. Top-level ``await`` works; the return
          value is the last expression of the script (wrapped as
          ``{value, done}`` under the hood and unwrapped here).
        * ``module=True``: real ES-module eval. ``import`` /
          ``export`` work. Module-scoped bindings (``let``,
          ``const``, ``var``, functions) do NOT leak to global.
          Returns ``None`` — ES modules complete with ``undefined``.
          To surface a value, set ``globalThis.result = ...`` in the
          module and read it with a sync ``ctx.eval("result")``.

        Timeout accounting excludes wall-clock spent awaiting async
        host calls; only JS execution time counts against the deadline.

        Timeout semantics: ``timeout`` overrides this call's deadline.
        If omitted, the context default timeout is used for this call.
        ``transform_flags`` overrides the runtime transform policy for this
        call; pass ``SourceTransform.NONE`` to disable transforms.

        Cancellation: if the enclosing asyncio task is cancelled,
        the driving loop rejects in-flight host-call Promises with a
        HostCancellationError and runs one final pending-jobs drain
        so JS catch/finally handlers execute. If JS absorbs the
        cancellation (catches and returns a value), eval_async
        returns that value without re-raising asyncio.CancelledError.
        """
        settled_handle = await self._eval_and_drive(
            code,
            module=module,
            strict=strict,
            filename=filename,
            timeout=timeout,
            transform_flags=transform_flags,
        )
        # Settled is a Handle; marshal to Python. Two unwrap paths:
        #
        #  * module=True: ES-module eval. The settled value is the
        #    Promise from Module::evaluate, which resolves to
        #    undefined. Returning None short-circuits that —
        #    reading `.value` off `undefined` would raise.
        #  * module=False: script-mode TLA. quickjs-ng wraps the
        #    result as {value, done} when JS_EVAL_FLAG_ASYNC is set
        #    — we unwrap `.value` below.
        try:
            if module:
                return None
            value_handle = settled_handle.get("value")
            try:
                return value_handle.to_python()
            finally:
                value_handle.dispose()
        finally:
            settled_handle.dispose()

    async def eval_handle_async(
        self,
        code: str,
        *,
        module: bool = False,
        strict: bool = False,
        filename: str = "<eval>",
        timeout: float | None = None,
        transform_flags: TransformFlagsProvider | None = None,
    ) -> Handle:
        """Same driving flow as :meth:`eval_async`, but return the
        settled value as a :class:`Handle` rather than marshaling.

        Timeout semantics match :meth:`eval_async`: ``timeout``
        overrides this call's deadline, and the context default is
        used when omitted. ``transform_flags`` overrides the runtime transform
        policy for this call; pass ``SourceTransform.NONE`` to disable
        transforms.

        ``module=True``: returns a Handle to ``undefined`` (ES
        modules complete with undefined). The module's exports are
        not directly exposed — to access them, use bare imports
        from another module or read globals the module set.
        """
        settled_handle = await self._eval_and_drive(
            code,
            module=module,
            strict=strict,
            filename=filename,
            timeout=timeout,
            transform_flags=transform_flags,
        )
        if module:
            # The settled promise resolves to undefined; just return
            # the handle as-is so the caller gets something uniform.
            return settled_handle
        # Script-mode TLA: unwrap the {value, done} envelope.
        try:
            return settled_handle.get("value")
        finally:
            settled_handle.dispose()

    async def _eval_and_drive(
        self,
        code: str,
        *,
        module: bool,
        strict: bool,
        filename: str,
        timeout: float | None,
        transform_flags: TransformFlagsProvider | None,
    ) -> Handle:
        """Shared prologue + eval + driving loop for eval_async and
        eval_handle_async. Returns a Handle to the settled value
        (fulfilled result or {value, done} envelope for module mode).
        Raises on JS exception via the classifier.
        """
        if self._closed:
            raise QuickJSError("context is closed")
        # Check BEFORE touching the engine so
        # a violation is cheap and leaves no side effects.
        if self._eval_async_in_flight:
            raise ConcurrentEvalError(
                "another eval_async is already in flight on this "
                "context; use a separate context for concurrent JS "
                "workloads"
            )
        self._last_host_exception = None
        self._propagated = None
        # Timeout semantics: per-call override or context default.
        if timeout is not None:
            deadline = time.monotonic() + timeout
        else:
            deadline = time.monotonic() + self._timeout

        self._eval_async_in_flight = True
        self._runtime._deadline = deadline
        try:
            settled = await self._run_inside_task_group(
                lambda: self._eval_for_async(
                    code,
                    module,
                    strict,
                    filename,
                    deadline,
                    transform_flags,
                ),
                deadline,
            )
        finally:
            self._runtime._deadline = None
            self._eval_async_in_flight = False
        return settled

    def _eval_for_async(
        self,
        code: str,
        module: bool,
        strict: bool,
        filename: str,
        deadline: float,
        transform_flags: TransformFlagsProvider | None,
    ) -> Handle:
        """Synchronous eval inside an already-open TaskGroup scope.
        Any async host calls dispatched during this eval become
        children of the group.

        Two eval paths:
        * ``module=True``: ``eval_module_async`` uses
          ``Module::evaluate`` — imports + exports work, module
          scoping applies, result is a Promise that resolves to
          undefined.
        * ``module=False``: script-mode eval with
          JS_EVAL_FLAG_ASYNC (``promise=True``). Result is a Promise that resolves to the
          ``{value, done}`` envelope.
        """
        try:
            if module:
                inner = self._engine_ctx.eval_module_async(
                    code,
                    filename=filename,
                    transform_flags=transform_flags,
                )
            else:
                inner = self._engine_ctx.eval_handle(
                    code,
                    module=False,
                    strict=strict,
                    promise=True,
                    filename=filename,
                    transform_flags=transform_flags,
                )
        except _engine.JSError as e:
            name, message, stack = e.args
            self._raise_classified(name, message, stack, deadline)
        except _engine.MarshalError as e:
            raise MarshalError(str(e)) from None
        return Handle(self, inner)

    async def _run_inside_task_group(
        self,
        get_handle: Callable[[], Handle],
        deadline: float,
    ) -> Handle:
        """Open a TaskGroup, obtain the initial
        Handle via ``get_handle`` (runs synchronously inside the
        group so any async host calls dispatched during initial eval
        become children of the group), then drive the resulting
        Promise.

        The TaskGroup must wrap the initial eval so host-call tasks
        scheduled *during* the initial synchronous phase become
        children of the group. Otherwise cancellation doesn't
        cascade to them and they leak.

        Cancellation flow:

        1. Driving loop's ``event.wait()`` raises CancelledError.
        2. We reject every in-flight Promise with a
           HostCancellationError BEFORE TaskGroup teardown so the
           JS-side rejections see live resolvers.
        3. Re-raise to tear down the TaskGroup (cancels remaining
           host-call tasks).
        4. ``except* CancelledError`` outside: clear deadline, run
           final pending-jobs drain so JS catch/finally handlers
           execute, inspect the top-level promise state for
           absorption.
        5. Absorption: fulfilled → return value. Rejected with a
           non-HostCancellationError → JS caught the cancel but its
           cleanup threw; surface that. Rejected with
           HostCancellationError or still pending → not absorbed,
           re-raise CancelledError.
        """
        absorbed_handle: Handle | None = None
        cancelled = False
        handle: Handle | None = None
        try:
            try:
                async with asyncio.TaskGroup() as tg:
                    self._active_task_group = tg
                    # Initial eval happens INSIDE the TaskGroup scope
                    # so dispatched host-call tasks become children.
                    handle = get_handle()
                    # Fast path: non-promise result — no driving.
                    # Don't bind the raw _engine.QjsHandle to a local:
                    # an exception raised below would capture it in
                    # the traceback and keep the handle alive until
                    # cyclic GC collects the exception.
                    if not handle._require_live().is_promise():
                        if self._propagated is not None:
                            self._raise_propagated()
                        fast = handle
                        handle = None  # transferred to caller
                        return fast
                    try:
                        while True:
                            # Step 1: drain microtasks first.
                            self._engine_ctx.run_pending_jobs()

                            # Step 2: check promise state.
                            state = self._engine_ctx.promise_state(handle._require_live())

                            # Step 3: fulfilled → return result.
                            if state == 1:
                                if self._propagated is not None:
                                    self._raise_propagated()
                                result_handle = Handle(
                                    self,
                                    self._engine_ctx.promise_result(handle._require_live()),
                                )
                                handle.dispose()
                                handle = None
                                return result_handle

                            # Step 4: rejected → raise from reason.
                            if state == 2:
                                reason_handle = Handle(
                                    self,
                                    self._engine_ctx.promise_result(handle._require_live()),
                                )
                                try:
                                    self._raise_from_reason_handle(reason_handle, deadline)
                                finally:
                                    reason_handle.dispose()

                            # Step 5/6: pending. A job cut off by the deadline
                            # leaves its promise pending, so check that first.
                            if time.monotonic() >= deadline:
                                raise TimeoutError("eval_async exceeded its deadline")
                            if not self._pending_tasks:
                                if self._failed_settles:
                                    # A host call completed but its result could not be delivered
                                    # because resolve or reject raised. We reject those promises
                                    # now so the await surfaces a catchable error instead of an,
                                    # ambiguous deadlock error. The original cause is captured
                                    # via _last_host_exception which helps with diagnosing issues
                                    # in the future.
                                    stuck = self._failed_settles
                                    self._failed_settles = {}
                                    for pid, exc in stuck.items():
                                        self._last_host_exception = exc
                                        try:
                                            self._engine_ctx.reject_pending(
                                                pid,
                                                "HostError",
                                                _HOST_ERROR_SANITIZED_MESSAGE,
                                                None,
                                            )
                                        except Exception:
                                            pass
                                    continue
                                raise DeadlockError(
                                    "eval_async's top-level promise "
                                    "is pending but no async host "
                                    "calls are in flight. Did you "
                                    "forget to register a function "
                                    "as async (is_async=True)? Or is "
                                    "a JS Promise missing its "
                                    "resolver?"
                                )

                            event = self._pending_completed
                            assert event is not None, (
                                "pending task present but completion event is None"
                            )
                            wait_start = time.monotonic()
                            self._runtime._deadline = None
                            try:
                                await event.wait()
                            finally:
                                deadline += time.monotonic() - wait_start
                                self._runtime._deadline = deadline
                            event.clear()
                    except asyncio.CancelledError:
                        cancelled = True
                        self._reject_pending_with_cancellation()
                        raise
            except* asyncio.CancelledError:
                # Cancellation step 4-6.
                self._runtime._deadline = None
                self._active_task_group = None
                assert handle is not None
                # See note above on the main loop: do not bind raw
                # _engine.QjsHandle values to locals; pass them inline
                # so a raise here cannot capture them in the
                # traceback and trip the cross-thread drop check.
                try:
                    self._engine_ctx.run_pending_jobs()
                    state = self._engine_ctx.promise_state(handle._require_live())
                    if state == 1:
                        absorbed_handle = Handle(
                            self,
                            self._engine_ctx.promise_result(handle._require_live()),
                        )
                        handle.dispose()
                    elif state == 2:
                        reason_handle = Handle(
                            self,
                            self._engine_ctx.promise_result(handle._require_live()),
                        )
                        try:
                            is_our_cancel = self._handle_name_is(
                                reason_handle, "HostCancellationError"
                            )
                            if not is_our_cancel:
                                self._raise_from_reason_handle(reason_handle, None)
                        finally:
                            reason_handle.dispose()
                        handle.dispose()
                    else:
                        handle.dispose()
                except asyncio.CancelledError:
                    handle.dispose()
                if absorbed_handle is None:
                    raise asyncio.CancelledError() from None
        except BaseExceptionGroup as eg:
            if len(eg.exceptions) == 1:
                inner_exc = eg.exceptions[0]
                if isinstance(inner_exc, BaseException):
                    raise inner_exc from inner_exc.__cause__
            raise
        finally:
            if not cancelled:
                self._active_task_group = None
                if handle is not None:
                    handle.dispose()

        # Reached only on absorption.
        assert absorbed_handle is not None
        if self._propagated is not None:
            absorbed_handle.dispose()
            self._raise_propagated()
        return absorbed_handle

    def _raise_from_reason_handle(self, reason: Handle, deadline: float | None) -> None:
        """Read name/message/stack off a JS reason Handle, classify
        via _classify_jserror, and raise. Used by the driving loop
        on the rejected-promise path and by the absorption-inspect
        path when JS caught the cancel but its cleanup threw.
        """
        try:
            name = reason._require_live().get("name").to_python()
        except Exception:
            name = "Error"
        try:
            message = reason._require_live().get("message").to_python()
        except Exception:
            message = str(reason._safe_type_of())
        try:
            stack = reason._require_live().get("stack").to_python()
        except Exception:
            stack = None
        if not isinstance(name, str):
            name = "Error"
        if not isinstance(message, str):
            message = str(message) if message is not None else ""
        if stack is not None and not isinstance(stack, str):
            stack = None
        self._raise_classified(name, message, stack, deadline)

    def _handle_name_is(self, reason: Handle, expected: str) -> bool:
        """Read the `.name` property off a JS exception Handle and
        compare to ``expected``. Used by the absorption-inspect path
        to distinguish our injected HostCancellationError from a
        JS-layer re-throw."""
        try:
            got = reason._require_live().get("name").to_python()
        except Exception:
            return False
        return bool(got == expected)

    def _reject_pending_with_cancellation(self) -> None:
        """Cancellation step 2: reject every in-flight async
        host-call Promise with a HostCancellationError record.
        """
        for pid in list(self._pending_tasks):
            try:
                self._engine_ctx.reject_pending(
                    pid,
                    "HostCancellationError",
                    "eval_async was cancelled",
                    None,
                )
            except Exception:
                # Best-effort: a pid may have been settled between
                # our list() snapshot and the call. Swallow.
                pass

    def _dispatch_async_host_call(self, fn_id: int, args: tuple[Any, ...], pending_id: int) -> int:
        """Async fn_id → coroutine lookup and scheduling.
        Invoked from the Rust async trampoline. Returns 0 on
        successful scheduling, -1 on failure (the Rust side rejects
        the Promise locally with a HostError in that case).
        """
        fn = self._host_registry.get(fn_id)
        if fn is None:
            return -1
        # Don't re-check iscoroutinefunction here — the user may have
        # passed is_async=True for a callable class whose __call__ is
        # async, which iscoroutinefunction doesn't see. Trust the
        # registration; _run_async_host_call will `await fn(*args)`
        # and produce a clear error if the result isn't awaitable.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running asyncio loop. eval_async creates one; raw
            # sync eval doesn't. The Rust-side sync-eval flag already
            # caught this case; reaching here means a loop disappeared
            # mid-dispatch (shouldn't happen). Fail loudly via -1.
            return -1

        if self._pending_completed is None:
            self._pending_completed = asyncio.Event()

        coro = self._run_async_host_call(fn, args, pending_id)
        if self._active_task_group is not None:
            task = self._active_task_group.create_task(coro)
        else:
            # Fall back to loop.create_task — only reachable from
            # shim-level tests or other callers that dispatch outside
            # eval_async.
            task = loop.create_task(coro)
        self._pending_tasks[pending_id] = task
        return 0

    async def _run_async_host_call(
        self,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        pending_id: int,
    ) -> None:
        """Task body for one async host call. On completion, settle
        the JS Promise via resolve_pending / reject_pending, pop from
        the pending-task map, signal the completion event so the
        driving loop can wake.

        The try/finally is load-bearing: a CancelledError arriving
        mid-await raises through the body without reaching the
        explicit settle-and-pop below, which would otherwise leak
        the _pending_tasks entry and break DeadlockError detection.
        """
        resolve_ok = True
        value: Any = None
        err_name = "HostError"
        err_message = ""
        err_stack: str | None = None
        try:
            try:
                value = await fn(*args)
            except asyncio.CancelledError:
                # Cancellation handled by the driving loop: it
                # already called reject_pending with a
                # HostCancellationError before TaskGroup teardown.
                # Propagate to let the task end cleanly.
                raise
            except BaseException as exc:
                resolve_ok = False
                if type(exc) is JSError:
                    # Opt-in: a host fn raising JSError rejects with exactly
                    # that name and message, like a JS throw.
                    err_name, err_message = exc.name, exc.message
                else:
                    self._stash_host_exception(exc)
                    # Stable sanitized payload for the JS-visible rejection;
                    # the side-channel carries the original for re-raise at
                    # the eval boundary if JS doesn't catch.
                    err_message = _HOST_ERROR_SANITIZED_MESSAGE
                err_stack = None

            try:
                if resolve_ok:
                    self._engine_ctx.resolve_pending(pending_id, value)
                else:
                    self._engine_ctx.reject_pending(pending_id, err_name, err_message, err_stack)
            except Exception as settle_exc:
                # The promise was not settled. Two causes are genuinely benign:
                #   1. the context closed under us
                #   2. the pid was already settled by the cancellation walk
                # But a real failure, e.g., the result could not be marshaled back
                # into the guest should not be swallowed otherwise an unsettled
                # promise resurfaces later as an abiguous DeadlockError that
                # discards the true root cause. Here, we settle it anyway, and keep
                # the original exception reachable.

                settle_exc = _public_engine_error(settle_exc)
                settled = False
                if resolve_ok:
                    # Retry once for potential transient failures
                    try:
                        self._engine_ctx.run_pending_jobs()
                        self._engine_ctx.resolve_pending(pending_id, value)
                        settled = True
                    except Exception:
                        # Still can't deliver the result. Store the original
                        # exception so the eval boundary can re-raises it.
                        self._last_host_exception = settle_exc
                if not settled:
                    try:
                        self._engine_ctx.reject_pending(
                            pending_id, err_name, _HOST_ERROR_SANITIZED_MESSAGE, None
                        )
                        settled = True
                    except Exception:
                        settled = False
                if not settled:
                    # Could neither resolve nor reject. Record so the driving loop
                    # surfaces a clear error rather than a bare deadlock error to
                    # keep the original cause.
                    self._failed_settles[pending_id] = settle_exc
        finally:
            self._pending_tasks.pop(pending_id, None)
            if self._pending_completed is not None:
                self._pending_completed.set()

    def _dispatch_host_call(self, fn_id: int, args: tuple[Any, ...]) -> Any:
        """fn_id → callable lookup and call. Invoked from the
        Rust trampoline with the GIL held.

        On user-fn exception: stash the Python exception on the side
        channel and re-raise a sanitized ``_engine.JSError("HostError",
        "Host function failed", None)`` so JS try/catch sees only the
        stable message. If the rejection bubbles out of eval uncaught,
        ``_raise_classified`` consumes the side-channel and re-raises
        the original Python exception.
        """
        fn = self._host_registry.get(fn_id)
        if fn is None:
            raise _engine.JSError(
                "HostError",
                _HOST_ERROR_SANITIZED_MESSAGE,
                None,
            )
        try:
            return fn(*args)
        except BaseException as exc:
            if type(exc) is JSError:
                # Opt-in: a host fn raising JSError throws exactly that in JS.
                raise _engine.JSError(exc.name, exc.message, None) from None
            self._stash_host_exception(exc)
            raise _engine.JSError("HostError", _HOST_ERROR_SANITIZED_MESSAGE, None) from None

    def _stash_host_exception(self, exc: BaseException) -> None:
        self._last_host_exception = exc
        if self._propagated is None and isinstance(exc, self._propagate):
            self._propagated = exc
