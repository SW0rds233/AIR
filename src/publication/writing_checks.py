"""Locate concrete editorial problems without treating text matching as scientific review."""
import re
from collections import Counter
from difflib import SequenceMatcher


def requests_estimation(packet):
    request = "。".join([packet.original_request or packet.main_question, *packet.deliverables])
    for clause in re.split(r"[。！？；;\n]", request):
        if re.search(r"(?:无需|不必|不用|不要求|不需要|不涉及)(?:给出|进行|提供)?(?:定量)?(?:推算|测算|估算|估计)", clause):
            continue
        if re.search(r"推算|测算|估算方法|估算.{0,6}(?:效应|影响|量级|收益|成本)|定量估计|"
                     r"\b(?:quantify|estimate the (?:effect|impact|cost|benefit)|estimation method)\b", clause, re.I):
            return True
    return False


_DIRECT_QUOTE = re.compile(
    r"(?:原文(?:为|称|写道|指出)?|指出|写道|原话|直接引述|states?|writes?)"
    r"[：:,，\s]*[“「\"]([^”」\"\n]{4,})[”」\"]", re.I)


_ATTRIBUTION = re.compile(
    r"(?:材料|资料|文献|综述|公告|报告|报道|摘要|统计数据)(?:中|还|曾|明确|主要|目前)?"
    r"(?:显示|指出|称|记载|载明|披露|给出|认为|把|将|集中在|[“「\"])|"
    r"据(?:公开|官方|已有|现有|所引)(?:资料|报告|统计|报道)|可见于公开(?:叙述|报道)|"
    r"(?:规划规模|统计值|实测值)(?:约|达到|为|是)\s*\d+")


def needs_document_source(text):
    """Locate explicit external attribution, not an arbitrary number or a hypothesis."""
    for match in _ATTRIBUTION.finditer(text):
        if not re.search(r"(?:缺少|缺乏|尚无|未见|没有|若|如有|假设|假定|待)(?:公开|相关|官方)?$",
                         text[:match.start()]):
            return True
    return False


def manuscript_findings(paper, packet):
    """Keep quote checks inside the block's cited documents and exact versions."""
    excerpts = {}
    for row in packet.sources:
        source_id = row.get("source_id") or row.get("id")
        version = int(row.get("source_version") or (row.get("version") if row.get("id") == source_id else 1) or 1)
        if source_id and row.get("excerpt"):
            excerpts.setdefault((source_id, version), []).append("".join(row["excerpt"].split()))
    findings = []
    sections = [s for s in paper.sections if s.role != "references"]
    for section in sections:
        for block in section.blocks:
            text = block.text or ""
            if re.search(r"读者(?:应|须|需)(?:重点|首先|进一步)?(?:核对|比较|对照|留意|关注)", text):
                findings.append((block.block_id, "把给读者的操作指令写成该比较揭示的差异或限制"))
            refs = [ref for kind, ref in zip(block.ref_kinds, block.refs) if kind == "source"]
            if not refs and needs_document_source(text):
                findings.append((block.block_id, "外部事实缺少对应来源。核对原文后关联文献，无法定位则撤去具体断言，说明缺口"))
            for quote in _DIRECT_QUOTE.findall(text) if refs else []:
                if not any("".join(quote.split()) in passage for ref in refs
                           for passage in excerpts.get((ref.id, ref.version), ())):
                    findings.append((block.block_id, f"登记摘录无法逐字核对直接引语「{quote[:100]}」；核读出处，或据已核实内容改为转述"))
            if refs and re.search(r"(?:[。；;]|[.]\s+)[\s]*(?:据此本文|本文(?:因而|由此)?(?:推断|推测|假设)|we therefore hypothesi[sz]e)", text, re.I):
                findings.append((block.block_id, "将文献报告的事实和作者追加的推断分块，来源标注紧跟被支持的陈述"))
    if requests_estimation(packet):
        # Locate explicit retreats and unanswered impact estimates. A mathematical
        # derivation without an impact/comparison request need not use a baseline.
        retreat = re.compile(r"不以(?:效应|影响|效果|量级)(?:估计|估算|测算)为目标|"
                             r"(?:不能|无法|暂不|不宜)给出.{0,12}(?:量级|方向性结论)")
        identified = [(b.block_id, b.text) for s in sections for b in s.blocks if retreat.search(b.text or "")]
        if retreat.search(paper.abstract or ""):
            identified.insert(0, ("blk-manuscript-abstract", paper.abstract))
        effect_request = re.search(r"影响|量级|效应|变化|规模|收益|成本|\b(?:impact|effect|cost|benefit)\b",
                                   packet.original_request or packet.main_question, re.I)
        if (identified or effect_request) and not any(_estimation_method(s) for s in sections):
            targets = [b.block_id for s in sections if s.role in {"method", "result"} for b in s.blocks[:1]]
            if identified:
                targets.append(identified[0][0])
            if not targets:
                targets = [b.block_id for s in sections for b in s.blocks[:1]][:1]
            for key in dict.fromkeys(targets):
                findings.append((key, "题目要求推算，尚需核对可代入的方案；给出结果量、基线、计算规则、参数的单位与取得方式，并标明哪些数值尚缺"))
    findings.extend(_structure_findings(sections, packet))
    return findings


_COUNT = dict(zip("二两三四五六七八九", [2, 2, 3, 4, 5, 6, 7, 8, 9]))
_LINK_COUNT = re.compile(r"([2-9]|[二两三四五六七八九])(?:个|条)?(?:[\u4e00-\u9fff]{1,6}的)?(?:单箭头)?(?:链环|机制环节)")
_CONDITION = re.compile(r"(?:若|如果)([^。！？；;]{16,160}?)[，,]\s*则([^。！？；;]{4,100})")


def _structure_findings(sections, packet):
    counts = {(c["id"], int(c.get("version") or 1)): len(c["mechanism_links"])
              for c in packet.claims if c.get("id") and c.get("mechanism_links")}
    conditions, disclosed, lengths = {}, set(), Counter()
    findings = []
    limitation_target = next((b for s in sections if s.role == "discussion" for b in s.blocks if b.text), None)
    if limitation_target is None:
        limitation_target = next((b for s in sections for b in s.blocks if b.role == "limitation" and b.text), None)
    for section in sections:
        for block in section.blocks:
            text = block.text or ""
            lengths[section.role] += len(text) + len(block.math or "") + sum(
                len(str(cell)) for row in block.data.get("rows", []) if isinstance(row, list) for cell in row)
            if section.role in {"discussion", "conclusion"} or block.role == "limitation":
                if text.strip():
                    disclosed.update((ref.id, ref.version) for kind, ref in zip(block.ref_kinds, block.refs)
                                     if kind == "gap")
            if not text or block.role == "table":
                continue
            paragraphs = re.split(r"\n\s*\n", text)
            if any(len(p.strip()) > 300 and len(re.findall(r"[\u4e00-\u9fff]", p)) >= 100 for p in paragraphs):
                findings.append((block.block_id, "长段超过 300 字，按论点、前提和例证分段并保留原有依据"))
            elif any(len(s) > 120 and s.count("，") + s.count("；") >= 3 and re.search(r"[\u4e00-\u9fff]", s)
                     for s in re.split(r"[。！？\n]", text)):
                findings.append((block.block_id, "长句包含多个并列或转折分句，分开陈述主张、条件和例外，保留引用范围"))
            for match in _CONDITION.finditer(text):
                premise, consequence = ("".join(part.split()) for part in match.groups())
                if premise in conditions:
                    first, other = conditions[premise]
                    if (first != block.block_id and bool(re.search(r"不|无|未", consequence)) == bool(re.search(r"不|无|未", other)) and
                            SequenceMatcher(None, consequence, other, autojunk=False).ratio() >= .55):
                        findings.append((block.block_id, f"与 {first} 的条件及预测近似重复，核对方向与边界后合并相同的论证"))
                else:
                    conditions[premise] = block.block_id, consequence
            linked = [(r.id, r.version) for kind, r in zip(block.ref_kinds, block.refs)
                      if kind == "claim" and (r.id, r.version) in counts]
            if len(linked) == 1:
                claim = linked[0]
                mentioned = {_COUNT[n] if n in _COUNT else int(n) for n in _LINK_COUNT.findall(text)}
                if mentioned and counts[claim] not in mentioned:
                    numbers = "、".join(map(str, sorted(mentioned)))
                    findings.append((block.block_id, f"核对链环口径：所引 {claim[0]} v{claim[1]} 命题所列 "
                                     f"{counts[claim]} 个环节，正文写作 {numbers}；逐项核对所引版本，解释拆分或合并的对应关系"))
    missing = [g for g in packet.research_gaps if (g["id"], int(g.get("version") or 1)) not in disclosed]
    if missing:
        target = limitation_target or next((b for s in reversed(sections) for b in s.blocks if b.text), None)
        if target:
            findings.append((target.block_id, "局限部分缺少以下研究缺口的版本关联，请核对正文是否已说明并按实际含义关联："
                             + "、".join(g["id"] for g in missing)))
    if (re.search(r"影响|效应|收益|变化|\bimpact\b", packet.original_request or packet.main_question, re.I)
            and lengths["result"] and lengths["method"] > 1.4 * lengths["result"]
            and 3 * lengths["method"] > sum(lengths.values())):
        target = next((b for s in sections if s.role == "method" for b in s.blocks if b.text), None)
        if target:
            findings.append((target.block_id, "方法篇幅超过可见正文的三分之一且明显长于结果，核对哪些方法说明可合并，"
                             "在结果解释实际对照、条件或测量缺口；不要为平衡篇幅填造发现"))
    return findings


def _estimation_method(section):
    import json
    text = "\n".join(" ".join([block.text, block.math, json.dumps(block.data, ensure_ascii=False) if block.data else ""])
                     for block in section.blocks)
    method = re.search(r"情景|反事实|效应估计|推算|测算|估算|敏感性|估计量|counterfactual|scenario", text, re.I)
    comparison = re.search(r"基线|对照|相对|差额|差值|增量|相减|净收益|baseline|difference", text, re.I)
    rule = re.search(r"=|＝|乘以|除以|减去|两组.{0,8}差|回归系数|difference.in.differences", text, re.I)
    measurement = re.search(r"观测|测量|采样|记录|单位|来源|取值区间|estimate from|measured", text, re.I)
    return bool(method and comparison and rule and measurement)
