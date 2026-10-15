"""The gas fit's non-negative least-squares solver (deconvolve._nnls), pinned.

scipy is not a dependency, so this in-house Lawson-Hanson solver is what every
install (including the frozen exe) runs. The old fallback did a fixed 400
coordinate-descent sweeps and stopped wherever it was: a noise-free N2:CO 1:1 mix
came back 1.046/0.956 and the KKT optimality conditions failed on most random
library mixes. These tests pin exactness, optimality (KKT), scale invariance (the
weighted fit problems are far from unit scale for mbar intensities), the
degenerate corners and, on a dev box that happens to have scipy, agreement with
scipy.optimize.nnls. Qt-free."""
import numpy as np
import pytest

import ferrodac.analysis.deconvolve as dc


def _kkt_scaled_gradient(A, b, x):
    """g = A.T @ (A @ x - b), each component scaled by norm(A[:, j]) * norm(b) so
    the optimality check is dimensionless (zero columns / zero b scale by 1)."""
    g = A.T @ (A @ x - b)
    scale = np.linalg.norm(A, axis=0) * (np.linalg.norm(b) or 1.0)
    return g / np.where(scale > 0, scale, 1.0)


def test_recovers_exact_positive_solution():
    rng = np.random.default_rng(20261015)
    A = rng.random((30, 8))
    x_true = rng.uniform(0.5, 2.0, 8)
    b = A @ x_true
    assert dc._nnls(A, b) == pytest.approx(x_true, rel=1e-10)


def test_kkt_holds_on_random_problems():
    rng = np.random.default_rng(7)
    for trial in range(500):
        m = int(rng.integers(3, 40))
        n = int(rng.integers(1, 12))
        A = rng.random((m, n)) * (rng.random((m, n)) < 0.4)   # sparse, nonnegative
        b = rng.normal(size=m)                                # signed
        x = dc._nnls(A, b)
        assert x.shape == (n,)
        assert (x >= 0.0).all(), trial
        g = _kkt_scaled_gradient(A, b, x)
        assert (g >= -1e-9).all(), (trial, g)                 # no descent direction
        assert (np.abs(g[x > 0]) <= 1e-9).all(), (trial, g)   # stationary where free


def test_kkt_holds_on_library_mixes():
    # The real fit matrices: gas cracking patterns with shared, near-collinear
    # columns (N2/CO at m/z 28, the hydrocarbons, ...). The old fixed-sweep
    # coordinate descent stopped short of the optimum on these.
    from ferrodac.analysis.library import LIBRARY
    names = ["H2", "He", "CH4", "H2O", "NH3", "Ne", "N2", "CO", "NO", "O2", "Ar",
             "CO2", "NO2", "Methanol", "Ethanol", "Acetone", "IPA", "Hydrocarbons"]
    rng = np.random.default_rng(1)
    for trial in range(100):
        gases = [LIBRARY[n] for n in rng.choice(names, int(rng.integers(2, 9)),
                                                replace=False)]
        masses = sorted({m for g in gases for m in g.norm_pattern})
        A = np.array([[g.norm_pattern.get(m, 0.0) for g in gases] for m in masses])
        b = A @ (rng.uniform(0.0, 1.0, len(gases)) * (rng.random(len(gases)) < 0.8))
        x = dc._nnls(A, b)
        assert (x >= 0.0).all(), trial
        g = _kkt_scaled_gradient(A, b, x)
        assert (g >= -1e-9).all(), (trial, g)
        assert (np.abs(g[x > 0]) <= 1e-9).all(), (trial, g)


def test_step_back_restores_feasibility():
    # Pins the Lawson-Hanson step-back loop (the half that restores feasibility
    # when a passive-set subproblem goes negative): none of the seeded random,
    # library-mix or scipy problem sets above ever enter that loop, so a solver
    # that just clipped the subproblem solution at 0 would pass them all. Here
    # the shared column enters first, the two unit columns then drive its
    # coefficient negative, and one step-back drops it: the optimum is [1, 1, 0]
    # (clipping instead gives [6, 6, 0]).
    A = np.array([[1.0, 0.0, 1.0],
                  [0.0, 1.0, 1.0],
                  [0.0, 0.0, 0.1]])
    b = np.array([1.0, 1.0, -0.5])
    x = dc._nnls(A, b)
    assert x == pytest.approx([1.0, 1.0, 0.0], rel=1e-12)
    assert x[2] == 0.0
    g = _kkt_scaled_gradient(A, b, x)               # about [0, 0, 0.05] unscaled
    assert (g >= -1e-9).all(), g


@pytest.mark.parametrize("ca, cb", [
    # Large columns (the weighted gas fit's shape: inverse-noise weights make
    # the columns huge), A.T @ b scaled by 1e2: pins that the solution scales
    # exactly by cb / ca.
    (1e13, 1e-11),
    # Small columns, A.T @ b scaled by 1e-24: catches a solver with an absolute
    # tolerance, which sees no gradient above tol and returns all zeros.
    (1e-13, 1e-11),
    # Both scaled by 1e-10 (mbar-sized numbers), A.T @ b scaled by 1e-20: the
    # same absolute-tolerance failure.
    (1e-10, 1e-10),
])
def test_scale_invariance(ca, cb):
    # Scaling the columns by ca and b by cb must scale the solution by exactly
    # cb / ca; the column/b normalisation is what makes the tolerances relative.
    rng = np.random.default_rng(11)
    A = rng.random((20, 6))
    b = A @ np.array([1.0, 0.0, 2.0, 0.5, 0.0, 3.0]) + 0.05 * rng.normal(size=20)
    x1 = dc._nnls(A, b)
    assert np.abs(x1).max() > 0.0
    x2 = dc._nnls(A * ca, b * cb)
    np.testing.assert_allclose(x2 * (ca / cb), x1, rtol=1e-9,
                               atol=1e-9 * float(np.abs(x1).max()))


def test_degenerate_inputs():
    rng = np.random.default_rng(5)
    A = rng.random((6, 3))
    # b = 0 -> zeros
    assert (dc._nnls(A, np.zeros(6)) == 0.0).all()
    # empty problems -> zeros of the right length
    assert dc._nnls(np.zeros((0, 3)), np.zeros(0)).shape == (3,)
    assert (dc._nnls(np.zeros((0, 3)), np.zeros(0)) == 0.0).all()
    assert dc._nnls(np.zeros((4, 0)), np.ones(4)).shape == (0,)
    # an all-zero column stays exactly 0; the others are still recovered
    Az = A.copy()
    Az[:, 1] = 0.0
    x = dc._nnls(Az, Az @ np.array([1.5, 0.0, 2.5]))
    assert x[1] == 0.0
    assert x[[0, 2]] == pytest.approx([1.5, 2.5], rel=1e-10)
    # duplicate columns: the fit reaches the single-column optimum residual
    a = rng.random(8)
    b = 2.0 * a + 0.1 * rng.normal(size=8)
    x = dc._nnls(np.column_stack([a, a]), b)
    t = max(0.0, float(a @ b) / float(a @ a))
    assert (x >= 0.0).all()
    assert x.sum() == pytest.approx(t, rel=1e-10)
    assert np.linalg.norm(np.column_stack([a, a]) @ x - b) == \
        pytest.approx(np.linalg.norm(a * t - b), rel=1e-10)
    # m < n (underdetermined): an exact nonnegative fit exists and is found
    Aw = rng.random((3, 6))
    bw = Aw @ rng.uniform(0.0, 1.0, 6)
    xw = dc._nnls(Aw, bw)
    assert xw.shape == (6,) and (xw >= 0.0).all()
    assert np.linalg.norm(Aw @ xw - bw) <= 1e-10 * np.linalg.norm(bw)


def test_nonfinite_input_raises():
    A = np.ones((4, 2))
    A[1, 0] = np.nan
    with pytest.raises(dc.NNLSError):
        dc._nnls(A, np.ones(4))
    with pytest.raises(dc.NNLSError):
        dc._nnls(np.ones((4, 2)), np.array([1.0, np.inf, 0.0, 1.0]))


def test_matches_scipy_when_available():
    # Dev-box cross-check only: scipy is deliberately not a dependency (size), so
    # this skips in the shipped environment.
    scipy_optimize = pytest.importorskip("scipy.optimize")
    rng = np.random.default_rng(3)
    for trial in range(200):
        n = int(rng.integers(1, 10))
        m = int(rng.integers(n, 40))                 # full column rank: unique optimum
        A = rng.normal(size=(m, n))
        b = rng.normal(size=m)
        ours = dc._nnls(A, b)
        ref = scipy_optimize.nnls(A, b)[0]
        tol = 1e-9 * max(float(np.abs(ref).max()), 1e-300)
        np.testing.assert_allclose(ours, ref, rtol=0, atol=tol, err_msg=str(trial))
