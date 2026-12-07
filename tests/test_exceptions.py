"""Exception propagation. See README.md."""

from __future__ import annotations

import pytest

from quickjs_rs import HostError, JSError, Runtime


def test_js_thrown_error_surfaces_name_message_stack() -> None:
    with Runtime() as rt:
        with rt.new_context() as ctx:
            with pytest.raises(JSError) as excinfo:
                ctx.eval("throw new RangeError('out of bounds')")
            assert excinfo.value.name == "RangeError"
            assert excinfo.value.message == "out of bounds"
            assert excinfo.value.stack is not None


def test_host_exception_bubbles_out_as_original() -> None:
    """Uncaught host raise → original Python exception escapes ctx.eval."""
    with Runtime() as rt:
        with rt.new_context() as ctx:
            @ctx.function
            def fail() -> None:
                raise KeyError("missing")

            with pytest.raises(KeyError, match="missing"):
                ctx.eval("fail()")


def test_host_exception_side_channel_cleared_between_evals() -> None:
    """A first eval that raises a host exception must not poison a
    later, unrelated eval. The bridge clears _last_host_exception at
    each eval entry so a JS-thrown TypeError after an earlier host raise
    surfaces as a plain JSError with no Python-side cause attached.
    """
    with Runtime() as rt:
        with rt.new_context() as ctx:
            @ctx.function
            def fail() -> None:
                raise KeyError("first call")

            # First eval bubbles out the original KeyError.
            with pytest.raises(KeyError, match="first call"):
                ctx.eval("fail()")

            # A plain JS-thrown error that isn't HostError-named should
            # raise as JSError with no Python-side cause.
            with pytest.raises(JSError) as second:
                ctx.eval("throw new TypeError('unrelated')")
            assert second.value.name == "TypeError"
            assert second.value.__cause__ is None


def test_swallowed_host_raise_does_not_leak_cause_into_later_eval() -> None:
    """Host A raises; JS catches and drops the error; a LATER eval
    synthesizes a HostError-named throw by hand. That synthetic error
    must not inherit Host A's Python traceback — the side-channel needs
    to be cleared when a fresh user-facing eval starts.
    """
    with Runtime() as rt:
        with rt.new_context() as ctx:
            @ctx.function
            def swallowed() -> None:
                raise RuntimeError("swallowed in JS")

            # First eval catches the host error in JS and returns normally.
            # The raise still lands in the bridge's side-channel.
            assert ctx.eval(
                "try { swallowed(); 'unreachable'; } catch (e) { 'caught' }"
            ) == "caught"

            # Second eval synthesizes a HostError-named throw from pure JS
            # (no host function involved). Its __cause__ should be None —
            # the bridge must have cleared the channel at this eval's start.
            with pytest.raises(HostError) as excinfo:
                ctx.eval(
                    "const e = new Error('fake'); e.name = 'HostError'; throw e;"
                )
            assert excinfo.value.__cause__ is None


def test_within_eval_synthesized_hosterror_not_misattributed_to_swallowed_raise() -> None:
    """Same eval: host A raises and JS catches it; JS then hand-throws an
    error with name='HostError'. The synthesized throw must surface as
    HostError (not as the swallowed Python exception). The bridge's
    re-raise unwrap is keyed on the (name, message, stack) shape that
    only the bridge produces, so a JS-synthesized HostError-named throw
    with a custom message and a JS stack does not consume the side
    channel.
    """
    with Runtime() as rt:
        with rt.new_context() as ctx:
            @ctx.function
            def swallowed() -> None:
                raise RuntimeError("never see this")

            with pytest.raises(HostError) as excinfo:
                ctx.eval(
                    "try { swallowed(); } catch (e) {}"
                    " const fake = new Error('synth'); fake.name = 'HostError'; throw fake;"
                )
            assert excinfo.value.message == "synth"
            assert not isinstance(excinfo.value, RuntimeError)


def test_js_catches_hosterror_and_reads_name_and_message() -> None:
    """The HostError the host throws must be catchable from JS with its
    name and message intact. ."""
    with Runtime() as rt:
        with rt.new_context() as ctx:
            @ctx.function
            def raiser() -> None:
                raise ValueError("inner detail")

            assert (
                ctx.eval(
                    "try { raiser(); 'unreachable'; }"
                    " catch (e) { `${e.name}: ${e.message}` }"
                )
                == "HostError: Host function failed"
            )


def test_non_error_throw_coerces_to_jserror() -> None:
    """`throw 'x'` / `throw 42` surface as JSError(name='Error',
    message=<coerced string>, stack=None). The shim coerces via ToString."""
    with Runtime() as rt:
        with rt.new_context() as ctx:
            with pytest.raises(JSError) as s_exc:
                ctx.eval("throw 'bare string'")
            assert s_exc.value.name == "Error"
            assert s_exc.value.message == "bare string"
            assert s_exc.value.stack is None

            with pytest.raises(JSError) as n_exc:
                ctx.eval("throw 42")
            assert n_exc.value.name == "Error"
            assert n_exc.value.message == "42"
            assert n_exc.value.stack is None


def test_host_raised_jserror_reaches_js_unsanitized() -> None:
    with Runtime() as rt:
        with rt.new_context() as ctx:

            @ctx.function
            def lookup() -> None:
                raise JSError("RangeError", "no such id")

            assert ctx.eval("try { lookup() } catch (e) { `${e.name}: ${e.message}` }") == (
                "RangeError: no such id"
            )
            with pytest.raises(JSError) as excinfo:
                ctx.eval("lookup()")
            assert type(excinfo.value) is JSError
            assert (excinfo.value.name, excinfo.value.message) == ("RangeError", "no such id")


async def test_async_host_raised_jserror_reaches_js_unsanitized() -> None:
    with Runtime() as rt:
        with rt.new_context() as ctx:

            @ctx.function
            async def lookup() -> None:
                raise JSError("Error", "timed out")

            caught = await ctx.eval_async(
                "try { await lookup() } catch (e) { `${e.name}: ${e.message}` }"
            )
            assert caught == "Error: timed out"
            with pytest.raises(JSError) as excinfo:
                await ctx.eval_async("await lookup()")
            assert type(excinfo.value) is JSError
            assert (excinfo.value.name, excinfo.value.message) == ("Error", "timed out")


class _Interrupt(Exception):
    """Stands in for a framework control-flow signal (e.g. GraphInterrupt)."""


def test_propagate_exception_survives_js_catch() -> None:
    with Runtime() as rt:
        with rt.new_context(propagate=(_Interrupt,)) as ctx:
            @ctx.function
            def pause() -> None:
                raise _Interrupt("approve?")

            with pytest.raises(_Interrupt, match="approve"):
                ctx.eval("try { pause() } catch (e) {} 'done'")
            # Cleared once raised: the next eval is unaffected.
            assert ctx.eval("1 + 1") == 2


async def test_async_propagate_exception_survives_js_catch() -> None:
    with Runtime() as rt:
        with rt.new_context(propagate=(_Interrupt,)) as ctx:
            async def pause() -> None:
                raise _Interrupt("approve?")

            ctx.register("pause", pause)
            for code in (
                "try { await pause() } catch (e) {} 'done'",
                "await pause().catch(() => {}); 'done'",
                "await Promise.allSettled([pause()]); 'done'",
                "try { await pause() } catch (e) { throw new Error('other') }",
            ):
                with pytest.raises(_Interrupt, match="approve"):
                    await ctx.eval_async(code)


async def test_caught_host_error_not_in_propagate_stays_caught() -> None:
    with Runtime() as rt:
        with rt.new_context(propagate=(_Interrupt,)) as ctx:
            async def fail() -> None:
                raise KeyError("missing")

            ctx.register("fail", fail)
            assert await ctx.eval_async("try { await fail() } catch (e) {} 'done'") == "done"
