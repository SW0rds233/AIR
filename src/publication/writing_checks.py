"""Locate concrete editorial problems without treating text matching as scientific review."""
import re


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
