"""Numerically stable linear clock-drift fitting.

The acquisition timestamps are large int64 nanosecond values. Fitting them
directly with BLAS-backed helpers can lose precision, and some local NumPy
builds fail inside ``polyfit``. This module uses a small pure-Python
least-squares fit around the first timestamp instead.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable
from numbers import Integral


@dataclass(frozen=True)
class LinearClockFit:
    """Linear mapping ``y = slope * x + intercept`` for timestamp data."""

    slope: float
    intercept: float
    x_origin: int | float
    y_origin: int | float
    relative_intercept: float
    residuals: tuple[float, ...]

    @property
    def samples(self) -> int:
        return len(self.residuals)

    @property
    def residual_mean(self) -> float:
        return math.fsum(self.residuals) / self.samples

    @property
    def residual_std(self) -> float:
        mean = self.residual_mean
        return math.sqrt(math.fsum((r - mean) ** 2 for r in self.residuals) / self.samples)

    @property
    def residual_max_abs(self) -> float:
        return max(abs(r) for r in self.residuals)

    def predict(self, x: float) -> float:
        """Predict y with origin-relative arithmetic to reduce cancellation."""
        delta = int(x) - self.x_origin if isinstance(x, Integral) else float(x) - self.x_origin
        return self.y_origin + (self.relative_intercept + self.slope * delta)

    def predict_ns(self, x: int) -> int:
        return int(self.y_origin) + round(
            (self.y_origin - int(self.y_origin)) + self.relative_intercept
            + self.slope * (int(x) - self.x_origin))


def fit_linear_timestamps(
    x_values: Iterable[float],
    y_values: Iterable[float],
) -> LinearClockFit:
    """Fit ``y = slope*x + intercept`` without NumPy linear algebra."""
    xs = [int(v) if isinstance(v, Integral) else float(v) for v in x_values]
    ys = [int(v) if isinstance(v, Integral) else float(v) for v in y_values]
    if len(xs) != len(ys):
        raise ValueError(f'x/y length mismatch: {len(xs)} != {len(ys)}')
    if len(xs) < 2:
        raise ValueError(f'Need at least 2 samples for linear fit, got {len(xs)}')

    if not all(math.isfinite(v) for values in (xs, ys) for v in values):
        raise ValueError('Cannot fit clock drift: timestamps must be finite')
    x0, y0 = xs[0], ys[0]
    dxs = [float(x - x0) for x in xs]
    dys = [float(y - y0) for y in ys]
    n = len(xs)
    scale = max(abs(x) for x in dxs)
    if not scale:
        raise ValueError('Cannot fit clock drift: x values are constant')
    scaled = [x / scale for x in dxs]
    mean_x = math.fsum(scaled) / n
    mean_y = math.fsum(dys) / n
    denominator = math.fsum((x - mean_x) ** 2 for x in scaled)
    slope = (math.fsum((x - mean_x) * (y - mean_y) for x, y in zip(scaled, dys))
             / denominator / scale)
    relative_intercept = mean_y - slope * (mean_x * scale)
    intercept = y0 + relative_intercept - slope * x0
    residuals = tuple(y - (relative_intercept + slope * x) for x, y in zip(dxs, dys))

    return LinearClockFit(
        slope=slope,
        intercept=intercept,
        x_origin=x0,
        y_origin=y0,
        relative_intercept=relative_intercept,
        residuals=residuals,
    )
