"""Safe AST-based expression evaluator for workflow graph edge conditions."""

import ast
import operator

_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


class AttrDict(dict):
    """Dict wrapper allowing attribute access for report paths in expressions."""

    def __getattr__(self, name):
        if name in self:
            return _wrap(self[name])
        raise AttributeError(name)


def _wrap(value):
    if isinstance(value, dict) and not isinstance(value, AttrDict):
        return AttrDict({k: _wrap(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_wrap(v) for v in value]
    return value


class ExprError(ValueError):
    pass


def eval_when(expr, env):
    """Evaluate a graph edge `when` expression safely against `env`."""
    if expr is None or expr == "always":
        return True
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as err:
        raise ExprError(f"invalid edge expression {expr!r}: {err}") from err
    wrapped = {k: _wrap(v) for k, v in env.items()}
    return bool(_eval_node(tree.body, wrapped))


def _eval_node(node, env):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in ("True", "False", "None"):
            return {"True": True, "False": False, "None": None}[node.id]
        if node.id not in env:
            raise ExprError(f"unknown identifier `{node.id}`")
        return env[node.id]
    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise ExprError(f"private attribute `{node.attr}` is forbidden")
        obj = _eval_node(node.value, env)
        if isinstance(obj, dict):
            if node.attr not in obj:
                raise ExprError(f"missing key `{node.attr}`")
            return _wrap(obj[node.attr])
        raise ExprError(f"cannot read `.{node.attr}` on {type(obj).__name__}")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not _eval_node(node.operand, env)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(_eval_node(v, env) for v in node.values)
        if isinstance(node.op, ast.Or):
            return any(_eval_node(v, env) for v in node.values)
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env)
        for op, right_node in zip(node.ops, node.comparators):
            fn = _OPS.get(type(op))
            if fn is None:
                raise ExprError(f"unsupported operator {type(op).__name__}")
            right = _eval_node(right_node, env)
            if not fn(left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in ("any", "all") or len(node.args) != 1 or node.keywords:
            raise ExprError("only `any(...)` and `all(...)` calls are allowed")
        fn = any if node.func.id == "any" else all
        return fn(_eval_gen(node.args[0], env))
    raise ExprError(f"unsupported expression node {type(node).__name__}")


def _eval_gen(node, env):
    if not isinstance(node, ast.GeneratorExp) or len(node.generators) != 1:
        raise ExprError("`any`/`all` requires a single-clause generator expression")
    comp = node.generators[0]
    if not isinstance(comp.target, ast.Name):
        raise ExprError("generator target must be a simple variable name")
    items = _eval_node(comp.iter, env)
    if not isinstance(items, (list, tuple)):
        raise ExprError("generator iterable must be a list")
    out = []
    for item in items:
        local = dict(env)
        local[comp.target.id] = _wrap(item)
        if all(_eval_node(cond, local) for cond in comp.ifs):
            out.append(_eval_node(node.elt, local))
    return out
