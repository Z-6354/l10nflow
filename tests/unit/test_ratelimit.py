from l10n_platform.api.ratelimit import FixedWindowLimiter


def test_window_change_clears_previous_state():
    limiter = FixedWindowLimiter(max_entries=100, window_seconds=60)
    assert limiter.allow("public", "a", 1, now=0)[0] is True
    assert limiter.allow("public", "a", 1, now=1)[0] is False
    assert limiter.allow("public", "b", 1, now=61)[0] is True
    assert len(limiter._state) == 1


def test_identity_capacity_is_bounded():
    limiter = FixedWindowLimiter(max_entries=2, window_seconds=60)
    for index in range(5):
        assert limiter.allow("public", f"id-{index}", 10, now=0)[0] is True
    assert len(limiter._state) == 2
