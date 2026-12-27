"""Tests for the pure (OS-independent) waiter/retry helpers in erp.wininput.

The Win32 keyboard/window helpers are only exercised on the host (they raise a clear RuntimeError
when pywin32 is absent); here we cover the condition-based waiting and retry logic that replaces the
old fixed sleeps, using injected fake clocks so the tests are instant and deterministic."""
import pytest

from piauto.erp import wininput as wi


class FakeClock:
    """Monotonic clock + sleep that advance virtual time with no real delay."""

    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


# --- wait_for ----------------------------------------------------------------
def test_wait_for_returns_value_when_predicate_true_immediately():
    val = wi.wait_for(lambda: "ready", timeout=5, clock=lambda: 0, sleep=lambda s: None)
    assert val == "ready"


def test_wait_for_polls_until_true():
    fc = FakeClock()
    state = {"n": 0}

    def pred():
        state["n"] += 1
        return state["n"] >= 4          # true on the 4th poll

    val = wi.wait_for(pred, timeout=100, interval=0.5, clock=fc.now, sleep=fc.sleep)
    assert val is True
    assert state["n"] == 4


def test_wait_for_times_out_returns_none():
    fc = FakeClock()
    val = wi.wait_for(lambda: False, timeout=2, interval=0.5, clock=fc.now, sleep=fc.sleep)
    assert val is None
    assert fc.t >= 2                     # advanced at least to the deadline


def test_wait_for_swallows_predicate_exceptions_then_succeeds():
    fc = FakeClock()
    state = {"n": 0}

    def pred():
        state["n"] += 1
        if state["n"] < 2:
            raise RuntimeError("window not up yet")
        return "up"

    assert wi.wait_for(pred, timeout=10, interval=1, clock=fc.now, sleep=fc.sleep) == "up"


# --- retry -------------------------------------------------------------------
def test_retry_returns_first_success():
    assert wi.retry(lambda: 7, attempts=3, sleep=lambda s: None) == 7


def test_retry_recovers_after_failures():
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ValueError("transient")
        return "ok"

    errs = []
    out = wi.retry(fn, attempts=5, sleep=lambda s: None, on_error=lambda a, e: errs.append(a))
    assert out == "ok" and calls["n"] == 3
    assert errs == [1, 2]                # logged each failed attempt


def test_retry_reraises_last_after_exhaustion():
    def fn():
        raise OSError("still down")

    with pytest.raises(OSError, match="still down"):
        wi.retry(fn, attempts=2, sleep=lambda s: None)


# --- win32 helpers are import-safe and fail clearly off the host -------------
def test_vk_table_has_forms_navigation_keys():
    for k in ("ENTER", "TAB", "F8", "DOWN", "PGDN"):
        assert k in wi.VK


def test_find_window_requires_win32(monkeypatch):
    # Simulate a non-Windows / no-pywin32 host: _require_win32 must raise a clear RuntimeError.
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name.startswith("win32"):
            raise ImportError("no pywin32")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RuntimeError, match="pywin32"):
        wi.find_window("Pridesys")
