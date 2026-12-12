from __future__ import annotations

"""Render the canonical manuscript IR using the same citation order as Markdown.

Narrative belongs to WritingAgent; this module handles escaping and layout only.
"""

import re
import unicodedata
from typing import Any

from src.publication.schemas import Block, Manuscript, RefKind, assign_render_numbers

__all__ = [
    "LATEX_POSTAMBLE",
    "LATEX_PREAMBLE",
    "escape_latex",
    "escape_math",
    "render_latex",
]

#: Unicode → LaTeX 映射 (只列**实际会被正文带进来**的字符)。
#: 原则: 数学符号进数学模式 (`$...$`), 这样既能排版也不再缺字形; 不放进数学模式的
#: 字符 (如中文标点) 一律不动。刻意**不**映射 `\\`、`{`、`}`、`$` —— 它们是命令结构,
#: 正文里的既有命令 (如 `\\textbf{}`) 必须原样保留。
#: 没有这张表时实测后果: 正文里的 `λ`/`≡`/`×`/`−`/`∈` 直接落到 ctexart 的拉丁字体上,
#: 日志报 `Missing character: There is no ∈ in font [lmroman12-regular]`, PDF 出现空洞。
_UNICODE_TO_LATEX: dict[str, str] = {
    # 运算与关系
    "×": r"$\times$", "÷": r"$\div$", "±": r"$\pm$", "∓": r"$\mp$",
    "≤": r"$\leq$", "≥": r"$\geq$", "≠": r"$\neq$", "≡": r"$\equiv$",
    "≈": r"$\approx$", "≃": r"$\simeq$", "∼": r"$\sim$", "∝": r"$\propto$",
    "·": r"$\cdot$", "−": r"$-$", "∞": r"$\infty$", "√": r"$\surd$",
    "∑": r"$\sum$", "∏": r"$\prod$", "∫": r"$\int$", "∂": r"$\partial$",
    # 集合与逻辑
    "∈": r"$\in$", "∉": r"$\notin$", "⊂": r"$\subset$", "⊆": r"$\subseteq$",
    "⊃": r"$\supset$", "⊇": r"$\supseteq$", "∪": r"$\cup$", "∩": r"$\cap$", "∅": r"$\emptyset$",
    "∀": r"$\forall$", "∃": r"$\exists$", "¬": r"$\neg$", "∧": r"$\wedge$",
    "∨": r"$\vee$", "⇒": r"$\Rightarrow$", "⇔": r"$\Leftrightarrow$",
    "→": r"$\to$", "←": r"$\leftarrow$", "↔": r"$\leftrightarrow$",
    # 常见希腊字母 (论文里最常出现的那些)
    "α": r"$\alpha$", "β": r"$\beta$", "γ": r"$\gamma$", "δ": r"$\delta$",
    "ε": r"$\epsilon$", "ζ": r"$\zeta$", "η": r"$\eta$", "θ": r"$\theta$",
    "κ": r"$\kappa$", "λ": r"$\lambda$", "μ": r"$\mu$", "ν": r"$\nu$",
    "ξ": r"$\xi$", "π": r"$\pi$", "ρ": r"$\rho$", "σ": r"$\sigma$",
    "τ": r"$\tau$", "φ": r"$\phi$", "χ": r"$\chi$", "ψ": r"$\psi$",
    "ω": r"$\omega$", "Γ": r"$\Gamma$", "Δ": r"$\Delta$", "Θ": r"$\Theta$",
    "Λ": r"$\Lambda$", "Ξ": r"$\Xi$", "Π": r"$\Pi$", "Σ": r"$\Sigma$",
    "Φ": r"$\Phi$", "Ψ": r"$\Psi$", "Ω": r"$\Omega$",
    # 数论/线性代数里常见、但 ctexart 拉丁字体同样没有字形的符号
    "ℓ": r"$\ell$", "ℝ": r"$\mathbb{R}$", "ℕ": r"$\mathbb{N}$",
    "ℤ": r"$\mathbb{Z}$", "ℚ": r"$\mathbb{Q}$", "ℂ": r"$\mathbb{C}$",
    "∥": r"$\parallel$", "⊥": r"$\perp$", "≅": r"$\cong$",
    "≪": r"$\ll$", "≫": r"$\gg$", "≺": r"$\prec$", "≻": r"$\succ$",
    "⟨": r"$\langle$", "⟩": r"$\rangle$", "⋯": r"$\cdots$",
    "∘": r"$\circ$", "⊗": r"$\otimes$", "⊕": r"$\oplus$", "⋆": r"$\star$",
    # 实测 (proj-muvx3j7ima1z): `↦`/`ᵀ`/`⌊`/`⌋` 同样缺字形
    "↦": r"$\mapsto$", "ᵀ": r"$^{\mathrm{T}}$", "⟹": r"$\Longrightarrow$",
    "⌊": r"$\lfloor$", "⌋": r"$\rfloor$", "⌈": r"$\lceil$", "⌉": r"$\rceil$",
    "≔": r"$:=$", "≢": r"$\not\equiv$",
    "′": r"$^{\prime}$", "″": r"$^{\prime\prime}$",
    # 上下标数字/字母: 模型常直接写 `10⁸`、`x₁`, 拉丁字体里同样没有这些字形
    "⁰": r"$^{0}$", "¹": r"$^{1}$", "²": r"$^{2}$", "³": r"$^{3}$",
    "⁴": r"$^{4}$", "⁵": r"$^{5}$", "⁶": r"$^{6}$", "⁷": r"$^{7}$",
    "⁸": r"$^{8}$", "⁹": r"$^{9}$", "ⁿ": r"$^{n}$",
    "₀": r"$_{0}$", "₁": r"$_{1}$", "₂": r"$_{2}$", "₃": r"$_{3}$",
    "₄": r"$_{4}$", "₅": r"$_{5}$", "₆": r"$_{6}$", "₇": r"$_{7}$",
    "₈": r"$_{8}$", "₉": r"$_{9}$",
}

#: 同一张表的**数学模式**版本: 去掉外层 `$`, 只保留命令本身。
#: 公式体 (`Block.math`) 已经处在 `equation` 里, 再插入 `$` 会破坏数学模式
#: (`$-$` 落在公式里 → `Missing $ inserted`)。`−` 这类映射到单字符的条目
#: 去掉 `$` 后正好是合法的数学符号。
_UNICODE_TO_LATEX_MATH: dict[str, str] = {
    char: latex.strip("$") for char, latex in _UNICODE_TO_LATEX.items()
}

# Enclosed list markers occur in quoted abstracts. Font fallback is incomplete
# even on CJK installations; use core TeX commands for both prose and math.
for _start, _count, _first, _style in (
    (0x2460,20,1,'circle'), (0x2474,20,1,'paren'), (0x2488,20,1,'period'),
    (0x2776,10,1,'circle'), (0x2780,10,1,'circle'), (0x278A,10,1,'circle'),
    (0x24B6,26,ord('A'),'letter'), (0x24D0,26,ord('a'),'letter'),
):
    for _index in range(_count):
        _value = chr(_first+_index) if _style=='letter' else str(_first+_index)
        _latex = ('(' + _value + ')' if _style=='paren' else _value+'.'
                  if _style=='period' else r'\textcircled{' + _value + '}')
        _UNICODE_TO_LATEX[chr(_start+_index)] = _latex
        _UNICODE_TO_LATEX_MATH[chr(_start+_index)] = r'\text{' + _latex + '}'
_UNICODE_TO_LATEX['⓪'] = r'\textcircled{0}'
_UNICODE_TO_LATEX_MATH['⓪'] = r'\text{\textcircled{0}}'

_STYLED_LETTER = re.compile(r"[\u2100-\u214f\U0001d400-\U0001d7ff]")


def _styled_letters(text: str, *, math_mode: bool) -> str:
    """Preserve mathematical alphabets, including letters encoded in Letterlike Symbols."""
    def replace(match: re.Match) -> str:
        char = match.group()
        if char in _UNICODE_TO_LATEX or not unicodedata.decomposition(char).startswith("<font>"):
            return char
        name = unicodedata.name(char).removeprefix("MATHEMATICAL ")
        base = unicodedata.normalize("NFKC", char)
        # The AMS blackboard and calligraphic alphabets have capitals only.
        if name.startswith("DOUBLE-STRUCK CAPITAL ") and re.fullmatch("[A-Z]", base):
            body = rf"\mathbb{{{base}}}"
        elif name.startswith("SCRIPT CAPITAL ") and re.fullmatch("[A-Z]", base):
            body = rf"\mathcal{{{base}}}"
        else:
            body = rf"\AIRmathglyph{{{ord(char):X}}}"
        return body if math_mode else f"${body}$"

    return _STYLED_LETTER.sub(replace, text)

_SCRIPT_RUNS = (
    ('⁰¹²³⁴⁵⁶⁷⁸⁹ⁿⁱ⁻⁺⁼⁽⁾', '0123456789ni-+=()', '^'),
    ('₀₁₂₃₄₅₆₇₈₉₋₊₌₍₎', '0123456789-+=()', '_'),
)


def _unicode_scripts(text: str, *, math_mode: bool) -> str:
    # Treat consecutive script glyphs as ONE exponent/index: ⁻¹ -> ^{-1}.
    for chars, plain, marker in _SCRIPT_RUNS:
        translation = str.maketrans(chars, plain)
        def replace(match):
            script = marker + '{' + match.group().translate(translation) + '}'
            return script if math_mode else '$' + script + '$'
        text = re.sub('[' + chars + ']+', replace, text)
    return text

#: 公式体里的全角标点: 数学模式下这些字形不存在 (日志里的
#: `Missing character: There is no ， in font ...`), 换成 ASCII 等价物并补一个间距。
_CJK_PUNCT_IN_MATH: dict[str, str] = {
    "，": r",\ ", "。": r".\ ", "；": r";\ ", "：": r":\ ",
    "、": r",\ ", "（": "(", "）": ")", "％": r"\%",
}

#: 正文里"底数^指数"的形状: `M^T`、`14^105`、`x^{-1}`、`2^{10}`、`Σ^{166}`。
#: 底数只吃单个 ASCII 字母/数字或单个希腊字母 —— 多字符底数按最后一个字符切分
#: (视觉结果相同: `14^{105}` 与 `1` + `4^{105}` 排版一致), 但不会误吞中文或命令。
_INLINE_POWER_RE = re.compile(
    r"([A-Za-z0-9\u0370-\u03ff])\^(\{[^{}]*\}|-?[A-Za-z0-9]+)")

#: 集合字面量作底数的形状: `{0,1}^667`、`{0,1}^n` (实测就是这一处 `^` 让整篇编译
#: 中断), 以及模型自己写好的 `\{0,1\}^667`。内容限死在数字/字母/逗号/空白/正负号
#: (含 U+2212 减号), 并用 lookbehind 排除 `\textbf{…}^2` 这类命令参数被误当成集合。
_INLINE_SET_POWER_RE = re.compile(
    r"(?<![A-Za-z_\\])((?:\\?\{)[0-9A-Za-z,;\s+\-\u2212]*(?:\\?\}))\^"
    r"(\{[^{}]*\}|-?[A-Za-z0-9]+)")

#: 正文里"单字母_下标"的形状: `c_i`、`I_667`、`d_H`、`H_{1j}`、`Σ_{t=0}`。
#: 转义成 `\_` 只是能编译 —— PDF 里显示的是**字面下划线**而不是真下标, 一篇满是
#: `c\_i`、`J\_667` 的论文读起来很糟。这里把它还原成行内数学。
#: 边界刻意收得很紧, 只吃**单个字母/数字**作底数, 且
#: - lookbehind 排除 `ab_c` / `existence_proof` 这类**多字母标识符** (否则蛇形命名会被
#:   当成下标, 变成 `existence_{proof}`);
#: - lookahead 排除 `a_bcde` 这类下标超过 3 个字符的形状 (保守放弃, 保持 `\_`);
#: - 只接受 1-3 个字母数字或一个花括号组作下标。
_INLINE_SUBSCRIPT_RE = re.compile(
    r"(?<![A-Za-z0-9\\])([A-Za-z0-9\u0370-\u03ff])_"
    r"(\{[^{}]*\}|[A-Za-z0-9]{1,3})(?![A-Za-z0-9_])")

#: 同时带下标与上标的形状: `Σ_{t=0}^{166}`、`x_{i}^{2}`。
#: 必须排在单独的上标/下标规则**之前**, 否则会被拆成两半 (`Σ_{t=0}` + 认不出的 `^{166}`)。
_INLINE_SUBSUP_RE = re.compile(
    r"(?<![A-Za-z0-9\\])([A-Za-z0-9\u0370-\u03ff])_"
    r"(\{[^{}]*\}|[A-Za-z0-9]{1,3})\^(\{[^{}]*\}|\([^()]*\)|-?[A-Za-z0-9]+)")

#: 通用中文论文前言 (ctexart + xelatex)。这里是**唯一**定义, 综述侧的 Markdown
#: 渲染器从本模块取用, 避免两处 preamble 漂移。
LATEX_PREAMBLE = r"""\documentclass[UTF8,a4paper,12pt]{ctexart}
\tracinglostchars=3
\usepackage[hmargin=1.2in,vmargin=1in]{geometry}
\usepackage{amsmath,amssymb}
% Preserve styled digits, lowercase blackboard letters and other Unicode alphabets.
% Load the math font only if a glyph needs it; respect the current script size.
\DeclareRobustCommand{\AIRmathglyph}[1]{\text{\IfFontExistsTF{XITSMath-Regular.otf}{\fontspec{XITSMath-Regular.otf}}{\fontspec{latinmodern-math.otf}}\symbol{"#1}}}
\usepackage{graphicx}
\usepackage{booktabs}
\usepackage{array}
\usepackage{tabularx}
\usepackage{longtable}
\usepackage{cite}
\usepackage{hyperref}
\hypersetup{colorlinks=true,linkcolor=blue,citecolor=blue,urlcolor=blue}
% 可自动换行的 X 列 (左对齐), 用于宽表格撑满 \textwidth 而不越界
\newcolumntype{L}{>{\raggedright\arraybackslash}X}
% 中英混排里 `(v,k,λ)=(211,15,1)` 这类不可断行的片段会把行挤出右边界
% (实测 Overfull \hbox 1.05pt)。emergencystretch 允许在实在找不到断点时多拉伸
% 一点间距, 这是 LaTeX 为此设计的机制; 不设时编译器会把这类溢出判为交付失败。
\emergencystretch=2em

\title{__TITLE__}
\author{AI Research Team}
\date{__DATE__}

\begin{document}
% ctexart defaults to chapter-name headers; long titles overflow at shipout.
% Keep full, naturally wrapped section titles in the body and page numbers below.
\pagestyle{plain}
\maketitle
"""

LATEX_POSTAMBLE = r"""
\end{document}
"""


def _escape_active(text: str, char: str) -> str:
    r"""把 `char` 转义成 `\char`, 但**跳过已经转义过的** `\char`。

    为什么必须跳过: 模型经常自己就在公式/正文里写 `\#`(基数)、`\%`、`\&`。无条件再转
    一次会得到 `\\#` —— `\\` 是换行, 后面的 `#` 就成了"宏参数字符"。实测
    (proj-muvx3j7ima1z): 公式里写 `\#\{i:s_i(k)=+1\}`, 二次转义后 xelatex 报
    ``! You can't use `macro parameter character #' in display math mode.``,
    编译在错误处停下, 30KB 的稿件只写出 **3 页** PDF。
    """
    return re.sub(r"(?<!\\)" + re.escape(char), lambda _match: "\\" + char, text)


#: 已知的 LaTeX 命令（渲染器自己产出的 + 模型常写的数学/文本命令）。
#: 用途只有一个：判断 `\leqz` 这种「控制词与字母粘连」该从哪里切开。
_KNOWN_TEX_COMMANDS: frozenset[str] = frozenset("""
leq geq neq approx equiv propto sim simeq cong asymp ll gg lll le ge
times cdot div pm mp ast star circ bullet oplus ominus otimes odot
frac dfrac tfrac cfrac sqrt sum prod coprod int iint iiint oint
lim log ln exp sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh
max min sup inf det dim ker deg gcd hom arg
alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa
lambda mu nu xi pi varpi rho varrho sigma varsigma tau upsilon phi varphi
chi psi omega Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega
infty partial nabla forall exists neg lnot land lor implies iff
in notin subset supset subseteq supseteq cup cap setminus emptyset varnothing
to mapsto rightarrow leftarrow leftrightarrow Rightarrow Leftarrow Leftrightarrow
longrightarrow longleftarrow uparrow downarrow
langle rangle lfloor rfloor lceil rceil lvert rvert lVert rVert
vert Vert mid parallel perp backslash
left right big Big bigg Bigg quad qquad hspace vspace hfill
mathrm mathbf mathit mathcal mathbb mathsf mathtt mathfrak
text textbf textit textrm textsf texttt textwidth textheight
textasciicircum textasciitilde textbackslash textbar textless textgreater
overline underline widehat widetilde vec bar hat tilde dot ddot
limits nolimits displaystyle textstyle scriptstyle
operatorname bmod pmod cdots ldots dots vdots ddots
tag notag nonumber label ref eqref cite item itemize enumerate description
begin end
leqq geqq neqq llap ggg
""".split())

# 仅对容易与单个变量粘连的关系符作保守修复。未知控制词可能是合法宏，
# 不能因为它有一个已知前缀就拆开（例如 \bigl、\caption、\multicolumn）。
_GLUED_RELATION_COMMANDS: frozenset[str] = frozenset({"leq", "geq", "ll", "gg"})

_CONTROL_WORD_RE = re.compile(r"\\([a-zA-Z]+)")
#: 文本模式下**合法**的命令；其余反斜杠命令一律按"数学命令"处理。
_TEXT_SAFE_COMMANDS: frozenset[str] = frozenset("""
text textbf textit textrm textsf texttt emph underline
textbackslash textasciicircum textasciitilde textbar textless textgreater
ldots dots copyright today LaTeX TeX label ref cite footnote url href
hspace vspace
""".split())
#: 数学片段的字符域（ASCII 数学记法；遇到中日韩文字即断开）。
_MATH_RUN_RE = re.compile(r"[A-Za-z0-9_^{}\\ \t+\-*/=<>.,()\[\]|:;'!?]+")
_TEXT_GROUP_START = re.compile(r"\\text\{")


def _wrap_math_runs(content: str) -> str:
    """把 `\\text{...}` 内容里含数学记法的片段包进 `$...$`。

    实测：`\\text{}` 处于文本模式，里面出现**任何**数学记法都报
    ``! Missing $ inserted.`` 并中断整篇编译：

    | 写法 | 结果 |
    |---|---|
    | `\\text{中文 \\delta x 中文}` | 失败 |
    | `\\text{中文 x_i 中文}` | 失败 |
    | `\\text{中文 \\delta_{gb} 中文}` | 失败 |
    | `\\text{中文 $x_i$ 中文}` | **通过** |

    含文本命令（`\\textbf` 等）的片段**不动** —— 把它们塞进数学模式反而会引入新错误；
    这类片段交给编译如实暴露，不在渲染期猜。
    """
    def _sub(match: "re.Match[str]") -> str:
        run = match.group(0)
        commands = re.findall(r"\\([a-zA-Z]+)", run)
        if any(cmd in _TEXT_SAFE_COMMANDS for cmd in commands):
            return run
        if not (re.search(r"[_^]", run)
                or any(cmd not in _TEXT_SAFE_COMMANDS for cmd in commands)):
            return run
        return f"${run}$"

    return _MATH_RUN_RE.sub(_sub, content or "")


def _fix_text_groups(body: str) -> str:
    """在数学体里逐个处理 `\\text{...}` 组，把其中的数学片段包起来。"""
    out: list[str] = []
    cursor = 0
    while True:
        match = _TEXT_GROUP_START.search(body, cursor)
        if not match:
            out.append(body[cursor:])
            break
        out.append(body[cursor:match.start()])
        depth, index = 1, match.end()
        while index < len(body) and depth:
            if body[index] == "\\" and index + 1 < len(body):
                index += 2
                continue
            if body[index] == "{":
                depth += 1
            elif body[index] == "}":
                depth -= 1
                if depth == 0:
                    break
            index += 1
        if index >= len(body):          # 花括号不配平: 原样保留, 交给编译暴露
            out.append(body[match.start():])
            break
        out.append("\\text{" + _wrap_math_runs(body[match.end():index]) + "}")
        cursor = index + 1
    return "".join(out)

#: 落在内部环境（`aligned` 等）里的 `\tag`：amsmath 报 `\tag not allowed here`。
_INNER_ENV_TAG_RE = re.compile(
    r"\\tag(\*?\{[^{}]*\})\s*(\\end\{(?:aligned|alignedat|gathered|split)\})")


def _hoist_inner_tags(body: str) -> str:
    r"""把落在 `aligned` 等**内部环境**里的 `\tag` 提到环境之外。

    amsmath 只允许在公式层用 `\tag`。实测 `transfer-eval2`：模型把编号写在公式末尾，
    而 `_display_math` 按 `;`/`\qquad` 拆行时会用 `aligned` 包住各行，编号就被卷进
    内部环境，报 ``! Package amsmath Error: \tag not allowed here.``（同一篇里 2 处）。
    """
    previous = None
    while previous != body:
        previous = body
        body = _INNER_ENV_TAG_RE.sub(lambda m: f"{m.group(2)}\\tag{m.group(1)}", body)
    return body



def _separate_glued_commands(body: str) -> str:
    r"""`\leqz` → `\leq z`：控制词后紧跟字母时补一个空格。

    TeX 的控制词由**非字母**结束。模型常把关系符与下一个变量直接连写，实测
    `transfer-eval2` 的稿件里 `$0\leqz\leqL$`、`\leqRH`、`\geqN`、`\lld` 等共 **10 处**：
    TeX 把 `\leqz` 当成一个未定义的控制词，报 ``! Undefined control sequence.``。
    xelatex 带 `-halt-on-error` 只报第一个，但**整篇编译失败、没有 PDF** ——
    与 `\tag` 冲突同属"模型自撰 LaTeX 构造未被规范化"这一族。

    只修复关系符后粘连 1–2 个变量字母的高置信形态。其他未知宏保留原文，
    交给编译如实暴露，避免把合法宏 `\bigl` 或 `\includegraphics` 改坏。
    """
    def _fix(match: "re.Match[str]") -> str:
        word = match.group(1)
        if word in _KNOWN_TEX_COMMANDS:
            return match.group(0)
        for cut in range(len(word) - 1, 1, -1):
            if word[:cut] in _GLUED_RELATION_COMMANDS and len(word) - cut <= 2:
                return f"\\{word[:cut]} {word[cut:]}"
        return match.group(0)

    return _CONTROL_WORD_RE.sub(_fix, body or "")


def _math_body(chunk: str) -> str:
    r"""把片段里的 Unicode 数学符号换成**数学模式命令**形式 (`λ`→`\lambda`)。

    行内数学片段是自己造出来的, 而生成时 Unicode 还没被替换 (转换要排在它前面, 否则
    形状会被切碎)。不在片段内部再转一次, `{+1,−1}^{668}` 的 `−`(U+2212) 就会带着
    Unicode 落进数学模式, 日志报 `Missing character: There is no − in font cmmi12`。
    """
    from src.publication.math_content import normalize_scripts
    chunk = normalize_scripts(_normalize_unicode_math(chunk))
    return _separate_glued_commands(chunk)


def _inline_math(value: str) -> str:
    """Permit line breaks at formula separators, never inside TeX text groups."""
    body = escape_math(value)
    out, depth = [], 0
    for index, char in enumerate(body):
        escaped = index > 0 and body[index - 1] == '\\'
        if not escaped:
            depth += (char == '{') - (char == '}')
        out.append(char)
        if depth == 0 and char in ',=' and not escaped:
            out.append(r'\allowbreak{}')
    return ''.join(out)


def _normalize_unicode_math(text: str) -> str:
    """One normalization path, including indices and explicit math delimiters."""
    text = _styled_letters(_unicode_scripts(text, math_mode=True), math_mode=True)
    def replace(match):
        latex = _UNICODE_TO_LATEX_MATH[match.group()]
        # A following variable must not become part of a control word: ∈K -> \in K.
        if re.search(r"\\[A-Za-z]+$", latex) and re.match(r"[A-Za-z]", text[match.end():]):
            latex += " "
        return latex
    return re.sub("[" + re.escape("".join(_UNICODE_TO_LATEX_MATH)) + "]", replace, text)


def _protect_bare_commands(text: str, protect) -> str:
    r"""Lex bare math before subscript/Unicode escaping can split its structure.

    Explicit math is already replaced by placeholders. Balanced groups belong to
    the command, but a closing text group, punctuation or prose ends the span.
    Unknown control words are printed literally instead of executed by TeX.
    """
    math_commands = _KNOWN_TEX_COMMANDS - _TEXT_SAFE_COMMANDS - {
        'begin', 'end', 'item', 'itemize', 'enumerate', 'description',
        'tag', 'notag', 'nonumber', 'textwidth', 'textheight',
    }
    out, cursor = [], 0
    while cursor < len(text):
        match = _CONTROL_WORD_RE.match(text, cursor)
        if not match:
            out.append(text[cursor])
            cursor += 1
            continue
        command = match.group(1)
        if command in _TEXT_SAFE_COMMANDS:
            out.append(match.group())
            cursor = match.end()
            continue
        if command not in math_commands:
            out.append(r'\textbackslash{}' + command)
            cursor = match.end()
            continue
        end, stack = cursor, []
        while end < len(text):
            char = text[end]
            token = _CONTROL_WORD_RE.match(text, end)
            if token:
                if token.group(1) not in math_commands | {'text', 'textrm', 'textbf'}:
                    break
                # A new text-formatting command outside a math group is prose.
                if token.group(1) in _TEXT_SAFE_COMMANDS and not stack:
                    break
                end = token.end()
                continue
            if char in '{([':
                stack.append(char)
            elif char in '})]':
                if not stack or stack[-1] != {'}': '{', ')': '(', ']': '['}[char]:
                    break
                stack.pop()
            elif char == '\\' and end + 1 < len(text) and text[end + 1] in '{} ,;!':
                end += 2
                continue
            elif not stack:
                word = re.match(r'[A-Za-z]+', text[end:])
                if word:
                    # Keep English prose out of math; identifiers in arguments
                    # and subscripts are unrestricted inside balanced groups.
                    if len(word.group()) > 3 or word.group().lower() in {
                        'is', 'are', 'the', 'and', 'or', 'of', 'to', 'in',
                        'for', 'was', 'be', 'as', 'by', 'on', 'not',
                    }:
                        break
                    end += len(word.group())
                    continue
                if not re.match(r'[0-9_\^\s+*/=<>!−×±≤≥≠\-\u0370-\u03ff]', char) or char in '\r\n':
                    break
            end += 1
        raw = text[cursor:end].rstrip()
        # Never repair an incomplete group by inventing its missing contents.
        if stack or not raw:
            out.append(r'\textbackslash{}' + command)
            cursor = match.end()
            continue
        out.append(protect('$' + escape_math(raw) + '$'))
        cursor += len(raw)
    return ''.join(out)


_TABLE_SYMBOLS = re.compile(
    r'(?:^|(?<=[\s\u4e00-\u9fff，；：（、(]))'
    r'[A-Za-z]+(?:[,/][A-Za-z]+){2,}'
    r'(?=$|[\s\u4e00-\u9fff，；：）。、).])'
)


def escape_latex(text: str, *, table_cell: bool = False) -> str:
    """转义普通文本里的 LaTeX 特殊字符 (**保持**数学公式与已有命令)。

    只转义 `_ & % #`: `\\` 与 `{}` 是命令结构, 转义它们会破坏 `\\textbf{}`;
    `$...$` 内部是数学, 不转义 (否则 `x_i` 会被写成 `x\\_i`)。

    **另加两类必须处理的字符** (离线交付实测: 生成的正文里带 `2^1 × 7`、`λ`、`∈`,
    于是 xelatex 报 `! Missing $ inserted.` → **一页都写不出来, 没有 PDF**):

    - `^` 与 `~`: 在文本模式下是活动字符。`X^Y` 先尽量转成行内数学 `$X^{Y}$`
      (论文里的 `M^T`、`{0,1}^667` 都是这个形状), 剩余无法识别的 `^` 退化为
      `\\textasciicircum{}` —— 只是难看, 但**不会**再让整篇编译失败;
    - `X_y` 形状的**下标**同样还原成 `$X_{y}$`; 认不出来的 `_` 仍然转义成 `\\_`
      (标识符/文件名/DOI 里的下划线必须原样保留);
    - 常见 Unicode 数学/希腊字符: ctexart 的拉丁字体里没有这些字形, 映射到数学模式
      后既不再缺字, 语义也不变。

    这里是**唯一**的转义入口; 公式体走 `escape_math`, 两者共用同一张字符表。
    """
    math_blocks: list[str] = []

    def _protect(match: "re.Match[str]") -> str:
        # 模型自撰的行内公式同样要规范化: `$0\leqz\leqL$` 里的 `\leqz` 会让整篇
        # 编译报 `! Undefined control sequence.`（见 `_separate_glued_commands`）；
        # `\text{...}` 里的数学记法同理会报 `! Missing $ inserted.`
        math_blocks.append("$" + _inline_math(match.group(0)[1:-1]) + "$")
        return f"\x00MATH{len(math_blocks) - 1}\x00"

    # 正文块也可能包含展示公式；先保护整块，避免把其中的命令当成普通文本转义。
    def _protect_display(match: "re.Match[str]") -> str:
        math_blocks.append(r"\[" + _display_math(match.group(1)) + r"\]")
        return f"\x00MATH{len(math_blocks) - 1}\x00"

    def _protect_inline_delimited(match: "re.Match[str]") -> str:
        math_blocks.append(r"\(" + _inline_math(match.group(1)) + r"\)")
        return f"\x00MATH{len(math_blocks) - 1}\x00"

    text = re.sub(r"\$\$(.*?)\$\$", _protect_display, text or "", flags=re.DOTALL)
    text = re.sub(r"\\\[(.*?)\\\]", _protect_display, text, flags=re.DOTALL)
    text = re.sub(r"\\\((.*?)\\\)", _protect_inline_delimited, text, flags=re.DOTALL)
    # Bare display environments can arrive in prose after a writer patch. Protect
    # the whole environment before inline commands/subscripts are auto-wrapped.
    from src.publication.math_content import MATH_ENVIRONMENT, normalize_environment
    def _protect_environment(match):
        math_blocks.append(r'\begin{equation}' + _display_math(normalize_environment(match.group(0)))
                           + r'\end{equation}')
        return f"\x00MATH{len(math_blocks) - 1}\x00"
    # Whichever starts first owns its contents: inline $...cases...$ must not
    # acquire a nested display, and a bare aligned must not be split by inner $.
    math_tokens = re.compile(MATH_ENVIRONMENT.pattern + r"|(?<!\\)\$(?!\$)(?:\\.|[^$\\])*(?<!\\)\$", re.S)
    text = math_tokens.sub(lambda match: _protect_environment(match) if match.group('env') else _protect(match), text)
    def _store_math(value: str) -> str:
        math_blocks.append(value)
        return f"\x00MATH{len(math_blocks) - 1}\x00"

    text = _protect_bare_commands(text, _store_math)
    # Keep a relational expression together instead of emitting '$-$' per symbol.
    plain_math = re.compile(r"[A-Za-z0-9\u0370-\u03ff\u2100-\u214f\U0001d400-\U0001d7ff"
                            r"_{}()\[\].,=+*/^<>!−×±≤≥≠⊂⊆⊃⊇∈∉ᵀ′″⁰¹²³⁴⁵⁶⁷⁸⁹ⁿⁱ⁻⁺⁼⁽⁾₀₁₂₃₄₅₆₇₈₉₋₊₌₍₎]+")

    def _protect_expression(match: re.Match) -> str:
        value = match.group(0)
        stack = []
        for char in value:
            if char in "{([":
                stack.append(char)
            elif char in "})]":
                if not stack or stack.pop() != {"}": "{", ")": "(", "]": "["}[char]:
                    return value
        if stack or re.search(r"[A-Za-z]{4,}_", value) or re.match(r"[A-Za-z]{4,}=", value):
            return value
        if (re.search(r"[=<>≤≥≠⊂⊆⊃⊇∈∉]", value)
                and re.search(r"[_^\u0370-\u03ff−×±≤≥≠ᵀ′″]", value)):
            math_blocks.append("$" + _inline_math(value) + "$")
            return f"\x00MATH{len(math_blocks) - 1}\x00"
        return value

    text = plain_math.sub(_protect_expression, text)
    # `_` **先不转义**: 下面的下标还原要能看到原始的 `X_y`, 写成 `X\_y` 就认不出来了
    for ch in ("&", "%", "#", "$"):
        text = _escape_active(text, ch)
    # 文本模式下的活动字符。先把可识别的上标/下标转成行内数学并**摘出来**, 否则下面
    # 的兜底替换会把刚生成的 `^{...}`/`_{...}` 一起改掉 (实测产出
    # `$M\textasciicircum{}{T}$`, 并在数学模式里报 "Command \textasciicircum invalid
    # in math mode")。
    # 顺序要求: 这一步必须**早于** Unicode 映射。实测 (proj-muvx3j7ima1z)
    # `{+1,−1}^668` 里的 `−` 会先被映射成 `$-$`, `Σ_{t=0}^{166}` 的 `Σ` 先变成
    # `$\Sigma$` —— 两者都会把待识别的形状切碎, 于是 `^` 只能退化成脱字符。
    inline: list[str] = []

    def _snippet(latex: str) -> str:
        inline.append(latex)
        return f"\x00POW{len(inline) - 1}\x00"

    def _exponent(raw: str) -> str:
        # 已经带花括号的指数不要再套一层 (`y^{10}` 不该变成 `y^{{10}}`);
        # 花括号里的内容同样要过 `_math_body` (`^{668×668}` → `^{668\times668}`)
        body = _math_body(raw.strip("{}")) if raw.startswith("{") else _math_body(raw)
        return "{" + body + "}"

    def _inline_power(match: "re.Match[str]") -> str:
        return _snippet(f"${_math_body(match.group(1))}^{_exponent(match.group(2))}$")

    def _inline_set_power(match: "re.Match[str]") -> str:
        # 集合的花括号在数学模式里会被吃掉, 必须写成 `\{…\}`;
        # 模型自己写好的 `\{…\}` 与裸 `{…}` 归一到同一种写法。
        base = re.sub(r"[\\{}]", "", match.group(1)).strip()
        return _snippet(rf"$\{{{_math_body(base)}\}}^{_exponent(match.group(2))}$")

    def _inline_subscript(match: "re.Match[str]") -> str:
        base = _math_body(match.group(1))
        return _snippet(f"${base}_{{{_math_body(match.group(2).strip('{}'))}}}$")

    def _inline_subsup(match: "re.Match[str]") -> str:
        base = _math_body(match.group(1))
        return _snippet(f"${base}_{{{_math_body(match.group(2).strip('{}'))}}}"
                        f"^{_exponent(match.group(3))}$")

    text = _INLINE_SET_POWER_RE.sub(_inline_set_power, text)
    text = _INLINE_SUBSUP_RE.sub(_inline_subsup, text)
    text = _INLINE_POWER_RE.sub(_inline_power, text)
    text = _INLINE_SUBSCRIPT_RE.sub(_inline_subscript, text)
    # 剩下的 `^`/`~` 不能再留给 LaTeX: 文本模式下的 `^` 会让整篇编译中断。
    text = text.replace("^", r"\textasciicircum{}").replace("~", r"\textasciitilde{}")
    # 没被还原成下标的 `_` 仍然必须转义 (标识符/路径/DOI 里的下划线)
    text = _escape_active(text, "_")
    # Unicode → LaTeX: 数学符号与希腊字母进数学模式 (字体里没有这些字形)。
    # 放在最后: 它新造的 `$...$` (例如 `ᵀ`→`$^{\mathrm{T}}$`) 含 `^`, 而上面所有会
    # 改写 `^`/`_` 的步骤都已经过去了, 因此不会再被打到。
    text = _unicode_scripts(text, math_mode=False)
    text = _styled_letters(text, math_mode=False)
    for char, latex in _UNICODE_TO_LATEX.items():
        if char in text:
            text = text.replace(char, latex)
    if table_cell:
        # A p-column cannot hyphenate symbol lists such as C/L/B/A/K/P/m/q.
        # Only break standalone text lists while math is still protected.
        text = _TABLE_SYMBOLS.sub(
            lambda m: re.sub(r'[,/]', lambda sep: sep[0] + r'\allowbreak{}', m[0]), text)
    for index, snippet in enumerate(inline):
        text = text.replace(f"\x00POW{index}\x00", snippet)
    for index, block in enumerate(math_blocks):
        text = text.replace(f"\x00MATH{index}\x00", block)
    return text


def escape_math(text: str) -> str:
    """转义**公式体** (`Block.math`, 会原样放进 `equation` 环境)。

    与 `escape_latex` 的区别: 这里已经在数学模式里, 因此

    - Unicode 符号用**不带 `$`** 的命令形式 (`λ`→`\\lambda`, `×`→`\\times`);
    - `^`/`_` 是合法语法, 不动;
    - 全角标点在数学模式里没有字形, 换成 ASCII 等价物。

    不做这一步的后果实测: 公式里带 `λ`/`，`/`−` 时日志报
    `Missing character: There is no λ in font cmmi12`, 公式出现空洞。
    """
    from src.publication.math_content import normalize_scripts
    body = normalize_scripts(_normalize_unicode_math(text or ""))
    for char, latex in _CJK_PUNCT_IN_MATH.items():
        if char in body:
            body = body.replace(char, latex)
    # `%` 是注释符, `#` 是宏参数符, 在公式里都必须转义 —— 但**已经转义过的不能再转**
    # (见 `_escape_active`: `\#` 二次转义成 `\\#` 会让 display math 直接报错)
    body = _escape_active(_escape_active(body, "%"), "#")
    # `_fix_text_groups` 放在最后: Unicode 映射会把 `δ` 变成数学命令 `\delta`,
    # 若它落在 `\text{...}` 里就成了"文本模式下的数学记法"→ `! Missing $ inserted.`
    return _separate_glued_commands(_fix_text_groups(body))


#: 单行展示公式的安全宽度（字符数）：超过它就必须断行或按行宽缩放。
_MATH_ROW_LIMIT = 100


def _display_math(value: str) -> str:
    """Split long top-level formula groups; never split an existing TeX environment."""
    from src.publication.math_content import normalize_environment
    body = escape_math(normalize_environment(value))
    aligned = re.fullmatch(r'\\begin\{aligned\}(.*?)\\end\{aligned\}', body, re.S)
    if aligned and not re.search(r'\\(?:begin|end)\{', aligned.group(1)):
        parts = re.split(r'(\\\\\*?(?:\[[^\]]*\])?)', aligned.group(1))
        for index in range(0, len(parts), 2):
            row = parts[index].strip()
            # Only the usual lhs &= rhs layout; multi-column alignments and
            # nested environments retain their own column/row semantics.
            if row.count('&') == 1:
                wrapped = _wrap_math_row(row)
                parts[index] = wrapped[0] + ''.join(r' \\ &' + line for line in wrapped[1:])
        body = r'\begin{aligned}' + ''.join(parts) + r'\end{aligned}'
    # Pure text-label sets need real row breaks: allowbreak is ineffective in
    # an aligned math cell. Keep each text command and the set semantics intact.
    def wrap_labels(match):
        labels = re.findall(r"\\text\{[^{}]*\}", match.group(1))
        if len(labels) <= 3 or not re.search(r"[\u4e00-\u9fff]", match.group(1)):
            return match.group(0)
        rows = [r",\ ".join(labels[i:i + 2]) for i in range(0, len(labels), 2)]
        return r"\left\{\begin{gathered}" + r",\\ ".join(rows) + r"\end{gathered}\right\}"
    body = re.sub(r"\\\{((?:\\text\{[^{}]*\}(?:\s|,|\\[ ,;!])*)+)\\\}", wrap_labels, body)
    def wrap_indicator(match):
        conditions = match.group(2)
        if len(conditions) < 120:
            return match.group(0)
        rows, start, depth = [], 0, 0
        for index, char in enumerate(conditions):
            if index and conditions[index-1] == '\\':
                continue
            if char in '{([':
                depth += 1
            elif char in '})]':
                depth -= 1
            elif char == ',' and depth == 0:
                rows.append(conditions[start:index].strip())
                start = index + 1
            if depth < 0:
                return match.group(0)
        if depth or not rows:
            return match.group(0)
        rows.append(conditions[start:].strip())
        return match.group(1) + r'\begin{gathered}' + r',\\ '.join(rows) + r'\end{gathered}\right]'
    body = re.sub(r'(\\(?:mathbf|mathbb)\{1\}(?:\\!)?\\left\[)(.*?)\\right\]',
                  wrap_indicator, body, flags=re.S)
    if re.search(r"\\(?:begin|end)\{", body):
        # 模型自己写了环境（如 `\begin{aligned}…\tag{3.1}\end{aligned}`）: 不拆行,
        # 但编号若落在内部环境里必须提出来（amsmath: `\tag not allowed here`）
        return _hoist_inner_tags(body)
    rows: list[str] = []
    start, depth = 0, 0
    index = 0
    while index < len(body):
        char = body[index]
        if char in "{([" and (index == 0 or body[index - 1] != "\\"):
            depth += 1
        elif char in "})]" and (index == 0 or body[index - 1] != "\\"):
            depth = max(0, depth - 1)
        elif depth == 0 and body.startswith(r"\\", index):
            # A bare row separator is not a multiline environment. equation
            # ignores it; consume its optional spacing and build aligned below.
            if body[start:index].strip():
                rows.append(body[start:index].strip())
            separator = re.match(r"\\\\\*?(?:\s*\[[^\]]*\])?", body[index:])
            index += separator.end()
            start = index
            continue
        elif char == ";" and depth == 0:
            if body[start:index].strip():
                rows.append(body[start:index].strip())
            start = index + 1
        elif depth == 0 and len(body) > 110 and body.startswith(r"\qquad", index):
            if body[start:index].strip():
                rows.append(body[start:index].strip())
            index += len(r"\qquad")
            start = index
            continue
        index += 1
    if body[start:].strip():
        rows.append(body[start:].strip())
    rows = [part for row in rows for part in _wrap_math_row(row)]
    if max((len(row) for row in rows), default=0) > _MATH_ROW_LIMIT:
        # 断点窗口内没有可用位置时（实测一条 222 字符的 τ_max 公式只在 113/132
        # 处有 `\quad`/`=`），不要原样输出一条必然溢出的一行：按行宽缩放。
        return _scaled_display(body)
    if len(rows) > 1:
        # 用 aligned 包住各行时, 模型写在公式末尾的 `\tag` 会被卷进内部环境 ——
        # 先摘出来, 拼到 `\end{aligned}` 之后（编号属于公式层, 不属于内部环境）
        tags = [tag for row in rows for tag in _TAG_RE.findall(row)]
        if tags:
            rows = [_TAG_RE.sub("", row).strip() for row in rows]
        return (r"\begin{aligned}" + r" \\ ".join("&" + row for row in rows)
                + r"\end{aligned}" + "".join(tags))
    return _hoist_inner_tags(body)


def _wrap_math_row(row: str, limit: int = _MATH_ROW_LIMIT) -> list[str]:
    """Break a long equation at operators outside TeX groups."""
    if len(row) <= limit:
        return [row]
    breaks: list[int] = []
    depth = 0
    index = 0
    while index < len(row):
        char = row[index]
        if char in "{([" and (index == 0 or row[index - 1] != "\\"):
            depth += 1
        elif char in "})]" and (index == 0 or row[index - 1] != "\\"):
            depth = max(0, depth - 1)
        elif depth == 0:
            if row.startswith(r"\quad", index):
                breaks.append(index)
                index += len(r"\quad")
                continue
            if char in "+-=" and index > 20:
                breaks.append(index)
        index += 1
    parts: list[str] = []
    start = 0
    while len(row) - start > limit:
        candidates = [pos for pos in breaks if start + 25 <= pos <= start + limit]
        if not candidates:
            break
        split = candidates[-1]
        parts.append(row[start:split].strip())
        start = split
        if row.startswith(r"\quad", start):
            start += len(r"\quad")
    parts.append(row[start:].strip())
    return parts


def _scaled_display(body: str) -> str:
    r"""让一条无法安全断行的展示公式按行宽收缩。

    `\resizebox{\linewidth}{!}` 会把窄公式也拉到行宽，所以用 `\width` 判断
    自然宽度：只有真的过宽才收缩。实测窄公式 46.49802pt 保持 46.49942pt，
    宽公式 474.91408pt 收到 `\linewidth` 424.06033pt（正是本轮日志里
    50.85374pt 的溢出量）。`\tag` 属于公式层，必须留在盒子外面。
    """
    tags = "".join(_TAG_RE.findall(body))
    if tags:
        body = _TAG_RE.sub("", body).strip()
    width = r"\ifdim\width>\linewidth\linewidth\else\width\fi"
    return r"\resizebox{" + width + r"}{!}{$\displaystyle " + body + "$}" + tags


#: 模型自撰的方程编号（`\tag{3.4}` 与 `\tag*{...}` 两种写法）。
_TAG_RE = re.compile(r"\\tag\*?\{[^{}]*\}")
#: 拆分后行首残留的分隔符（`;`、`\qquad`、`\quad`、`\;`、`\\` 换行等）。
_LEADING_SEP_RE = re.compile(r"^(?:[\s;,]+|\\(?:qquad|quad|;|,|!)|\\\\)+")


def _tagged_equations(value: str) -> list[str]:
    """带模型自撰编号的公式块 → 逐条公式（每条保留自己的 `\\tag`）。

    实测（`transfer-eval2` / `snap-c42273b2`）：模型常把一个数学块写成**多条带编号的
    公式**（以 `;`/`\\qquad` 分隔，例如 `…\\tag{3.2};\\qquad …\\tag{3.3}`），
    正文再按这些编号交叉引用（40 处 `见式（3.12）`）。而 `_display_math` 会把这些行
    装进**同一个** `aligned`，整块又落在自动编号的 `equation` 里 —— amsmath 只允许
    每个公式一个 `\\tag`，于是报
    ``! Package amsmath Error: Multiple \\tag.`` 并**整篇编译失败**（该轮没有 PDF）。

    这里按 `\\tag` 边界拆条，每条用 `equation*` 承载自己的编号：既消除与自动编号的
    冲突，又保住模型编号与正文引用的一致性（**不能**简单删掉 `\\tag` 让渲染器重排，
    那会让 40 处 `式（3.x）` 全部指错）。

    无 `\\tag` 时返回空表，调用方沿用自动编号的 `equation`。
    """
    body = value or ""
    matches = list(_TAG_RE.finditer(body))
    if not matches:
        return []
    parts: list[str] = []
    cursor = 0
    for match in matches:
        chunk = _LEADING_SEP_RE.sub("", body[cursor:match.start()]).strip()
        if chunk:
            parts.append(f"{chunk}{match.group(0)}")
        cursor = match.end()
    tail = _LEADING_SEP_RE.sub("", body[cursor:]).strip()
    if tail:
        # 末段没有编号：作为一条无编号公式附在后面，不丢内容
        parts.append(tail)
    return parts


def render_latex(manuscript: Manuscript, *, author: str = "AI Research Team",
                 date: str = "", references: dict[str, str] | None = None,
                 figures: dict[str, str] | None = None) -> str:
    """把唯一文稿 IR 渲染为可编译的 `.tex`。

    只输出**能编译**的构造: `\\ref{}` 只指向本文件里真的 `\\label{}` 过的锚点,
    `\\cite{}` 只用于参考文献表里真的存在的条目 —— 悬空引用在出版门槛里是硬失败,
    渲染器不能自己制造它。

    `references`: `{来源对象 id: 条目文本}`。编号由 `assign_render_numbers` 按正文
    首次引用顺序分配, 这个映射只提供条目的**文字**; 缺条目时退回对象 id, 不编造作者
    与年份。
    """
    from src.publication.tables import render_table_mentions
    manuscript = render_table_mentions(manuscript)
    numbers = assign_render_numbers(manuscript)
    citations: dict[str, int] = numbers["citations"]
    labels = dict(references or {})
    title = escape_latex(manuscript.title or "研究报告")
    lines: list[str] = [
        LATEX_PREAMBLE.replace("__TITLE__", title)
                      .replace("__DATE__", date or r"\today"),
    ]
    labeled_claims: set[str] = set()
    if author:
        lines[0] = lines[0].replace("AI Research Team", escape_latex(author))

    if (manuscript.abstract or "").strip():
        lines += [r"\begin{abstract}", escape_latex(manuscript.abstract),
                  r"\end{abstract}", ""]
    if manuscript.keywords:
        lines += [r"\noindent\textbf{关键词：} "
                  + "；".join(escape_latex(value) for value in manuscript.keywords), ""]

    for section in manuscript.sections:
        # Manuscript 的章节名可带作者输入的编号；LaTeX 自己编号，不能出现「1 1 结果」。
        # 参考文献由下方统一生成，否则模型/离线稿件自带的该章节会再打印一次。
        if section.role == "references" or "参考文献" in (section.heading or ""):
            continue
        heading = escape_latex(_section_heading(section.heading or ""))
        command = {1: "section", 2: "subsection", 3: "subsubsection"}.get(section.level, "section")
        lines.append(f"\\{command}{{{heading}}}" if heading else rf"\{command}*{{}}")
        lines.append("")
        for block in section.blocks:
            lines.extend(_render_block(block, citations, figures or {}, labeled_claims))
        lines.append("")

    lines.append(_bibliography(citations, labels))
    lines.append(LATEX_POSTAMBLE)
    return "\n".join(line for line in lines if line is not None)


def _section_heading(value: str) -> str:
    return re.sub(r"^\s*(?:\d+(?:\.\d+)*[.、]?\s+|[一二三四五六七八九十]+[、.]\s*)",
                  "", value).strip()


def _render_block(block: Block, citations: dict[str, int],
                  figures: dict[str, str],
                  labeled_claims: set[str] | None = None) -> list[str]:
    """一个块 → LaTeX 行 (公式/表格/图引用/正文各按角色排版)。"""
    out: list[str] = []
    text = escape_latex(block.text or "")
    # 结论块生成 LaTeX 锚点；同一结论的重复块只保留第一次定义。
    claim_labels = [f"claim:{ref.id}" for kind, ref in zip(block.ref_kinds, block.refs)
                    if kind == RefKind.claim.value and ref.id]
    if block.role.value == "claim" and claim_labels:
        label = claim_labels[0]
        if labeled_claims is None or label not in labeled_claims:
            out.append(f"\\label{{{label}}}")
            if labeled_claims is not None:
                labeled_claims.add(label)
    if block.math:
        # 公式体**必须**先过 escape_math: 模型常直接写 Unicode (λ/≡/×/−/，),
        # 原样落进 equation 会缺字形, 落到文本模式还会中断整篇编译。
        from src.publication.math_content import math_parts
        for is_math, content in math_parts(block.math):
            if not is_math:
                out.extend([escape_latex(content), ""])
                continue
            tagged = _tagged_equations(content)
            if tagged:
                out += [f"\\begin{{equation*}}{_display_math(part)}\\end{{equation*}}"
                        for part in tagged]
            else:
                out += ["", f"\\begin{{equation}}{_display_math(content)}\\end{{equation}}", ""]
    from src.publication.references import citation_suffix, citation_numbers
    ordered = citation_numbers(block, citations)
    marks = "\\cite{" + ",".join(f"ref{n}" for n in ordered) + "}" if ordered else ""
    table = []
    if block.role.value == "table" and block.data:
        table = _render_table(block.data, block.heading, block.block_id,
                              citation=marks if not text.strip() else "")
    if text.strip():
        out.append(citation_suffix(text, marks))
        out.append("")
    elif marks and not table:
        out.append(marks)
    out.extend(table)
    if block.pending_disclosure:
        out.extend([escape_latex(block.pending_disclosure), ""])
    for kind, ref in zip(block.ref_kinds, block.refs):
        if kind == RefKind.figure.value and ref.id:
            path = figures.get(ref.id, "")
            # 路径只能由交付层验证后传入；缺文件时正文如实注明，不伪装成有图。
            if re.fullmatch(r"figures/[A-Za-z0-9_-]+\.png", path):
                out.extend([r"\begin{figure}[htbp]", r"\centering",
                            f"\\includegraphics[width=0.85\\textwidth]{{{path}}}",
                            f"\\caption{{{escape_latex(block.heading or ref.id)}}}",
                            r"\end{figure}", ""])
            else:
                out.append(f"图 {escape_latex(ref.id)} 不可用。")
    return out


_TABLE_EXPLICIT_MATH = re.compile(r'(?<!\\)\$|\\\(|\\\[|\\begin\{')
_TABLE_MATH_MARKER = re.compile(
    r'[_^\\{}]|[\u0370-\u03ff\u2070-\u209f]|[−×÷≤≥≠≈±∑∫√∞→←↔]')
_TABLE_PROSE_WORD = re.compile(r'(?<!\\)\b[a-z]{3,}\b')
_TABLE_PROSE_PAIR = re.compile(r'[a-z]{3,}\s+[a-z]{3,}')
_TABLE_OPERATORS = re.compile(r'[=<>≤≥+\-*/]')


def _table_formula(value: str, pieces: list[tuple[bool, str]]) -> str:
    """Return a table cell only when it is unambiguously a display formula.

    ``math_parts`` deliberately treats an undelimited value as math because it
    is normally called on a manuscript math block.  A table cell is different:
    English prose may contain ``=`` and ``+`` without being an equation.
    """
    if len(pieces) != 1 or not pieces[0][0]:
        return ''
    formula = pieces[0][1].strip()
    if not formula or not re.search(r'[=<>≤≥]', formula):
        return ''
    if re.search(r'[\u4e00-\u9fff]|https?://', formula):
        return ''
    if _TABLE_EXPLICIT_MATH.search(value):
        return formula
    # An English sentence such as "the total cost = base price + tax" must
    # stay in its p-column rather than become a display-math row.
    if (len(_TABLE_PROSE_WORD.findall(formula)) >= 2
            and _TABLE_PROSE_PAIR.search(formula)):
        return ''
    if _TABLE_MATH_MARKER.search(formula):
        return formula
    brackets = len(re.findall(r'[()\[\]{}]', formula))
    operators = len(_TABLE_OPERATORS.findall(formula))
    if brackets >= 2 and operators >= 2:
        return formula
    letters = len(re.findall(r'[A-Za-z]', formula))
    if letters <= 12 and operators >= 3 and not re.search(r'\s{2,}', formula):
        return formula
    return ''


def _render_table(data: dict[str, Any], heading: str = '', block_id: str = '', *, citation: str = '') -> list[str]:
    """Page-breakable table with fixed total width and repeated column headings."""
    header = [str(h) for h in (data.get("header") or [])]
    rows = data.get("rows") or []
    if not header:
        return []
    # p columns wrap like X, but longtable can break between rows. Account for
    # both tabcolsep margins of every column, keeping the table at textwidth.
    width = rf'\dimexpr(\textwidth-{2*len(header)}\tabcolsep)/{len(header)}\relax'
    columns = ' '.join(r'>{\raggedright\arraybackslash}p{' + width + '}' for _ in header)
    from src.publication.tables import table_title
    from src.publication.math_content import math_parts
    header_row = " & ".join(escape_latex(h, table_cell=True) for h in header) + r" \\"
    out = [r"\begingroup", r"\small",
           r"\renewcommand{\arraystretch}{1.2}",
           f"\\begin{{longtable}}{{{columns}}}",
           f"\\caption{{{escape_latex(table_title(heading) or '数据表')}{citation}}}"
           f"\\label{{table:{re.sub(r'[^A-Za-z0-9_-]', '', block_id)}}}" + r"\\",
           r"\toprule", header_row, r"\midrule", r"\endfirsthead",
           r"\toprule", header_row, r"\midrule", r"\endhead",
           r"\midrule", r"\endfoot", r"\bottomrule", r"\endlastfoot"]
    for row_index, row in enumerate(rows):
        cells, wide = [], []
        for column, value in enumerate((row or [])[:len(header)]):
            value = str(value)
            # A narrow p column cannot fit a multi-factor equation, even with
            # allowbreak. Preserve the table association in a full-width row.
            pieces = math_parts(value)
            formula = _table_formula(value, pieces)
            if len(header) > 1 and len(formula) > max(24, 100 // len(header)):
                label = f'{header[column]}（{row_index+1}.{column+1}）'
                cells.append(escape_latex(f'见下行{label}'))
                wide.append((label, formula))
            else:
                rendered = escape_latex(value, table_cell=True)
                # Mixed prose/set descriptions stay text. Standalone operator
                # fragments still need legal breaks between long identifiers.
                rendered = re.sub(r'(\$\\(?:times|to|leftrightarrow)\$)',
                                  lambda match:match.group()+r'\allowbreak{}', rendered)
                cells.append(rendered)
        cells += [""] * (len(header) - len(cells))
        out.append(" & ".join(cells) + r" \\")
        for label, formula in wide:
            full_width = r'\dimexpr\textwidth-2\tabcolsep\relax'
            content = (escape_latex(label) + r'\par\noindent\(\displaystyle '
                       + _display_math(formula) + r'\)')
            out.append(r'\multicolumn{' + str(len(header)) + '}{p{' + full_width
                       + '}}{' + content + r'} \\')
    out += [r"\end{longtable}", r"\endgroup", ""]
    return out


def _bibliography(citations: dict[str, int], labels: dict[str, str]) -> str:
    """参考文献表: 按**渲染编号**列出, 与正文 `\\cite{refN}` 一一对应。

    没有已登记来源时仍然输出这一节并说明检索范围 —— 缺这一节会被出版门槛判为
    "不完整", 而"没有来源"是事实, 必须写出来而不是省略。
    """
    if not citations:
        return ("\\section*{参考文献}\n"
                "本次运行没有可引用的可定位来源。检索范围与授权情况见交付清单; "
                "未命中不等于相关文献不存在。\n")
    lines = [r"\section*{参考文献}", r"\begin{thebibliography}{99}"]
    for object_id, number in sorted(citations.items(), key=lambda item: item[1]):
        entry = labels.get(object_id) or "书目信息未登记"
        lines.append(f"\\bibitem{{ref{number}}} {escape_latex(str(entry))}")
    lines.append(r"\end{thebibliography}")
    return "\n".join(lines)
