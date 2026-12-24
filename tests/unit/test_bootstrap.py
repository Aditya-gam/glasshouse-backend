"""Unit (M3.4): the bootstrap interval over repeated adversary readings."""

import pytest

from app.domain.bootstrap import bootstrap_interval


def test_interval_brackets_the_mean_and_is_reproducible() -> None:
    readings = [0.85, 0.86, 0.84, 0.85, 0.87]

    interval = bootstrap_interval(readings)

    assert interval.point == pytest.approx(0.854)
    assert 0.84 <= interval.lo < interval.point < interval.hi <= 0.87
    assert bootstrap_interval(readings) == interval  # seeded


def test_identical_readings_have_no_spread() -> None:
    interval = bootstrap_interval([0.8] * 5)

    assert interval.lo == interval.hi == pytest.approx(0.8)


def test_no_readings_is_an_error() -> None:
    with pytest.raises(ValueError, match="at least one reading"):
        bootstrap_interval([])
