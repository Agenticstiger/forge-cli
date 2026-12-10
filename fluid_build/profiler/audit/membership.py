# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The membership inference check, run by SynthEval 1.7.3 (MIT).

A classifier is trained to tell synthetic records from holdout records and is then
asked to tell the training records from the holdout ones; a macro F1 near 0.5 means it
cannot. The metric is SynthEval's ``MIAClassifier`` (keyword ``mia``), called directly
rather than through the whole SynthEval pipeline, with the tables prepared here.

NumPy's global random generator is seeded with a fixed public value before the call,
and the metric's LightGBM runs on one thread (SynthEval 1.7.3 builds it as
``LGBMClassifier(verbosity=-1, n_jobs=1)``), so the same tables give the same figure.
The figure must be a share, from 0 to 1; anything else is a failure of the check.

SynthEval, pandas and NumPy come from the ``[audit]`` extra and are imported only
inside :func:`_run_membership`, the one seam tests replace; ``fluid --help`` and an audit
without ``--membership`` never load them. Without them :class:`MembershipUnavailable`
says what to install.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, cast

__all__ = [
    "AUDIT_INSTALL_COMMAND",
    "MEMBERSHIP_SEED",
    "MembershipFailed",
    "MembershipUnavailable",
    "SYNTHEVAL_REQUIREMENT",
    "SYNTHEVAL_VERSION",
    "membership_macro_f1",
    "require_installed",
]

#: The pin ``[audit]`` names in ``pyproject.toml``. The CLI cannot read that file once
#: installed, so the install message repeats it; ``tests/profiler/audit/test_membership.py``
#: keeps them equal.
SYNTHEVAL_VERSION = "1.7.3"
SYNTHEVAL_REQUIREMENT = f"syntheval=={SYNTHEVAL_VERSION}"
AUDIT_INSTALL_COMMAND = "pip install 'data-product-forge[audit]'"

#: A fixed public value: the check's own draws are repeatable, and the seed says nothing
#: about the records.
MEMBERSHIP_SEED = 1_729_041

#: A table as the check reads it: column name to its values, ``None`` for a missing one.
Frame = Mapping[str, Sequence[Any]]


class MembershipUnavailable(Exception):
    """SynthEval cannot be imported, or is not the pinned release."""


class MembershipFailed(Exception):
    """SynthEval stopped inside the check. The message names the error's type only: SynthEval's
    own text can hold the size of a table."""


def _unavailable(reason: str) -> MembershipUnavailable:
    return MembershipUnavailable(
        f"the membership inference check needs {SYNTHEVAL_REQUIREMENT}, and {reason}. "
        f"Install it with: {AUDIT_INSTALL_COMMAND}"
    )


def require_installed() -> None:
    """Refuse, before any record is read, when the pinned SynthEval is not installed.

    It reads the installed version only and imports nothing.
    """
    from importlib import metadata

    try:
        installed = metadata.version("syntheval")
    except metadata.PackageNotFoundError:
        raise _unavailable("it is not installed") from None
    if installed != SYNTHEVAL_VERSION:
        raise _unavailable(f"{installed} is installed")


def _quietly(call: Callable[[], Any]) -> Any:
    """Run *call* with warnings off and its output dropped, and name a failure by its type.

    SynthEval warns with the sizes of the tables it compares, and a library error can quote
    them; neither may reach the terminal or a log.
    """
    import contextlib
    import io
    import warnings

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                return call()
    except Exception as error:  # noqa: BLE001 - its text may hold a count, so only its type
        raise MembershipFailed(
            f"the membership inference check stopped inside SynthEval ({type(error).__name__})"
        ) from None


def membership_macro_f1(
    training: Frame,
    synthetic: Frame,
    holdout: Frame,
    *,
    categorical: Sequence[str],
    numerical: Sequence[str],
) -> float:
    """SynthEval's "MIA macro F1" over the three tables, through :func:`_run_membership`."""
    return membership_figure(
        training, synthetic, holdout, categorical=categorical, numerical=numerical
    )[0]


def membership_figure(
    training: Frame,
    synthetic: Frame,
    holdout: Frame,
    *,
    categorical: Sequence[str],
    numerical: Sequence[str],
) -> Tuple[float, Optional[float]]:
    """The macro F1 and the standard error of SynthEval's repeats of it (``None`` without one).

    The seam is reached by module attribute so a test that replaces it is seen here. A seam
    that returns a bare figure states no spread.
    """
    import math

    from fluid_build.profiler.audit import membership as _self

    got = _self._run_membership(training, synthetic, holdout, list(categorical), list(numerical))
    figure, spread = (got, None) if not isinstance(got, tuple) else got
    figure = float(figure)
    if not (math.isfinite(figure) and 0.0 <= figure <= 1.0):
        raise MembershipFailed(
            "the membership inference check returned a figure that is not a share from 0 to 1"
        )
    usable = spread is not None and math.isfinite(float(spread)) and float(spread) >= 0.0
    return figure, (float(spread) if usable else None)


def _run_membership(
    training: Frame,
    synthetic: Frame,
    holdout: Frame,
    categorical: List[str],
    numerical: List[str],
) -> Tuple[float, float]:
    """Call ``MIAClassifier`` and return its macro F1 and the standard error of its repeats.

    The one place SynthEval is imported."""
    from importlib import metadata

    try:
        import numpy as np
        import pandas as pd
        from syntheval.metrics.privacy.metric_MIA_classification import MIAClassifier
    except ImportError as error:
        try:
            installed = metadata.version("syntheval")
        except metadata.PackageNotFoundError:
            raise _unavailable("it is not installed") from None
        raise _unavailable(
            f"{installed} is installed but cannot be imported ({type(error).__name__})"
        ) from None
    installed = metadata.version("syntheval")
    if installed != SYNTHEVAL_VERSION:
        raise _unavailable(f"{installed} is installed")

    columns = [*categorical, *numerical]

    def frame(table: Frame) -> Any:
        built = pd.DataFrame({name: list(table[name]) for name in columns}, columns=columns)
        for name in numerical:
            built[name] = built[name].astype(float)
        for name in categorical:
            built[name] = built[name].astype("object")
        return built

    def measure() -> Tuple[float, float]:
        np.random.seed(MEMBERSHIP_SEED)
        # Preprocessing is off: the tables are already one value per cell, and the metric
        # one-hot encodes the categorical columns of the three tables together.
        metric = MIAClassifier(
            frame(training),
            frame(synthetic),
            frame(holdout),
            cat_cols=list(categorical),
            num_cols=list(numerical),
            do_preprocessing=False,
            verbose=False,
            plot_figures=False,
        )
        results: Dict[str, Any] = metric.evaluate()
        return float(results["MIA macro F1"]), float(results["MIA macro F1 se"])

    return cast(Tuple[float, float], _quietly(measure))
