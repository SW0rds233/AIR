"""Translate declared values at one fixed subject into scalar solver symbols.

This does not add function evaluation or quantifiers to the arithmetic language.
Every call must be an explicitly declared value with the same symbolic argument
tuple; different points require a different, function-aware proof backend.
"""

from __future__ import annotations

import ast


class FixedPointUnsupported(ValueError):
    pass


def _tree(text: str) -> ast.Expression:
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise FixedPointUnsupported("固定主体表达式为空或超过长度限制")
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise FixedPointUnsupported("固定主体表达式无法安全解析") from exc
    if sum(1 for _ in ast.walk(tree)) > 1500:
        raise FixedPointUnsupported("固定主体表达式超过节点限制")
    return tree


def _signature(node: ast.AST) -> tuple[str, tuple[str, ...]]:
    if (not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name)
            or not node.args or node.keywords
            or any(not isinstance(arg, ast.Name) for arg in node.args)):
        raise FixedPointUnsupported("仅允许显式声明的 f(v) 固定主体值；不支持函数执行、嵌套或关键字参数")
    return node.func.id, tuple(arg.id for arg in node.args)


def scalarize_fixed_point(arguments: dict) -> tuple[dict, dict[str, str], tuple[str, ...]]:
    """Return a copy, original-to-scalar map and fixed labels, without eval.

    Scalar-only requests are left unchanged. The arithmetic adapter still checks
    its own AST whitelist after substitution, including rejecting residual Call.
    """
    variables = arguments.get("variables", {})
    if not isinstance(variables, dict) or len(variables) > 512:
        raise FixedPointUnsupported("变量声明必须为有界映射")
    declarations: dict[tuple[str, tuple[str, ...]], str] = {}
    plain: set[str] = set()
    points: set[tuple[str, ...]] = set()
    for original in variables:
        node = _tree(original).body
        if isinstance(node, ast.Name):
            plain.add(node.id)
            continue
        signature = _signature(node)
        if signature in declarations:
            raise FixedPointUnsupported("同一固定主体值存在重复声明")
        declarations[signature] = original
        points.add(signature[1])
    if not declarations:
        return arguments, {}, ()
    if len(points) != 1:
        raise FixedPointUnsupported("只支持单一固定主体；多主体函数关系需单独形式化")
    fixed = next(iter(points))
    function_names = {signature[0] for signature in declarations}
    if set(fixed) & (plain | function_names) or function_names & plain:
        raise FixedPointUnsupported("固定主体标签、函数名与标量变量不能混用")
    mapping: dict[str, str] = {}
    occupied = plain | set(fixed) | function_names
    # Do not capture an undeclared name that already occurs in the request.
    expression_values = [arguments.get("conclusion")] if "conclusion" in arguments else []
    for field in ("premises", "constraints"):
        values = arguments.get(field, [])
        if not isinstance(values, list) or len(values) > 512:
            raise FixedPointUnsupported("约束必须为有界表达式列表")
        expression_values.extend(values)
    for expression in expression_values:
        occupied.update(node.id for node in ast.walk(_tree(expression)) if isinstance(node, ast.Name))
    cursor = 0
    for original in declarations.values():
        while f"_fixed_value_{cursor}" in occupied:
            cursor += 1
        alias = f"_fixed_value_{cursor}"
        mapping[original] = alias
        occupied.add(alias)

    class Substitute(ast.NodeTransformer):
        def visit_Call(self, node):  # noqa: N802 - ast visitor API
            signature = _signature(node)
            if signature not in declarations:
                raise FixedPointUnsupported("出现未声明或非固定主体的函数值")
            alias = mapping[declarations[signature]]
            return ast.copy_location(ast.Name(id=alias, ctx=ast.Load()), node)

    def replace(expression):
        try:
            tree = Substitute().visit(_tree(expression))
            return ast.unparse(ast.fix_missing_locations(tree))
        except RecursionError as exc:
            raise FixedPointUnsupported("固定主体表达式嵌套过深") from exc

    normalized = dict(arguments)
    normalized["variables"] = {mapping.get(key, key): value for key, value in variables.items()}
    for field in ("premises", "constraints"):
        if field in arguments:
            if not isinstance(arguments[field], list) or len(arguments[field]) > 512:
                raise FixedPointUnsupported("约束必须为有界表达式列表")
            normalized[field] = [replace(value) for value in arguments[field]]
    if "conclusion" in arguments:
        normalized["conclusion"] = replace(arguments["conclusion"])
    return normalized, mapping, fixed


def restore_fixed_point_result(result, mapping: dict[str, str], fixed: tuple[str, ...]):
    if not mapping:
        return result
    reverse = {alias: original for original, alias in mapping.items()}
    result.counterexample = {reverse.get(key, key): value for key, value in result.counterexample.items()}
    result.values = {
        **result.values,
        "fixed_point_scalarization": mapping,
        "fixed_point_arguments": list(fixed),
        "semantic_scope": "declared values at one fixed subject; no function law or quantifier proved",
    }
    return result
