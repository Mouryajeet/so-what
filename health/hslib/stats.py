"""Small, dependency-free statistics used by the intelligence engine."""
from __future__ import annotations

import math
import random
import statistics


def clean_pairs(xs, ys):
    return [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]


def ranks(v):
    order = sorted(range(len(v)), key=lambda i: v[i])
    r = [0.0] * len(v)
    i = 0
    while i < len(v):
        j = i
        while j + 1 < len(v) and v[order[j + 1]] == v[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            r[order[k]] = avg
        i = j + 1
    return r


def pearson(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sxx * syy)


def spearman(xs, ys):
    pairs = clean_pairs(xs, ys)
    if len(pairs) < 8:
        return None, None, len(pairs)
    x, y = zip(*pairs)
    rho = pearson(ranks(list(x)), ranks(list(y)))
    if rho is None:
        return None, None, len(pairs)
    n = len(pairs)
    # t-approximation for the p-value (adequate for n >= 10)
    if abs(rho) >= 1:
        return rho, 0.0, n
    t = rho * math.sqrt((n - 2) / (1 - rho ** 2))
    return rho, two_sided_t_p(t, n - 2), n


def two_sided_t_p(t, df):
    """Two-sided p-value for Student's t via the regularized incomplete beta function."""
    x = df / (df + t * t)
    return _betainc(df / 2, 0.5, x)


def _betainc(a, b, x):
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    lbeta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(math.log(x) * a + math.log(1 - x) * b + lbeta)
    if x < (a + 1) / (a + b + 2):
        return front * _cf(a, b, x) / a
    return 1 - front * _cf(b, a, 1 - x) / b


def _cf(a, b, x, iters=300, eps=3e-14, fpmin=1e-300):
    qab, qap, qam = a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1 / d
    h = d
    for m in range(1, iters + 1):
        m2 = 2 * m
        for aa in (m * (b - m) * x / ((qam + m2) * (a + m2)), -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1 + aa * d
            if abs(d) < fpmin:
                d = fpmin
            c = 1 + aa / c
            if abs(c) < fpmin:
                c = fpmin
            d = 1 / d
            de = d * c
            h *= de
        if abs(de - 1) < eps:
            break
    return h


def cohens_d(a, b):
    if len(a) < 2 or len(b) < 2:
        return None
    va, vb = statistics.variance(a), statistics.variance(b)
    pooled = math.sqrt(((len(a) - 1) * va + (len(b) - 1) * vb) / (len(a) + len(b) - 2))
    return None if pooled == 0 else (statistics.fmean(a) - statistics.fmean(b)) / pooled


def permutation_p(a, b, iters=3000, seed=7):
    """Two-sided permutation test on the difference in means (assumption-light)."""
    if len(a) < 2 or len(b) < 2:
        return None
    rng = random.Random(seed)
    obs = abs(statistics.fmean(a) - statistics.fmean(b))
    pooled = list(a) + list(b)
    na = len(a)
    hits = 0
    for _ in range(iters):
        rng.shuffle(pooled)
        if abs(statistics.fmean(pooled[:na]) - statistics.fmean(pooled[na:])) >= obs - 1e-12:
            hits += 1
    return (hits + 1) / (iters + 1)


def linear_slope(xs, ys):
    pairs = clean_pairs(xs, ys)
    if len(pairs) < 3:
        return None
    x, y = zip(*pairs)
    mx, my = statistics.fmean(x), statistics.fmean(y)
    sxx = sum((v - mx) ** 2 for v in x)
    return None if sxx == 0 else sum((a - mx) * (b - my) for a, b in zip(x, y)) / sxx


def confidence_label(p, n_small, effect_size):
    """Conservative evidence label for a personal (observational) pattern."""
    if p is None or effect_size is None:
        return "insufficient"
    es = abs(effect_size)
    if n_small >= 20 and p < 0.01 and es >= 0.4:
        return "high"
    if n_small >= 10 and p < 0.05 and es >= 0.25:
        return "moderate"
    if n_small >= 5 and p < 0.15:
        return "low"
    return "insufficient"
