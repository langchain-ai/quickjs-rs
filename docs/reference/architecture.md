# Architecture

quickjs-rs is a pure-Python package around two WebAssembly modules: a JavaScript engine and a TypeScript stripper.
[wasmtime](https://wasmtime.dev/) runs them inside your Python process. This page names every piece, says what is
shared and what is not, and follows a value, a host call, and an eval across the boundary.

| File | Built from | What it is |
| --- | --- | --- |
| `_guest.wasm` | `crates/quickjs-wasm` | [quickjs-ng](https://quickjs-ng.github.io/quickjs/) through the [rquickjs](https://github.com/DelSkayn/rquickjs) Rust bindings, compiled to `wasm32-wasip1` |
| `_transform.wasm` | `crates/quickjs-wasm-transform` | A TypeScript stripper built on [OXC](https://oxc.rs/) |

Both files are compiled from source when the wheel is built and ship inside it. Because they are WebAssembly, the
wheel has no platform-specific code of its own. wasmtime is the only native dependency.


## The wasmtime objects

wasmtime splits code from state. Code is compiled once and shared by every context. State lives in a store, and each
context owns one. Sharing a module between contexts is like two processes running the same binary: the code is shared,
and every running copy has its own memory.

![Shared by the process: the Engine compiles _guest.wasm into a Module, and two Linkers define its imports. Each Context owns a Store. The Module and a Linker are instantiated into it, giving an Instance with its exports and __stack_pointer global, and a linear Memory holding the QuickJS runtime and context, the JS heap, handles, pending promises and module cache. Context B has its own Store, Instance and Memory.](../images/architecture.svg)

| Object | How many | What it holds | Where in quickjs-rs |
| --- | --- | --- | --- |
| [`Engine`](https://docs.wasmtime.dev/api/wasmtime/struct.Engine.html) | One per process | Compiler settings and compiled code | `shared_wasmtime_engine()` in `_wasmtime.py` |
| [`Module`](https://docs.wasmtime.dev/api/wasmtime/struct.Module.html) | One per `.wasm` file per process | `_guest.wasm` compiled to machine code. No state. | `shared_wasm_artifact()` in `_wasmtime.py` |
| [`Linker`](https://docs.wasmtime.dev/api/wasmtime/struct.Linker.html) | Two per process | The host functions the module imports. A second linker adds a clock override, used only by runtimes with `clock=`. | `_build_shared_linker()`, `_hosted_linker()` in `_engine.py` |
| [`Store`](https://docs.wasmtime.dev/api/wasmtime/struct.Store.html) | One per context | Everything mutable: the instance, its memory, its globals, and its WASI settings | `_Instance.store` |
| [`Instance`](https://docs.wasmtime.dev/api/wasmtime/struct.Instance.html) | One per context | The module instantiated in that store, with its exports | `_Instance.inst` |
| [`Memory`](https://docs.wasmtime.dev/api/wasmtime/struct.Memory.html) | One per context | The instance's linear memory: the whole JavaScript heap | `_Instance.mem` (the `memory` export) |

A wasm instance can read and write only its own linear memory, and it can call only the functions its linker gave it.
That is the isolation every other guarantee rests on. See WebAssembly's
[security model](https://webassembly.org/docs/security/) and the
[linear memory concept](https://developer.mozilla.org/en-US/docs/WebAssembly/Guides/Concepts).

Compiling the module is slow, up to about a second on a small machine. It happens once, on the first context.
Instantiating the compiled module in a new store is fast, which is what makes a context cheap.

## The Python layers

Each public class sits on a thin engine class in `_engine.py`, which drives the wasm exports.

| Public class | Engine class | What the engine class does |
| --- | --- | --- |
| `Runtime` | `QjsRuntime` | Holds the settings, the module loader, and the interrupt handler. Keeps a weak set of its instances so changes reach all of them. |
| `Context` | `QjsContext`, which owns one `_Instance` | `_Instance` owns the store and instance, calls exports through `_Instance.c()`, and implements the imports. |
| `Handle` | `QjsHandle` | One reference to a value inside the engine, with a disposed flag. |
| `Snapshot` | none | Wraps the bytes from `_Instance.snapshot()`. |

`Runtime` creates no QuickJS object itself. Each `_Instance` creates its own QuickJS runtime and context inside the
engine the first time an export needs them.

## The boundary

An instance can call only what its linker defines: four functions of quickjs-rs's own under `env`, and a few
[WASI](https://wasi.dev/) functions with nothing behind them. The host and the engine share only those imports, the
engine's exports, and the engine's linear memory. Every export takes and returns integers, and a JavaScript value
stays in the engine, where the host refers to it by a handle.

Arrays and objects cross as one JSON string when they can (`to_json` and `new_from_json`), instead of one call per
property. That is why nested values follow JSON rules. See [values](../concepts/values.md).

[Engine ABI](../reference/abi.md) has every import and export, the memory and handle ownership rules, and diagrams of each
crossing.

## How a host call works

Registering a function (`QjsContext.register_host_function`) records `name → fn_id` in the instance, calls
`new_function(name)` to build a JavaScript function that remembers only the name, and sets it on `globalThis`.

When a script calls it:

1. **The engine calls out.** The function makes temporary handles for `this` and each argument, then calls the `host_call` import with the
   name and the handles.
2. **The import finds its instance.** The import is shared by every instance, so `_tramp_host_call` reads the running instance from the thread-local
   `_CUR` and forwards to `_Instance._host_call`. See [routing across threads](#routing-across-threads).
3. **The host looks up the name.** `_Instance._host_call` reads the name with a bounds check and looks it up. An unknown name fails the call. Each
   argument is converted to Python, so a function or promise argument fails it too.
4. **A sync function runs.** `Context._dispatch_host_call` calls your function on the evaluating thread. Its return value is converted into a
   new handle and returned to the engine.
5. **An async function is scheduled.** The host calls `new_promise`, which stores the promise's resolve and reject functions under a numeric ID.
   `Context._dispatch_async_host_call` starts your coroutine as a task in the eval's `asyncio.TaskGroup`, and the
   script gets the pending promise straight back. When the task finishes, `resolve_deferred` or `reject_deferred`
   settles the promise by ID. An unknown or already-settled ID is rejected with `STATUS_BAD_INPUT`.

On any failure, the import returns `-1` and the engine itself creates `HostError: Host function failed`. No text from
the host is written into JavaScript on this path. The Python exception is kept, and `Context._raise_classified`
raises it from the eval if the script does not catch the `HostError`.

The engine stores only the name, so the JavaScript function is part of a snapshot and the Python function is not.
That is why you register again after a restore.

## How an eval runs

A sync eval (`Context.eval`):

1. Writes an absolute deadline into `Runtime._deadline`.
2. Strips TypeScript if a transform policy asks for it.
3. Calls `eval_code`, or `eval_module` for `module=True`.
4. While JavaScript runs, QuickJS calls its interrupt handler every so often. The handler compares WASI's monotonic
   clock with the deadline the host wrote into the engine's `DeadlineSlot`, so no Python runs on the hot loop. A
   runtime with a host `clock` calls `host_interrupt` instead. Once the deadline has passed, QuickJS throws an error
   that scripts cannot catch.
5. On `STATUS_JS_ERROR`, takes the exception with `last_exception` and classifies it (see [errors](../reference/errors.md)).
   Otherwise converts the result to Python.
6. Clears the deadline.

An async eval (`Context._eval_and_drive`) runs the code with `eval_async` or `eval_module_async`, inside an
`asyncio.TaskGroup`, then drives the resulting promise:

```text
loop:
    execute_pending_jobs()                   # run queued promise callbacks, at most 100,000 per pass
    state = promise_state(result)
    if fulfilled: return promise_result(result)
    if rejected:  classify the reason and raise
    if the deadline has passed: raise TimeoutError   # a callback was cut off, or the budget ran out
    if no async host call is in flight: raise DeadlockError
    clear the deadline, wait for a host call to finish, then extend the deadline by the time waited
```

Clearing the deadline while waiting is why awaited host time does not count against the timeout. The cap per pass
keeps a script that queues callbacks forever from stalling the loop, and the deadline still applies inside each pass.

## Routing across threads

wasmtime-py keeps registered host functions in a process-wide table without a lock. Registering them per instance
corrupted that table when threads created and closed contexts at the same time. So the four `env` imports are
registered once, on the shared linkers.

A shared import cannot know which instance called it. Every export call goes through `_Instance.c()`, which sets the
thread-local `_CUR.inst` to its instance for the duration of the call and restores the previous value afterwards.
Imports only fire during an export call, on the same thread, so `_CUR.inst` always names the caller. Nested calls,
such as a host function building its return value, restore correctly because the previous value is saved.

Inside the engine, `with_context` in `engine.rs` does the same for re-entry: the outer call records the live QuickJS
context in `CURRENT_RAW_CTX`, and a nested call reuses it instead of locking again.

## Snapshots

A snapshot is the `memory` export's bytes plus the `__stack_pointer` global, behind a 52-byte header
(`_Instance.snapshot()`). Restore (`_Instance.restore()`) checks the header, grows the destination memory if needed,
copies the image in, and sets the stack pointer. Because all engine state lives in linear memory, nothing else is
needed. See [snapshots](../concepts/snapshots.md#format) for the header.

## TypeScript

The TypeScript stripper is a separate module, so the engine stays small and a parser bug cannot touch a JavaScript
heap. Each `_Instance` owns a `SourceTransformer` (`_transform.py`), which creates its own store and instance of
`_transform.wasm` on first use. Results are cached by build, name, source hash, and flags. If a transform call fails,
the transformer drops its store and makes a new one next time.

## Design decisions

| Decision | Why | What it costs |
| --- | --- | --- |
| Run the engine in WebAssembly, not as a native extension | A memory bug in a C engine stays in its sandbox instead of the Python process. One universal wheel. | Slower calls across the boundary. The engine's stack check does not work, so deep recursion traps. Isolation depends on wasmtime. |
| One store and instance per context | No mutable state is shared between contexts. A snapshot is a memory copy. | A linear memory per context, and built-in objects set up per context. |
| Integer-only exports and handles | Small on both sides. No code generation. Value conversion lives in one place, the Python adapter. | Deep values need many calls, which led to the JSON fast path and its rules. |
| Whole-memory snapshots | Closures, pending promises, and engine state survive exactly, with no serializer to maintain. | Large images, tied to one build, holding every secret, not signed. |
| Fixed host error message | Exception text often holds paths, queries, or secrets. None of it reaches scripts. | Scripts cannot tell failures apart. Host functions that need to say why should return it as data. |
| The host owns module resolution | No built-in policy to get wrong. With no loader, nothing loads. | You write the loader. |
| One host clock, no separate seed | The engine seeds `Math.random()` from the clock, so one setting makes runs repeatable. | Contexts under a frozen clock share random numbers. |
