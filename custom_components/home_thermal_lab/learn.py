# Copyright (c) 2026 MinchinWeb
"""Learn a house's numbers from its own history (standard library only).

Two fits the web setup can run on the recorder instead of asking for numbers:

* ``fit_no_heat``: a zone's no-heat model ``dT/dt = a * (outdoor - room) +
  b * (ground - room) + c + g * light + w * wall_light`` (hypothesis 17; the
  ground and wall terms only when the room has them), by least squares on the
  bins where the furnace was idle, optionally over hour-long blocks.
  ``scripts/shadow_control.py`` does the same with numpy. ``problem`` refuses
  unphysical fits, ``refine_multistep`` refines a fit on simulated paths,
  ``fit_heat_rate`` learns the heating rate from the calls, ``skill`` compares
  the model with holding the temperature, and ``grade`` sums that up.
* ``edge_steps`` and ``blower_kw``: the electrical power of the blower, from the
  steps in whole-house power when the furnace changes state
  (``scripts/blower_power.py`` prints the same steps).
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import statistics

from .hvac import Run
from .shadow import ZoneModel, heated_step, step

Series = list[tuple[datetime, float]]

WALL_TAU_HOURS = 3.0  # a sunlit wall soaks up the sun and gives it up slowly


def lag(
    values: list[float | None],
    step_hours: float,
    tau_hours: float,
    start: float | None = None,
) -> list[float | None]:
    """Smooth a series as a wall would: a first-order lag.

    It starts from ``start``, or from the first known value when that is None.
    An unknown value stays None, and the wall keeps its state across it.
    """
    alpha = 1.0 - math.exp(-step_hours / tau_hours)
    held = start
    out: list[float | None] = []
    for value in values:
        if value is None:
            out.append(None)
            continue
        if held is None:
            held = value
        held += alpha * (value - held)
        out.append(held)
    return out


def bin_held(series: Series, start: datetime, bins: int, width: timedelta) -> list:
    """Time-weighted mean of a held-value series in each bin (None if no data).

    Each reading holds until the next one, so a sensor that only reports on a
    change still fills the bins in between. A reading of None (the sensor was
    unavailable) ends the hold and covers nothing.
    """
    seconds = width.total_seconds()
    sums = [0.0] * bins
    covered = [0.0] * bins
    ordered = sorted(series, key=lambda reading: reading[0])
    for k, (when, value) in enumerate(ordered):
        if value is None:
            continue
        until = ordered[k + 1][0] if k + 1 < len(ordered) else start + bins * width
        first = max(int((when - start) / width), 0)
        last = min(int((until - start) / width), bins - 1)
        for i in range(first, last + 1):
            lo = max(when, start + i * width)
            hi = min(until, start + (i + 1) * width)
            span = (hi - lo).total_seconds()
            if span > 0:
                sums[i] += value * span
                covered[i] += span
    return [
        sums[i] / covered[i] if covered[i] >= 0.5 * seconds else None
        for i in range(bins)
    ]


def bin_fraction(
    runs: list[Run], start: datetime, bins: int, width: timedelta
) -> list[float]:
    """Fraction of each bin covered by ``runs``."""
    out = [0.0] * bins
    seconds = width.total_seconds()
    for run in runs:
        first = max(int((run.start - start) / width), 0)
        last = min(int((run.end - start) / width), bins - 1)
        for i in range(first, last + 1):
            lo = start + i * width
            overlap = (min(run.end, lo + width) - max(run.start, lo)).total_seconds()
            if overlap > 0:
                out[i] += overlap / seconds
    return [min(v, 1.0) for v in out]


def _idle(share: float | None) -> bool:
    """Whether a call is known not to have run in a bin (None: unknown)."""
    return share is not None and share <= 0


def _ran(share: float | None) -> bool:
    """Whether a call is known to have run in a bin (None: unknown)."""
    return share is not None and share > 0


def least_squares(columns: list[list[float]], y: list[float]) -> list[float] | None:
    """Solve ``y ~ sum(beta_k * columns[k])`` by the normal equations.

    Returns None when the columns are linearly dependent.
    """
    n = len(columns)
    a = [
        [
            sum(p * q for p, q in zip(columns[i], columns[j], strict=True))
            for j in range(n)
        ]
        + [sum(p * q for p, q in zip(columns[i], y, strict=True))]
        for i in range(n)
    ]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-12:
            return None
        a[col], a[pivot] = a[pivot], a[col]
        for r in range(n):
            if r != col:
                factor = a[r][col] / a[col][col]
                a[r] = [x - factor * y_ for x, y_ in zip(a[r], a[col], strict=True)]
    return [a[i][n] / a[i][i] for i in range(n)]


@dataclass(frozen=True)
class NoHeatFit:
    """A fitted no-heat model and how much data it rests on.

    Attributes:
        a: Cooling rate toward the outdoor temperature, per hour.
        c: Constant heat gain or loss, C per hour.
        g: Warming per W/m2 of light on the room's windows and roof, C per hour.
        bins: Idle bins used.
        b: Coupling to the ground, per hour (0 for a room above ground).
        w: Warming per W/m2 of (lagged) light on sunlit solid walls, C per hour.
        r2: Share of the variance in the (block) rates the fit explains.
        method: ``one-step`` (rates over single bins), ``block`` (rates over
            blocks of bins) or ``multi-step`` (refined on simulated paths).
        n: Coupling to the neighbouring zones' mean temperature, per hour.
        x: Warming per hour of other zones' furnace calls, C per hour.
        y: Warming per hour of other zones' cooling calls, C per hour (negative).
        f: Warming per hour while the house-wide fan runs alone, C per hour
            (negative: the fan pulls heat out of every room).
        s: Warming per hour while the zone's own fan call runs alone (its
            supply air), C per hour, of either sign.
    """

    a: float
    c: float
    g: float
    bins: int
    b: float = 0.0
    w: float = 0.0
    r2: float = 0.0
    method: str = "one-step"
    n: float = 0.0
    x: float = 0.0
    y: float = 0.0
    f: float = 0.0
    s: float = 0.0


# The sign each learned term must have (1: not negative, -1: not positive, 0:
# either). The cooling bleed and the fan pull heat out, so they are kept only
# when negative. The zone's own supply air warms a zone colder than the house
# and cools a warmer one, so its sign is free.
SIGN = {"y": -1.0, "f": -1.0, "s": 0.0}


# A plausible cooling rate: at 0 or below heat flows the wrong way; above 0.5
# per hour a room would lose most of its difference with outdoors in two hours.
A_MAX = 0.5


def _block_rows(
    room: list,
    outdoor: list,
    light: list,
    heating: list[float],
    hours: float,
    wall: list | None,
    ground: list | None,
    block: int,
    neighbour: list | None = None,
    other: list[float] | None = None,
    cooling: list[float] | None = None,
    other_cool: list[float] | None = None,
    fan: list[float] | None = None,
    own_fan: list[float] | None = None,
) -> list[tuple[float, ...]]:
    """Per idle block: (outdoor - room, rate, light, wall light, ground - room,
    neighbour - room, other zones' heat calls, other zones' cooling calls, fan,
    the zone's own fan).

    A block where the zone's own cooling call ran is not idle, as one where its
    furnace ran is not, nor is one where either is unknown.
    """
    rows = []
    i = 0
    n = len(room)
    while i + block < n:
        span = range(i, i + block)
        if (
            any(room[j] is None or outdoor[j] is None or light[j] is None for j in span)
            or room[i + block] is None
            or not all(_idle(heating[j]) for j in span)
            or (i > 0 and not _idle(heating[i - 1]))
            or (cooling is not None and not all(_idle(cooling[j]) for j in span))
            or (wall is not None and any(wall[j] is None for j in span))
            or (ground is not None and any(ground[j] is None for j in span))
            or (neighbour is not None and any(neighbour[j] is None for j in span))
            or any(
                calls is not None and any(calls[j] is None for j in span)
                for calls in (other, other_cool, fan, own_fan)
            )
        ):
            i += 1
            continue
        mean_room = sum(room[j] for j in span) / block
        rows.append(
            (
                sum(outdoor[j] for j in span) / block - mean_room,
                (room[i + block] - room[i]) / (hours * block),
                sum(light[j] for j in span) / block,
                0.0 if wall is None else sum(wall[j] for j in span) / block,
                (
                    0.0
                    if ground is None
                    else sum(ground[j] for j in span) / block - mean_room
                ),
                (
                    0.0
                    if neighbour is None
                    else sum(neighbour[j] for j in span) / block - mean_room
                ),
                0.0 if other is None else sum(other[j] for j in span) / block,
                0.0 if other_cool is None else sum(other_cool[j] for j in span) / block,
                0.0 if fan is None else sum(fan[j] for j in span) / block,
                0.0 if own_fan is None else sum(own_fan[j] for j in span) / block,
            )
        )
        i += block
    return rows


def fit_no_heat(
    room: list,
    outdoor: list,
    light: list,
    heating: list[float],
    hours: float,
    min_bins: int = 60,
    wall: list | None = None,
    ground: list | None = None,
    block: int = 1,
    neighbour: list | None = None,
    other: list[float] | None = None,
    cooling: list[float] | None = None,
    other_cool: list[float] | None = None,
    fan: list[float] | None = None,
    own_fan: list[float] | None = None,
) -> NoHeatFit | None:
    """Fit the no-heat model on idle bins.

    With ``block`` above 1 each rate is taken over ``block`` bins in a row (and
    the drivers averaged over them), the way ClimateAdvisor averages its
    readings into hour blocks: a thermostat that reports in 0.1 C steps hides a
    0.02 C change over 15 minutes, but much less of a 0.08 C change over an hour.

    A sun, wall, ground, neighbour or leak term that comes out negative is not
    physical; it is dropped and the rest refitted.

    Idle means the zone's own furnace call is off; other zones may be heating
    (the ``other`` term, when given, measures what that brings in).

    Args:
        room: Room temperature per bin (None when unknown).
        outdoor: Outdoor temperature per bin (None when unknown).
        light: Light on the room's windows and roof per bin (None when unknown).
        heating: Fraction of each bin the furnace heated this zone (None when
            unknown, as for every other call share).
        hours: Bin width in hours.
        min_bins: Fewest idle bins to trust a fit.
        wall: Lagged light on the room's sunlit solid walls per bin, if any.
        ground: Ground temperature per bin (None when unknown), for a room
            below ground.
        block: Bins per rate.
        neighbour: Mean temperature of the neighbouring zones per bin (None
            when unknown), for the ``n`` term.
        other: Share of each bin other zones' furnace calls ran (summed over
            them), for the ``x`` term.
        fan: Share of each bin the house-wide fan ran alone, for ``f``.
        own_fan: Share of each bin the zone's own fan call ran alone, for
            ``s``. Left out unless it differs from ``fan`` somewhere (it cannot
            be told apart from ``f`` otherwise).

    Returns:
        The fit, or None if there is too little idle data.
    """
    rows = _block_rows(
        room,
        outdoor,
        light,
        heating,
        hours,
        wall,
        ground,
        block,
        neighbour,
        other,
        cooling,
        other_cool,
        fan,
        own_fan,
    )
    if len(rows) * block < min_bins:
        return None
    y = [r[1] for r in rows]
    wanted = {
        "g": any(r[2] > 0 for r in rows),
        "w": any(r[3] > 0 for r in rows),
        "b": ground is not None,
        "n": neighbour is not None,
        "x": any(r[6] > 0 for r in rows),
        "y": any(r[7] > 0 for r in rows),
        "f": any(r[8] > 0 for r in rows),
        "s": any(r[9] > 0 for r in rows) and any(abs(r[9] - r[8]) > 0.1 for r in rows),
    }
    index = {"a": 0, "g": 2, "w": 3, "b": 4, "n": 5, "x": 6, "y": 7, "f": 8, "s": 9}
    with_a = True
    while True:
        names = [k for k, on in wanted.items() if on]
        cols = [[r[0] for r in rows]] if with_a else []
        cols.append([1.0] * len(rows))
        cols += [[r[index[k]] for r in rows] for k in names]
        beta = least_squares(cols, y)
        if beta is None:
            return None
        if not with_a:
            beta = [0.0, *beta]
        got = dict(zip(names, beta[2:], strict=True))
        negative = [k for k, v in got.items() if v * SIGN.get(k, 1.0) < 0]
        if negative:
            wanted[negative[0]] = False
        elif beta[0] < 0 and with_a and got.get("n", 0.0) > 0:
            # An interior zone: no measurable loss to outdoors of its own.
            with_a = False
        else:
            break
    fitted = [
        sum(
            b * col[j]
            for b, col in zip(beta if with_a else beta[1:], cols, strict=True)
        )
        for j in range(len(y))
    ]
    mean_y = sum(y) / len(y)
    total = sum((v - mean_y) ** 2 for v in y)
    sse = sum((v - f) ** 2 for v, f in zip(y, fitted, strict=True))
    return NoHeatFit(
        beta[0],
        beta[1],
        got.get("g", 0.0),
        len(rows) * block,
        got.get("b", 0.0),
        got.get("w", 0.0),
        r2=1.0 - sse / total if total > 0 else 0.0,
        method="one-step" if block == 1 else "block",
        n=got.get("n", 0.0),
        x=got.get("x", 0.0),
        y=got.get("y", 0.0),
        f=got.get("f", 0.0),
        s=got.get("s", 0.0),
    )


def problem(fit: NoHeatFit | None) -> str | None:
    """Why a fit cannot be used (as ClimateAdvisor rejects its fits), or None.

    ``too little idle data`` when there is no fit; ``wrong sign`` when the room
    would warm toward a colder outdoors (a < 0, as fitted without the
    neighbour term for zones whose thermostat is off and that are driven by the
    rest of the house) or is coupled to nothing (a + b + n = 0); ``out of
    range`` when a, b or n is implausibly large. An interior zone, coupled to
    the house but not measurably to outdoors (a = 0, n > 0), is fine.
    """
    if fit is None:
        return "too little idle data"
    if fit.a < 0 or fit.a + fit.b + fit.n <= 0:
        return "wrong sign"
    if fit.a > A_MAX or fit.b > A_MAX or fit.n > A_MAX:
        return "out of range"
    return None


def fit_with_wall_lag(
    room: list,
    outdoor: list,
    light: list,
    heating: list[float],
    hours: float,
    raw_wall: list,
    taus: tuple[float, ...] = (1.5, 3.0, 6.0),
    **kwargs,
) -> tuple[NoHeatFit | None, float]:
    """Fit with each wall lag in ``taus`` and keep the one that fits best.

    ClimateAdvisor learns the lag of its sun term from the hour the room peaks;
    here the sunlit walls' lag (a first-order delay of the light on them) is
    chosen by the fit itself. Returns the fit and its lag in hours.
    """
    best: tuple[NoHeatFit | None, float] = (None, taus[0])
    for tau in taus:
        fit = fit_no_heat(
            room,
            outdoor,
            light,
            heating,
            hours,
            wall=lag(raw_wall, hours, tau),
            **kwargs,
        )
        if fit is not None and (best[0] is None or fit.r2 > best[0].r2):
            best = (fit, tau)
    return best


@dataclass(frozen=True)
class ZoneData:
    """A zone's binned history, for the checks and fits that simulate.

    Attributes:
        room: Room temperature per bin (None when unknown).
        outdoor: Outdoor temperature per bin (None when unknown).
        light: Light on the windows and roof per bin (None when unknown).
        heating: Fraction of each bin the zone's furnace call ran (None when
            unknown, as for every other call share).
        hours: Bin width in hours.
        wall: Lagged light on sunlit solid walls per bin, if any.
        ground: Ground temperature per bin, for a room below ground.
        neighbour: Mean temperature of the neighbouring zones per bin.
        other: Share of each bin other zones' furnace calls ran.
        setpoint: The heating setpoint per bin (None when the thermostat is off
            or unknown), for the checks that simulate the thermostat.
        cooling: Fraction of each bin the zone's cooling call ran.
        other_cool: Share of each bin other zones' cooling calls ran (summed).
        fan: Share of each bin the house-wide fan ran alone.
        own_fan: Share of each bin the zone's own fan call ran alone.
    """

    room: list
    outdoor: list
    light: list
    heating: list
    hours: float
    wall: list | None = None
    ground: list | None = None
    neighbour: list | None = None
    other: list | None = None
    setpoint: list | None = None
    cooling: list | None = None
    other_cool: list | None = None
    fan: list | None = None
    own_fan: list | None = None

    def drivers(self, j: int) -> dict:
        """The keyword drivers of ``shadow.step`` over bin ``j``."""
        return {
            "wall": 0.0 if self.wall is None else self.wall[j],
            "ground": 0.0 if self.ground is None else self.ground[j],
            "neighbour": 0.0 if self.neighbour is None else self.neighbour[j],
            "other": 0.0 if self.other is None else self.other[j],
            "cool": 0.0 if self.cooling is None else self.cooling[j],
            "other_cool": 0.0 if self.other_cool is None else self.other_cool[j],
            "fan": 0.0 if self.fan is None else self.fan[j],
            "own_fan": 0.0 if self.own_fan is None else self.own_fan[j],
        }


def _usable(data: ZoneData, j: int) -> bool:
    return (
        data.outdoor[j] is not None
        and data.light[j] is not None
        and (data.wall is None or data.wall[j] is not None)
        and (data.ground is None or data.ground[j] is not None)
        and (data.neighbour is None or data.neighbour[j] is not None)
        and data.heating[j] is not None
        and all(
            calls is None or calls[j] is not None
            for calls in (
                data.cooling,
                data.other,
                data.other_cool,
                data.fan,
                data.own_fan,
            )
        )
    )


def idle_starts(data: ZoneData, steps: int, every: int = 1) -> list[int]:
    """Bins from which the room was idle and its drivers known for ``steps`` bins."""
    out = []
    n = len(data.room)
    for i in range(1, n - steps, every):
        if data.room[i] is None:
            continue
        if not all(_idle(data.heating[j]) for j in range(i - 1, i + steps)):
            continue
        if data.cooling is not None and not all(
            _idle(data.cooling[j]) for j in range(i - 1, i + steps)
        ):
            continue
        if all(_usable(data, j) for j in range(i, i + steps)):
            out.append(i)
    return out


def simulate_from(model: ZoneModel, data: ZoneData, i: int, steps: int) -> list:
    """The model's no-heat path from bin ``i`` over ``steps`` bins."""
    path = [data.room[i]]
    for j in range(i, i + steps):
        path.append(
            step(
                path[-1],
                data.outdoor[j],
                data.light[j],
                model,
                data.hours,
                **data.drivers(j),
            )
        )
    return path


@dataclass(frozen=True)
class Skill:
    """Forecast error of a model at one lead, against holding the temperature.

    Attributes:
        model: RMSE of the model's no-heat path, C.
        hold: RMSE of holding the starting temperature, C.
        n: Starts compared.
    """

    model: float
    hold: float
    n: int


def skill(
    model: ZoneModel, data: ZoneData, leads: tuple[int, ...] = (4, 12)
) -> dict[int, Skill]:
    """RMSE at each lead (in bins) from every idle start (hypothesis 17's check)."""
    longest = max(leads)
    errs: dict[int, list[float]] = {k: [] for k in leads}
    holds: dict[int, list[float]] = {k: [] for k in leads}
    for i in idle_starts(data, longest):
        path = simulate_from(model, data, i, longest)
        for k in leads:
            actual = data.room[i + k]
            if actual is None:
                continue
            errs[k].append(path[k] - actual)
            holds[k].append(data.room[i] - actual)
    out = {}
    for k in leads:
        if errs[k]:
            out[k] = Skill(
                math.sqrt(sum(e * e for e in errs[k]) / len(errs[k])),
                math.sqrt(sum(e * e for e in holds[k]) / len(holds[k])),
                len(errs[k]),
            )
    return out


def model_of(fit: NoHeatFit, h: float = 0.0, e: float = 0.0) -> ZoneModel:
    """The simulation model for a fit (with a heating and a cooling rate, if
    known)."""
    return ZoneModel(
        fit.a,
        fit.c,
        fit.g,
        fit.b,
        fit.w,
        h,
        fit.n,
        fit.x,
        e=e,
        y=fit.y,
        f=fit.f,
        s=fit.s,
    )


def refine_multistep(
    fit: NoHeatFit,
    data: ZoneData,
    steps: int = 12,
    every: int = 4,
    iterations: int = 12,
) -> NoHeatFit:
    """Refine a fit to minimise the error of whole simulated paths.

    The one-step (or block) fit minimises the error of each rate; what the
    shadow controller and the day forecast need is the error hours ahead.
    Starting from the fit, a damped Gauss-Newton search (Levenberg-Marquardt)
    adjusts the terms to minimise the squared error of the no-heat path at every
    lead up to ``steps`` bins, from idle starts ``every`` bins apart (the
    neighbours' temperatures and calls as measured). A step that would make a
    term unphysical (a <= 0, a or n above ``A_MAX``, or a negative sun, wall,
    ground, neighbour or leak term) is refused, so an unphysical fit is returned
    as it is.

    Returns the refined fit (``method="multi-step"``), or the fit unchanged if
    there are too few starts or nothing improves.
    """
    starts = idle_starts(data, steps, every)
    if len(starts) < 10:
        return fit
    names = ["a", "c"]
    if any(v is not None and v > 0 for v in data.light):
        names.append("g")
    if data.wall is not None and any(v is not None and v > 0 for v in data.wall):
        names.append("w")
    if data.ground is not None:
        names.append("b")
    if data.neighbour is not None:
        names.append("n")
    if data.other is not None and any(_ran(v) for v in data.other):
        names.append("x")
    if data.other_cool is not None and any(_ran(v) for v in data.other_cool):
        names.append("y")
    if data.fan is not None and any(_ran(v) for v in data.fan):
        names.append("f")
    if fit.s != 0.0:  # only where the fit could tell it from ``f``
        names.append("s")
    theta = [getattr(fit, k) for k in names]

    def residuals(values: list[float]) -> list[float]:
        model = ZoneModel(**dict(zip(names, values, strict=True)))
        out = []
        for i in starts:
            path = simulate_from(model, data, i, steps)
            for k in range(1, steps + 1):
                actual = data.room[i + k]
                if actual is not None:
                    out.append(path[k] - actual)
        return out

    def physical(values: list[float]) -> bool:
        got = dict(zip(names, values, strict=True))
        return (
            0 <= got["a"] <= A_MAX
            and got["a"] + got.get("b", 0.0) + got.get("n", 0.0) > 0
            and got.get("n", 0.0) <= A_MAX
            and all(got.get(k, 0.0) >= 0 for k in ("g", "w", "b", "n", "x"))
            and all(got.get(k, 0.0) <= 0 for k in ("y", "f"))
        )

    if not physical(theta):
        return fit
    r = residuals(theta)
    sse = sum(v * v for v in r)
    damping = 1e-3
    improved = False
    for _ in range(iterations):
        jac = []
        for p in range(len(theta)):
            eps = 1e-6 + 1e-3 * abs(theta[p])
            moved = list(theta)
            moved[p] += eps
            jac.append(
                [(q - v) / eps for q, v in zip(residuals(moved), r, strict=True)]
            )
        jtj = [
            [sum(x * y for x, y in zip(jp, jq, strict=True)) for jq in jac]
            for jp in jac
        ]
        jtr = [sum(x * y for x, y in zip(jp, r, strict=True)) for jp in jac]
        accepted = False
        for _try in range(8):
            damped = [list(row) for row in jtj]
            for p in range(len(theta)):
                damped[p][p] += damping * jtj[p][p]
            delta = least_squares_matrix(damped, [-v for v in jtr])
            if delta is None:
                break
            trial = [t + d for t, d in zip(theta, delta, strict=True)]
            if physical(trial):
                r_trial = residuals(trial)
                sse_trial = sum(v * v for v in r_trial)
                if sse_trial < sse:
                    theta, r, sse = trial, r_trial, sse_trial
                    damping = max(damping / 3, 1e-9)
                    accepted = improved = True
                    break
            damping *= 4
        if not accepted:
            break
    if not improved:
        return fit
    got = dict(zip(names, theta, strict=True))
    return NoHeatFit(
        got["a"],
        got["c"],
        got.get("g", 0.0),
        fit.bins,
        got.get("b", 0.0),
        got.get("w", 0.0),
        r2=fit.r2,
        method="multi-step",
        n=got.get("n", 0.0),
        x=got.get("x", 0.0),
        y=got.get("y", 0.0),
        f=got.get("f", 0.0),
        s=got.get("s", 0.0),
    )


def least_squares_matrix(matrix: list[list[float]], rhs: list[float]) -> list | None:
    """Solve a small square linear system (Gaussian elimination with pivoting)."""
    n = len(rhs)
    m = [[*row, b] for row, b in zip(matrix, rhs, strict=True)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-15:
            return None
        m[col], m[pivot] = m[pivot], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                m[r] = [x - f * y for x, y in zip(m[r], m[col], strict=True)]
    return [m[i][n] / m[i][i] for i in range(n)]


def fit_heat_rate(model: ZoneModel, data: ZoneData, min_calls: int = 5) -> float:
    """The zone's heating rate h (C per hour of furnace call), or 0 if unknown.

    As ClimateAdvisor learns ``k_active``: what the room gained beyond the
    no-heat model over each call and the bin after it (the heat still arriving
    from the ducts), divided by the hours the call ran.
    """
    gained = 0.0
    on_hours = 0.0
    calls = 0
    n = len(data.room)
    i = 1
    while i < n - 1:
        if not _ran(data.heating[i]) or not _idle(data.heating[i - 1]):
            i += 1
            continue
        end = i
        while end < n - 1 and _ran(data.heating[end]):
            end += 1
        end = min(end + 1, n - 1)  # include the bin after the call
        span = range(i, end)
        if (
            data.room[i] is None
            or data.room[end] is None
            or not all(_usable(data, j) for j in span)
        ):
            i = end
            continue
        t = data.room[i]
        for j in span:
            t = step(
                t, data.outdoor[j], data.light[j], model, data.hours, **data.drivers(j)
            )
        gained += data.room[end] - t
        on_hours += sum(data.heating[j] for j in span) * data.hours
        calls += 1
        i = end
    if calls < min_calls or on_hours <= 0:
        return 0.0
    return max(gained / on_hours, 0.0)


def fit_cool_rate(model: ZoneModel, data: ZoneData, min_calls: int = 5) -> float:
    """The zone's cooling rate e (C per hour of cooling call, negative), or 0.

    As ``fit_heat_rate``, for the zone's own cooling calls: what the room lost
    beyond the model without cooling over each call and the bin after it, divided
    by how far a unit rate over the call moves the room (``_cool_sensitivity``).
    That division allows for the room exchanging heat with the outdoors while
    the call runs. Calls during which the furnace ran are skipped.
    """
    if data.cooling is None:
        return 0.0
    bare = ZoneModel(**{**model.__dict__, "e": 0.0})
    lost = 0.0
    sensitivity = 0.0
    calls = 0
    n = len(data.room)
    i = 1
    while i < n - 1:
        if not _ran(data.cooling[i]) or not _idle(data.cooling[i - 1]):
            i += 1
            continue
        end = i
        while end < n - 1 and _ran(data.cooling[end]):
            end += 1
        end = min(end + 1, n - 1)  # include the bin after the call
        span = range(i, end)
        if (
            data.room[i] is None
            or data.room[end] is None
            or not all(_idle(data.heating[j]) for j in range(i, end + 1))
            or not all(_usable(data, j) for j in span)
        ):
            i = end
            continue
        t = data.room[i]
        for j in span:
            t = step(
                t, data.outdoor[j], data.light[j], bare, data.hours, **data.drivers(j)
            )
        lost += data.room[end] - t
        sensitivity += _cool_sensitivity(bare, data.hours, data.cooling, span, end)
        calls += 1
        i = end
    if calls < min_calls or sensitivity <= 0:
        return 0.0
    return min(lost / sensitivity, 0.0)


def _cool_sensitivity(
    model: ZoneModel, hours: float, cooling: list[float], span: range, end: int
) -> float:
    """How far one unit of cooling rate over ``span`` moves the room at ``end``.

    Each bin's cooling is a unit rate for its ``hours``, which the room then
    relaxes from (the exact step), so a bin's effect decays over the bins after
    it: the sum of the bins' shares that reach ``end``.
    """
    k = model.a + model.b + model.n
    decay = math.exp(-k * hours)
    gain = (1.0 - decay) / k if abs(k) > 1e-12 else hours
    return sum(cooling[j] * gain * decay ** (end - 1 - j) for j in span)


def cool_thermostat(
    room: list, cooling: list, min_calls: int = 5
) -> tuple[float, float] | None:
    """The room temperature the zone's air conditioner stops at, and the rise
    above it at which it starts: ``(setpoint, band)``, or None if too few calls.

    The stop is the median room temperature at the end of its calls, the start
    the median at their beginning; the band is the gap between them (at least
    0.2 C, so the simulated air conditioner does not chatter).
    """
    starts: list[float] = []
    ends: list[float] = []
    n = len(room)
    i = 1
    while i < n:
        if not _ran(cooling[i]) or not _idle(cooling[i - 1]):
            i += 1
            continue
        end = i
        while end < n and _ran(cooling[end]):
            end += 1
        if (
            end < n
            and cooling[end] is not None
            and room[i] is not None
            and room[end] is not None
        ):
            starts.append(room[i])
            ends.append(room[end])
        i = end
    if len(starts) < min_calls:
        return None
    stop = statistics.median(ends)
    return stop, max(statistics.median(starts) - stop, 0.2)


FURNACE_LAGS = (0.0, 0.1, 0.2, 0.35, 0.5)  # hours


def heated_starts(data: ZoneData, steps: int, every: int) -> list[int]:
    """Bins from which the drivers and setpoint are known for ``steps`` bins."""
    if data.setpoint is None:
        return []
    out = []
    for i in range(1, len(data.room) - steps, every):
        if data.room[i] is None or data.heating[i - 1] is None:
            continue
        span = range(i, i + steps)
        if all(_usable(data, j) and data.setpoint[j] is not None for j in span):
            out.append(i)
    return out


def heated_error(
    model: ZoneModel,
    data: ZoneData,
    starts: list[int],
    steps: int,
    deadband: float,
) -> float | None:
    """RMSE of the model's paths with the thermostat simulated, over ``steps``.

    From each start the recorded setpoints drive the simulated thermostat
    (calling at the start if the zone was), with the neighbours as measured.
    """
    total = 0.0
    count = 0
    for i in starts:
        room = data.room[i]
        heating = data.heating[i - 1] > 0
        pipe = model.h if heating else 0.0
        for j in range(i, i + steps):
            d = data.drivers(j)
            room, _, heating, pipe = heated_step(
                room,
                heating,
                data.setpoint[j],
                deadband,
                model,
                data.hours,
                data.outdoor[j],
                data.light[j],
                d["wall"],
                d["ground"],
                d["neighbour"],
                d["other"],
                pipe,
                (d["cool"], d["other_cool"], d["fan"], d["own_fan"]),
            )
            actual = data.room[j + 1]
            if actual is not None:
                total += (room - actual) ** 2
                count += 1
    return math.sqrt(total / count) if count else None


def fit_furnace_lag(
    model: ZoneModel,
    data: ZoneData,
    deadband: float = 0.1,
    lags: tuple[float, ...] = FURNACE_LAGS,
    steps: int = 24,
    every: int = 8,
) -> tuple[float, float | None]:
    """The furnace delivery lag (hours) whose heated paths fit history best.

    Hypothesis 13 measured a 6 to 12 minute start lag and 0.2 to 0.45 C of
    overshoot after a call; an instant furnace in the simulation stops exactly
    at the setpoint. Each lag in ``lags`` is tried on 6 hour paths with the
    thermostat simulated (``heated_error``). Returns the lag and its error, or
    ``(0.0, None)`` when the zone cannot heat or has no setpoint history.
    """
    if model.h <= 0:
        return 0.0, None
    starts = heated_starts(data, steps, every)
    if len(starts) < 10:
        return 0.0, None
    best: tuple[float, float | None] = (0.0, None)
    for value in lags:
        err = heated_error(
            ZoneModel(**{**model.__dict__, "lag": value}),
            data,
            starts,
            steps,
            deadband,
        )
        if err is not None and (best[1] is None or err < best[1]):
            best = (value, err)
    return best


def grade(fit: NoHeatFit | None, skills: dict[int, Skill], lead: int = 12) -> str:
    """How far to trust a fit, as ClimateAdvisor's "Calibration" label.

    ``none``: no usable fit (see ``problem``), or no idle history to check it
    on. ``low``: the model does not beat holding the temperature ``lead`` bins
    ahead. ``medium``: it does, on at least 150 idle bins. ``high``: it beats
    holding by a fifth or more, on at least 400 idle bins.
    """
    s = skills.get(lead)
    if fit is None or problem(fit) is not None or s is None:
        return "none"
    if s.model >= s.hold:
        return "low"
    if fit.bins >= 400 and s.model <= 0.8 * s.hold:
        return "high"
    if fit.bins >= 150:
        return "medium"
    return "low"


def _window(
    times: list[datetime], values: list[float], lo: datetime, hi: datetime
) -> list[float]:
    return values[bisect_left(times, lo) : bisect_left(times, hi)]


def edge_steps(
    power: Series,
    heat: list[Run],
    fan: list[Run],
    high: list[Run],
    edge_minutes: float = 2.0,
    noise_kw: float = 0.3,
) -> dict[str, list[float]]:
    """Steps in whole-house power (kW) when the furnace changes state.

    Each is the median power in ``edge_minutes`` after minus before. The kinds:
    ``fan on`` and ``fan off`` (the blower alone), ``heat on`` and ``heat off``
    (heating while the blower already runs) and ``to high stage``. Edges near
    another edge, or where power moved more than ``noise_kw`` on either side
    (another appliance), are skipped.

    Args:
        power: Whole-house power readings, (UTC time, kW), oldest first.
        heat: Merged runs of any zone heating.
        fan: Merged runs of the blower.
        high: Merged runs of the high stage.
        edge_minutes: Window either side of an edge.
        noise_kw: Largest spread allowed in either window.
    """
    edge = timedelta(minutes=edge_minutes)
    ordered = sorted(power)
    times = [t for t, _ in ordered]
    values = [v for _, v in ordered]

    def heating_near(t: datetime) -> bool:
        return any(r.start - edge <= t <= r.end + edge for r in heat)

    def blower_on(t: datetime) -> bool:
        return any(r.start <= t < r.end for r in fan)

    events = {
        "fan on": [r.start for r in fan if not heating_near(r.start)],
        "fan off": [r.end for r in fan if not heating_near(r.end)],
        "heat on": [r.start for r in heat if blower_on(r.start - edge)],
        "heat off": [r.end for r in heat if blower_on(r.end + edge)],
        "to high stage": [r.start for r in high],
    }
    everything = sorted(t for ts in events.values() for t in ts)
    out: dict[str, list[float]] = {}
    for kind, moments in events.items():
        steps = []
        for t in moments:
            if any(
                0 < abs((o - t).total_seconds()) < edge_minutes * 60 for o in everything
            ):
                continue
            before = _window(times, values, t - edge, t)
            after = _window(times, values, t, t + edge)
            if len(before) < 2 or len(after) < 2:
                continue
            if (
                max(before) - min(before) > noise_kw
                or max(after) - min(after) > noise_kw
            ):
                continue
            steps.append(statistics.median(after) - statistics.median(before))
        out[kind] = steps
    return out


def blower_kw(
    steps: dict[str, list[float]], min_edges: int = 5
) -> tuple[dict[str, float], dict[str, int]]:
    """Powers per furnace state (kW) from the edge steps.

    The fan-only power is the median ``fan on`` step (``fan off`` reversed, if
    that has more edges). Heating adds the median ``heat on`` / ``heat off``
    step on top of the fan, and the high stage adds the median ``to high stage``
    step on top of that. A power is left out when its step has fewer than
    ``min_edges`` clean edges.

    Returns:
        The powers learned, and the number of edges behind each step.
    """
    counts = {kind: len(v) for kind, v in steps.items()}

    def median(*kinds: str) -> float | None:
        values: list[float] = []
        for kind in kinds:
            sign = -1.0 if kind.endswith("off") else 1.0
            values += [sign * v for v in steps.get(kind, [])]
        return statistics.median(values) if len(values) >= min_edges else None

    out: dict[str, float] = {}
    fan = median("fan on", "fan off")
    heat = median("heat on", "heat off")
    high = median("to high stage")
    if fan is not None:
        out["fan"] = fan
    if heat is not None:
        out["heat_low"] = (fan or 0.0) + heat
        if high is not None:
            out["heat_high"] = out["heat_low"] + high
    return out, counts
