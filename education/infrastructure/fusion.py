"""Exact reciprocal rank fusion with stable candidate-order ties."""
from collections import defaultdict
from fractions import Fraction


def weighted_rrf(bm25, dense, alpha=0.7):
    if not 0 <= alpha <= 1:
        raise ValueError(alpha)
    weight = Fraction(str(alpha))
    scores = defaultdict(Fraction)
    for order, share in ((bm25, 1-weight), (dense, weight)):
        if share:
            for position, i in enumerate(order, 1):
                scores[i] += share / (60 + position)
    return sorted(scores, key=lambda i: (-scores[i], i)), scores
