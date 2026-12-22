"""Bounded, whitelisted arithmetic/set verification; never Python eval."""
import ast
import re
from fractions import Fraction


def normalize(text):
    return (text.strip().replace(" ", "").replace("−", "-").replace("，", ",")
        .replace("≤", "<=").replace("≥", ">=").replace("≠", "!=")
        .replace("ℝ", "R").replace("实数集", "R").replace("正无穷", "+∞"))


def arithmetic(text):
    tree = ast.parse(text.replace("^", "**"), mode="eval")
    if len(list(ast.walk(tree))) > 64:
        raise ValueError("Expression too complex")

    def walk(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if abs(node.value) > 10**9:
                raise ValueError("Literal too large")
            return Fraction(str(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return walk(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        if isinstance(node, ast.BinOp):
            left, right = walk(node.left), walk(node.right)
            if isinstance(node.op, ast.Add): return left + right
            if isinstance(node.op, ast.Sub): return left - right
            if isinstance(node.op, ast.Mult): return left * right
            if isinstance(node.op, ast.Div): return left / right
            if isinstance(node.op, ast.Pow) and right.denominator == 1 and abs(right) <= 8:
                return left ** int(right)
        raise ValueError("Unsupported arithmetic")

    return walk(tree.body)


def endpoint(text):
    if text in ("-∞", "-inf"): return float("-inf")
    if text in ("+∞", "∞", "+inf", "inf"): return float("inf")
    return arithmetic(text)


def intervals(text):
    """Canonical finite unions of real intervals, supporting common school notation."""
    text = normalize(text)
    if len(text) > 500:
        raise ValueError("Answer too long")
    if "且" in text or "and" in text or "∩" in text:
        parts = re.split(r"且|and|∩", text)
        if len(parts) > 8: raise ValueError("Too many conditions")
        result = intervals(parts[0])
        for part in parts[1:]:
            intersections = []
            for a, b, lc, rc in result:
                for c, d, ll, rr in intervals(part):
                    lo, hi = max(a, c), min(b, d)
                    left = (lc if lo == a else True) and (ll if lo == c else True)
                    right = (rc if hi == b else True) and (rr if hi == d else True)
                    if lo < hi or lo == hi and left and right:
                        intersections.append((lo, hi, left, right))
            result = sorted(intersections)
        return result
    if text in ("R", "(-∞,+∞)"):
        return [(float("-inf"), float("inf"), False, False)]
    exclude = re.fullmatch(r"R\\\{([^{}]+)\}", text)
    if exclude:
        points = sorted({arithmetic(p) for p in exclude[1].split(",")})
        bounds = [float("-inf"), *points, float("inf")]
        return [(a, b, False, False) for a, b in zip(bounds, bounds[1:])]
    relation = re.fullmatch(r"x(<=|>=|!=|<|>|=)(.+)", text)
    if relation:
        op, value = relation[1], arithmetic(relation[2])
        if op == "!=":
            return [(float("-inf"), value, False, False), (value, float("inf"), False, False)]
        if op == "=": return [(value, value, True, True)]
        if op in ("<", "<="): return [(float("-inf"), value, False, op == "<=")]
        return [(value, float("inf"), op == ">=", False)]
    result = []
    for part in re.split(r"∪|U", text):
        match = re.fullmatch(r"([\[(])([^,]+),([^,]+)([\])])", part)
        if not match: raise ValueError("Unsupported set notation")
        lo, hi = endpoint(match[2]), endpoint(match[3])
        left, right = match[1] == "[", match[4] == "]"
        if lo > hi or (lo == hi and not (left and right)):
            raise ValueError("Empty/invalid interval")
        if (lo == float("-inf") and left) or (hi == float("inf") and right):
            raise ValueError("Infinity cannot be included")
        result.append((lo, hi, left, right))
    # Merge overlaps so equivalent unions compare equally.
    merged = []
    for lo, hi, lc, rc in sorted(result, key=lambda i: (i[0], not i[2])):
        if merged and (lo < merged[-1][1] or (lo == merged[-1][1] and (lc or merged[-1][3]))):
            a, b, c, d = merged.pop()
            merged.append((a, max(hi, b), c, (rc if hi > b else d if b > hi else rc or d)))
        else:
            merged.append((lo, hi, lc, rc))
    return merged


def equivalence(expression, reference):
    a, b = normalize(expression), normalize(reference)
    aliases = {"递增": "严格递增", "增函数": "严格递增", "递减": "严格递减",
               "减函数": "严格递减", "奇": "奇函数", "偶": "偶函数"}
    a, b = aliases.get(a, a), aliases.get(b, b)
    try:
        same = intervals(a) == intervals(b)
        return "correct" if same else "incorrect", "real_set"
    except (ValueError, SyntaxError, ZeroDivisionError, OverflowError):
        pass
    try:
        same = arithmetic(a) == arithmetic(b)
        return "correct" if same else "incorrect", "rational_arithmetic"
    except (ValueError, SyntaxError, ZeroDivisionError, OverflowError):
        pass
    # Text equality is insufficient to certify a proof or a worked solution.
    judgments = {"严格递增", "严格递减", "奇函数", "偶函数", "非奇非偶函数", "既奇又偶"}
    if a in judgments and b in judgments:
        return "correct" if a == b else "incorrect", "judgment"
    return "unknown", "unsupported"


def verify_math(operation, expression, reference=None, **_):
    if len(expression) > 1000 or len(reference or "") > 1000:
        raise ValueError("Input too long")
    verdict, normalized, method = "unknown", None, "unsupported"
    if operation == "equivalence" and reference is not None:
        verdict, method = equivalence(expression, reference)
    elif operation == "evaluate":
        try:
            normalized = str(arithmetic(normalize(expression)))
            verdict, method = "correct", "rational_arithmetic"
        except (ValueError, SyntaxError, ZeroDivisionError, OverflowError):
            pass
    return {"verdict": verdict, "normalized": normalized,
            "explanation": "已用确定性规则验证" if verdict != "unknown" else "当前解析器无法确定，需进一步审核",
            "method": method}
