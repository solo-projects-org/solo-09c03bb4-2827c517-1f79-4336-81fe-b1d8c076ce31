"""督查核查：清单内两册抽中名单重合度的精确概率（超几何分布尾部）。

模型：同址清单共 n 户。在"两册各自独立、等概率、册内不放回抽样"的
原假设下，给定清单内供水册抽中 a 户、物业册抽中 b 户，两册各自抽中的
集合是清单 n 户中独立的均匀子集，共同抽中户数 K 服从超几何分布：

    P(K = j) = C(a, j) * C(n - a, b - j) / C(n, b)

告警概率为尾部 P(K >= k)，用 fractions.Fraction 精确表示（分数）。
"""
from __future__ import annotations

from fractions import Fraction
from math import comb


def overlap_tail_probability(n: int, a: int, b: int, k: int) -> Fraction:
    """清单 n 户中两册分别抽中 a、b 户时，共同抽中至少 k 户的概率。

    n >= 1，0 <= a, b <= n，0 <= k <= min(a, b)（k 为实际共同抽中户数，
    天然满足）。返回最简分数。
    """
    if not (n >= 1 and 0 <= a <= n and 0 <= b <= n):
        raise ValueError("非法参数：需 n >= 1 且 0 <= a, b <= n")
    numerator = 0
    denominator = comb(n, b)
    for j in range(max(k, 0), min(a, b) + 1):
        if 0 <= b - j <= n - a:  # 支撑集外的项为 0
            numerator += comb(a, j) * comb(n - a, b - j)
    return Fraction(numerator, denominator)


def probability_payload(prob: Fraction) -> dict:
    """分数 + 小数两种表示，便于人读与机器比较。"""
    return {
        "numerator": prob.numerator,
        "denominator": prob.denominator,
        "value": float(prob),
    }
