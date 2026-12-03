"""A bounded, non-evaluating grammar for definition encodings, not a prover."""
from __future__ import annotations

import ast
import re

from src.verification.schemas import VerificationResult, VerificationStatus


def is_definition_assignment(claim) -> bool:
    """Only an explicitly named definition with a symbol/function on the left.

    `claim_type=definitional` alone is insufficient: algebraic identities use it
    too. Compound claims can contain consequences; those need separate proof.
    """
    kind = getattr(getattr(claim, 'claim_type', None), 'value', '')
    relation = getattr(getattr(claim, 'relation', None), 'value', '')
    if kind != 'definitional' or relation != '==':
        return False
    if not re.search(r'定义|:=|\bdefin(?:e[ds]?|ition)\b', claim.statement, re.I):
        return False
    return _is_named_target(claim.lhs)


def _is_named_target(expression: str) -> bool:
    try:
        lhs = ast.parse(expression, mode='eval').body
    except (SyntaxError, ValueError):
        return False
    return isinstance(lhs, ast.Name) or (isinstance(lhs, ast.Call)
        and isinstance(lhs.func, ast.Name) and not lhs.keywords
        and all(isinstance(arg, ast.Name) for arg in lhs.args))


def definition_repair_detail(claim) -> str:
    if not _is_named_target(claim.lhs):
        return "拆为单个命名对象的定义；或用 assertion + formal_spec 将定义约束列为前提，再证明复合等式"
    detail = f"核对 {claim.lhs} 的定义关系，声明右端函数、形参及取值域，保留依赖定义；附带性质另立命题。"
    if "|" in claim.rhs and "/" in claim.rhs:
        detail += "集合计数比例须说明采样集合、筛选条件及分母有限非空；无观测输入时仅登记定义，不报告数值。"
    return detail


def is_notation_definition(claim) -> bool:
    """Recognize bounded naming grammars, never a proved property.

    Keep this grammar narrow: unknown LaTeX, recursive definitions, undeclared
    symbols and compound left sides still require an encoding repair.
    """
    if _is_expectation_naming(claim) or _is_grouping_disclosure(claim):
        return True
    if (getattr(claim, 'statement_role', '') != 'definition' or claim.formal_spec
            or not is_definition_assignment(claim) or not re.fullmatch(r'[A-Za-z]\w*', claim.lhs)):
        return False
    rhs = claim.rhs
    indexed = list(re.finditer(r'\\(?:sum|prod)_\{\s*([A-Za-z]\w*)\s*\\in\s*([A-Za-z]\w*)\s*\}', rhs))
    if not indexed or rhs.count('{') != rhs.count('}') or re.search(r'[=<>≤≥]|\\(?:le|ge|neq)', rhs):
        return False
    commands = set(re.findall(r'\\([A-Za-z]+)', rhs))
    if not commands <= {'sum', 'prod', 'in', 'cdot', 'times'}:
        return False
    symbols = set(re.findall(r'[A-Za-z][A-Za-z0-9_]*', re.sub(r'\\[A-Za-z]+', '', rhs)))
    symbols = {symbol.rstrip('_') for symbol in symbols}
    declared = set(claim.variables)
    bound = {match.group(1) for match in indexed}
    return (claim.lhs in declared and claim.lhs not in symbols
            and symbols <= declared | bound
            and bool(re.fullmatch(r'[A-Za-z0-9_{}\\\s+*/().\-]+', rhs)))


def _is_grouping_disclosure(claim) -> bool:
    """Explicitly named axes/measurement labels, without a property assertion."""
    if (claim.statement_role != 'definition' or claim.claim_type.value != 'definitional'
            or claim.formal_spec or claim.lhs or claim.rhs or claim.expr or claim.effect_estimate):
        return False
    text = claim.statement.strip()
    if not re.match(r'(?:分组|分层|分类|统计|测量)口径定义|(?:符号|变量|分组轴|环节)命名', text):
        return False
    if not re.search(r'仅命名|仅作.{0,6}(?:定义|披露)|不含任何经验断言', text):
        return False
    return not re.search(r'因此|从而|证明|显著|必然|单调|恒[正负]|推出|导致|[<>≤≥]', text)


def _is_expectation_naming(claim) -> bool:
    """A prose expectation assignment is notation, not a claim about its value.

    No expression evaluation or automatic proof. Restrict the accepted tail to
    domain annotations and naming another mapping; consequences remain assertions.
    """
    if (getattr(claim, 'statement_role', '') != 'definition' or claim.formal_spec
            or claim.claim_type.value != 'definitional' or claim.lhs or claim.rhs or claim.expr):
        return False
    statement = claim.statement.strip()
    if re.search(r'因此|从而|蕴含|显著|增加|减少|证明|必然|成立|恒[正负]|递[增减]|单调', statement):
        return False
    symbol = r'[A-Za-z\u0370-\u03ff][A-Za-z0-9_\u0370-\u03ff]*'
    match = re.fullmatch(r'定义[：:]\s*[^。；;]*?(?:命名为|定义为|记为)[^。；;:=]*?'
        + rf'({symbol})\s*(?::=|≔)\s*E\[([A-Za-z0-9_\u0370-\u03ff() +*/.−\-]+)\]'
        + r'(?:（[^（）=<>≤≥]*）)?(?:[，,]\s*并命名[^。；;=<>≤≥]+)?[。.]?', statement)
    if not match:
        return False
    lhs, expression = match.groups()
    names = set(re.findall(symbol, expression))
    declared = {re.split(r'\(', value)[0] for value in claim.variables}
    return (lhs in declared and lhs not in names and names <= declared
            and expression.count('(') == expression.count(')'))


def check_definition(arguments: dict) -> VerificationResult:
    """Check declaration closure and function arity without eval/sympify.

    Supports scalar arithmetic and nested Iverson factors. Quantified sums,
    set builders, dimensions, domains and empirical validity remain separate.
    """
    def result(status, detail, certificate=''):
        return VerificationResult(tool='sympy', status=status, scope='step',
            detail=detail, certificate=certificate,
            values={'check_kind': 'definition_encoding', 'proves_claim': False})

    try:
        lhs_text, rhs_text = str(arguments.get('lhs', '')), str(arguments.get('rhs', ''))
        if not lhs_text.strip() or not rhs_text.strip() or len(lhs_text + rhs_text) > 4000:
            raise ValueError('定义两端必须非空且总长不超过 4000 字符')
        lhs = ast.parse(lhs_text, mode='eval').body
        if isinstance(lhs, ast.Name):
            defined = lhs.id
        elif (isinstance(lhs, ast.Call) and isinstance(lhs.func, ast.Name)
              and not lhs.keywords and all(isinstance(a, ast.Name) for a in lhs.args)):
            defined = lhs.func.id
            names = [arg.id for arg in lhs.args]
            if len(set(names)) != len(names):
                raise ValueError('定义的形参不能重复')
        else:
            raise ValueError('定义左端须为声明的符号或函数')
        rhs_text = rhs_text.translate(str.maketrans({'−': '-', '·': '*', '×': '*',
            '≥': '>=', '≤': '<=', '≠': '!=', '∧': ' and ', '∨': ' or '})).replace('^', '**')
        indicator = re.fullmatch(r'\s*1\[(.*)\]\s*', rhs_text, re.S)
        if indicator:
            rhs_text = indicator.group(1)
            rhs_text = re.sub(r'(?<![<>=!])=(?!=)', '==', rhs_text)
        else:
            rhs_text = re.sub(r'1\[([^\[\]]+)\]', lambda match:
                '1[' + re.sub(r'(?<![<>=!])=(?!=)', '==', match.group(1)) + ']', rhs_text)
        rhs = ast.parse(rhs_text.strip(), mode='eval').body
        allowed = (ast.Name, ast.Load, ast.Constant, ast.Call, ast.BinOp, ast.UnaryOp,
            ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.USub, ast.UAdd,
            ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
            ast.BoolOp, ast.And, ast.Or, ast.Not, ast.Subscript)
        declared = set()
        arities, scalar_names = {}, set()
        declarations = arguments.get('variables') or []
        if len(declarations) > 100:
            raise ValueError('符号声明超过 100 个')
        for declaration in declarations:
            node = ast.parse(str(declaration), mode='eval').body
            if isinstance(node, ast.Name):
                declared.add(node.id)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.args and not node.keywords
                  and all(isinstance(arg, ast.Name) for arg in node.args)):
                if node.func.id in arities and arities[node.func.id] != len(node.args):
                    raise ValueError('函数声明的参数个数不一致')
                declared.add(node.func.id)
                declared.update(arg.id for arg in node.args)
                arities[node.func.id] = len(node.args)
            else:
                raise ValueError('声明须为符号或函数签名')
        def predicate(node):
            return isinstance(node, ast.Compare) or (isinstance(node, ast.BoolOp)
                and all(predicate(value) for value in node.values)) or (
                isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) and predicate(node.operand))
        def visit(node, depth=0):
            if depth > 50 or not isinstance(node, allowed):
                raise ValueError(f'不支持的定义语法: {type(node).__name__}')
            if isinstance(node, ast.Subscript):
                if not (isinstance(node.value, ast.Constant) and type(node.value.value) is int
                        and node.value.value == 1 and predicate(node.slice)):
                    raise ValueError('仅支持 1[布尔条件] 指示函数，不支持任意索引')
                visit(node.slice, depth + 1)
                return
            if isinstance(node, ast.Name):
                if node.id not in declared:
                    raise ValueError(f'未声明符号: {node.id}')
                scalar_names.add(node.id)
            if isinstance(node, ast.Constant):
                if type(node.value) not in (int, float):
                    raise ValueError('只支持数值常量')
            if isinstance(node, ast.Call):
                if not isinstance(node.func, ast.Name) or node.keywords or not node.args:
                    raise ValueError('只支持已声明的、无关键字参数的函数调用')
                name = node.func.id
                if name not in declared:
                    raise ValueError(f'未声明函数: {name}')
                if name in arities and arities[name] != len(node.args):
                    raise ValueError(f'函数 {name} 的参数个数不一致')
                arities[name] = len(node.args)
                for arg in node.args:
                    visit(arg, depth + 1)
                return
            for child in ast.iter_child_nodes(node):
                visit(child, depth + 1)
        visit(lhs)
        visit(rhs)
        if set(arities) & scalar_names:
            raise ValueError('同一符号不能同时用作标量和函数')
        if any(isinstance(node, ast.Name) and node.id == defined for node in ast.walk(rhs)):
            raise ValueError('右端引用被定义对象，需单独给出递归/隐式定义的存在唯一性条件')
        if indicator and not predicate(rhs):
            raise ValueError('指示函数必须包含布尔条件')
        encoding = ast.unparse(rhs)
        if indicator:
            encoding = 'Indicator(' + encoding + ')'
        return result(VerificationStatus.passed,
            '定义编码检查通过：符号已声明、函数元数一致；仅核验编码，不验证量纲、适用性或附带推论。',
            ast.unparse(lhs) + ' := ' + encoding)
    except (SyntaxError, ValueError, TypeError, RecursionError) as error:
        return result(VerificationStatus.unsupported,
            f'定义编码未受理: {error}。请补齐符号声明，或拆出求和/集合/量词的可执行编码；不构成反例。')
