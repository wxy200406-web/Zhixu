"""Independent bounded certificates for affine denominator and square-root domains."""
import ast
import re
from fractions import Fraction

from education.business.math_verify import equivalence, normalize


def affine(expression):
    expression = re.sub(r"(?<=\d)x", "*x", expression)
    tree = ast.parse(expression, mode="eval")
    if len(list(ast.walk(tree))) > 32:
        raise ValueError("表达式过长")

    def walk(node):
        if isinstance(node, ast.Name) and node.id == "x":
            return Fraction(1), Fraction(0)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float) and abs(node.value) <= 10000:
            return Fraction(0), Fraction(str(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            a, b = walk(node.operand)
            sign = -1 if isinstance(node.op, ast.USub) else 1
            return sign*a, sign*b
        if isinstance(node, ast.BinOp):
            a, b = walk(node.left)
            c, d = walk(node.right)
            if isinstance(node.op, ast.Add): return a+c, b+d
            if isinstance(node.op, ast.Sub): return a-c, b-d
            if isinstance(node.op, ast.Mult) and not (a and c): return a*d+b*c, b*d
            if isinstance(node.op, ast.Div) and not c and d: return a/d, b/d
        raise ValueError("仅支持有界一次式")

    a, b = walk(tree.body)
    if not a or any(abs(v.numerator) > 10**9 or v.denominator > 10**9 for v in (a, b)):
        raise ValueError("一次式系数无效")
    return a, b


def domain_problem(question):
    question = normalize(question).replace("sqrt(", "√(")
    match = re.fullmatch(r"(?:求|设)?(?:函数)?(?:f\(x\)=)?(.+?)(?:的)?定义域[。?？]?", question)
    if not match:
        raise ValueError("题目不属于支持的定义域语法")
    expression = match[1]
    if expression.startswith("1/√(") and expression.endswith(")"):
        family, inner, op = "root_denominator", expression[4:-1], ">"
    elif expression.startswith("√(") and expression.endswith(")"):
        family, inner, op = "square_root", expression[2:-1], ">="
    elif expression.startswith("1/(") and expression.endswith(")"):
        family, inner, op = "affine_denominator", expression[3:-1], "!="
    else:
        raise ValueError("未支持的表达式，不能依赖模型自称正确")
    a, b = affine(inner)
    boundary = -b/a
    solved_op = {">": "<", ">=": "<="}.get(op, op) if a < 0 else op
    solved = f"x{solved_op}{boundary}"
    return family, inner, solved


def problem_key(question):
    try:
        family, _, solved = domain_problem(question)
        return family + ":" + solved
    except (ValueError, SyntaxError, ZeroDivisionError, OverflowError):
        return "text:" + normalize(question).rstrip("。?？")


def domain_certificate(candidate):
    if candidate.get("knowledge_ids") != ["K01"] or candidate.get("question_type") != "calculation":
        raise ValueError("知识标签或题型不匹配")
    if any(len(candidate.get(k, "")) > 1000 for k in ("question", "answer", "solution")):
        raise ValueError("候选过长")
    family, inner, solved = domain_problem(candidate["question"])
    if equivalence(candidate["answer"], solved)[0] != "correct":
        raise ValueError("答案与独立求解的约束不等价")
    if family == "affine_denominator":
        templates = {f"分母不能为0,所以{solved}", f"分母不能为0,所以{inner}!=0,解得{solved}",
            f"分母非零,{inner}!=0,所以{solved}"}
    elif family == "root_denominator":
        templates = {f"根式在分母,所以{inner}>0,解得{solved}",
            f"根号非负且分母非零,所以{inner}>0,解得{solved}"}
    else:
        templates = {f"被开方数必须非负,所以{inner}>=0,解得{solved}",
            f"被开方数非负,所以{inner}>=0,解得{solved}"}
    if normalize(candidate["solution"]).rstrip("。.") not in templates:
        raise ValueError("过程未符合可独立核验的约束与求解模板")
    return {"method": family, "answer": True, "process": True, "tags": True,
        "canonical_key": family + ":" + solved}
