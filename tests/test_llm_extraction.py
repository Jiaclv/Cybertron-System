from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from server.llm.base import LLMError
from server.llm.openai_compatible import parse_structured
from server.services.document_model import Block, _table_text
from server.services.llm_extraction import CARRY_OVER_CHARS, COMPARATORS, PROMPT_VERSION, SYSTEM_PROMPT, CarryOver, Parameter, RawRequirement, StandardRef, UnitExtraction, build_units, extract_with_llm, gate_a, gate_b, messages_for, normalize_for_match, quote_in_source
from fakes import FakeLLM, requirement, unit_blocks, verdicts_for

A = "投标人应提供完整的型式试验报告和例行试验报告。"
B = "质保期为投运之日起 24 个月。"
C = "短路阻抗：12 %（允许偏差 ± 5 %）"


def _blocks(*texts: str) -> list[Block]:
    return [Block(block_id=f"blk{i:04d}", index=i, page=2, kind="paragraph", text=text) for i, text in enumerate(texts, start=1)]


def _raw(**overrides) -> RawRequirement:
    base = requirement("blk0001", A)
    base.update(overrides)
    return RawRequirement.model_validate(base)


def test_normalize_and_quote_matching_tolerate_layout_but_not_rewriting():
    assert normalize_for_match("阻抗电压：12 %") == normalize_for_match("阻抗电压 | 12%")
    assert quote_in_source("投标人应提供……例行试验报告。", A)
    assert quote_in_source("例行试验报告……投标人应提供", A) is False
    assert quote_in_source("投标人应提供完整的例行试验报告。", A) is False


def test_gate_a_blocks_every_kind_of_fabricated_evidence():
    blocks = _blocks(A, B)
    assert gate_a(_raw(block_ids=["blk0001"], quote=A), blocks, "") == []
    assert gate_a(_raw(block_ids=["blk0001", "blk0002"], quote="例行试验报告。质保期为投运之日起 24 个月"), blocks, "") == []
    assert gate_a(_raw(block_ids=["blk9999"], quote=A), blocks, "")[0].startswith("unknown_block_id")
    assert gate_a(_raw(block_ids=["blk0002"], quote=A), blocks, "") == ["quote_not_in_source"]
    assert gate_a(_raw(block_ids=["blk0001"], quote="投标人应提供完整的例行试验报告。"), blocks, "") == ["quote_not_in_source"]
    assert gate_a(_raw(block_ids=["blk0002"], quote=B, requirement_text="质保期为投运之日起 36 个月。"), blocks, "") == ["number_not_in_source: 36"]
    assert gate_a(_raw(block_ids=["blk0002"], quote=B, requirement_text="质保期为投运之日起 24 个月。"), blocks, "") == []
    assert gate_a(_raw(block_ids=["blk0001"], quote=A, mandatory=True, modality="必须"), blocks, "") == ["modality_not_in_quote"]
    assert gate_a(_raw(block_ids=["blk0001"], quote=A, mandatory=True, modality="应"), blocks, "") == []
    assert gate_a(_raw(block_ids=["blk0002"], quote="质保期为投运之日起 ２４ 个月。"), blocks, "") == []
    assert gate_a(_raw(block_ids=["blk0002"], quote="质保期为……个月。"), blocks, "") == []


def test_block_order_number_formats_and_id_whitespace_do_not_cause_false_rejections():
    blocks = _blocks(A, B)
    reversed_order = _raw(block_ids=["blk0002", "blk0001"], quote="例行试验报告。质保期为投运之日起 24 个月。")
    assert gate_a(reversed_order, blocks, "") == [] and reversed_order.block_ids == ["blk0002", "blk0001"]
    padded = _raw(block_ids=[" blk0001 ", "blk0001", ""], quote=A)
    assert gate_a(padded, blocks, "") == [] and padded.block_ids == ["blk0001"]
    assert gate_a(_raw(quote=A, requirement_text="投标人应提供完整的型式试验报告和例行试验报告，共 1,000 页。"), blocks, "") == ["number_not_in_source: 1000"]
    loss = [Block("blk0003", 3, 2, "paragraph", "空载损耗：10.50 kW，1,000 台")]
    assert gate_a(_raw(block_ids=["blk0003"], quote="空载损耗：10.50 kW", requirement_text="空载损耗不超过 10.5 kW。"), loss, "") == []
    assert gate_a(_raw(block_ids=["blk0003"], quote="空载损耗：10.50 kW", requirement_text="空载损耗不超过 10.51 kW。"), loss, "") == ["number_not_in_source: 10.51"]


def test_gate_b_rejects_labels_outside_taxonomy_and_missing_reasons():
    assert gate_b(_raw()) == []
    assert gate_b(_raw(category="消防")) == ["category_not_in_taxonomy: 消防"]
    assert gate_b(_raw(discipline="热管理")) == ["discipline_not_in_taxonomy: 热管理"]
    assert gate_b(_raw(risk="critical"))[0] == "risk_not_in_taxonomy: critical"
    assert gate_b(_raw(risk="critical", risk_reason="x")) == ["risk_not_in_taxonomy: critical"]
    assert gate_b(_raw(risk="medium")) == ["risk_reason_required"]
    assert gate_b(_raw(risk="medium", risk_reason="涉及合同违约罚则")) == []


def test_units_carry_heading_context_and_respect_size_limit():
    blocks = [
        Block("h1", 1, 1, "heading", "3 试验", level=1), Block("h2", 2, 1, "heading", "3.1 型式试验", level=2),
        Block("p1", 3, 1, "paragraph", "全部绕组应进行雷电冲击试验。"),
        Block("h3", 4, 1, "heading", "4 交付", level=1), Block("p2", 5, 1, "paragraph", "投标人应在合同生效后 7 天内提交图纸。"),
        Block("f1", 6, 1, "header_footer", "第 1 页"), Block("img", 7, 2, "image_only_page", ""),
        Block("p3", 8, 2, "paragraph", "长" * 500),
    ]
    units = build_units(blocks, max_chars=300)
    assert all(unit.chars <= 300 + 24 for unit in units)
    assert units[0].context == "3 试验"
    assert [item.block.block_id for item in units[0].items] == ["h1", "h2", "p1", "h3", "p2"]
    assert units[0].context_for(["p1"]) == "3 试验 > 3.1 型式试验" and units[0].context_for(["p2"]) == "4 交付"
    assert {item.block.block_id for unit in units for item in unit.items} == {"h1", "h2", "p1", "h3", "p2", "p3"}
    parts = [item for unit in units for item in unit.items if item.block.block_id == "p3"]
    assert len(parts) >= 2 and all(len(item.text) <= 150 for item in parts) and all(item.context == "4 交付" for item in parts)
    rendered = messages_for(units[0])[-1]["content"]
    assert "【标题上下文】3 试验\n\n【文档片段】" in rendered and "[BLOCK h3 | 标题]\n4 交付\n[BLOCK p2 | 段落]" in rendered
    assert "[BLOCK p1 | 段落]\n全部绕组应进行雷电冲击试验。" in rendered
    assert "只能使用片段中出现的 ID" in messages_for(units[0])[0]["content"]


def test_oversized_table_is_split_with_header_row_repeated():
    rows = [["Parameter", "Value"]] + [[f"Line {index}", "shall comply with IEC 60076"] for index in range(60)]
    units = build_units([Block("t", 1, 1, "table", _table_text(rows), table={"rows": rows})], max_chars=400)
    parts = [item.text for unit in units for item in unit.items]
    assert len(parts) > 1 and all(part.startswith("Parameter | Value") for part in parts)
    assert all(len(part) <= 400 for part in parts) and all(unit.chars <= 400 + 24 for unit in units)
    assert units[0].context_for(["t"]) == ""


def test_extract_keeps_verified_items_and_records_every_rejection():
    blocks = _blocks(A, B, C)
    script = lambda user: {"verdicts": verdicts_for(user, "requirement"), "requirements": [
        requirement("blk0001", A, mandatory=True, modality="应", category="文件与资料", discipline="绝缘与试验", risk="medium", risk_reason="试验报告缺失影响验收"),
        requirement("blk9999", A),
        requirement("blk0002", A),
        requirement("blk0003", C, text="短路阻抗为 12 %，允许偏差 ± 5 %。", mandatory=True, modality="应"),
        requirement("blk0003", C, text="短路阻抗为 12 %，允许偏差 ± 10 %。"),
    ]}
    result = extract_with_llm(blocks, FakeLLM(script))
    assert result.ok and result.calls == 1 and result.model == "fake-model"
    assert [item.raw.quote for item in result.accepted] == [A]
    assert [item.errors[0].split(":")[0] for item in result.rejected] == ["unknown_block_id", "quote_not_in_source", "modality_not_in_quote", "number_not_in_source"]
    assert result.verdicts == {"blk0001": "requirement", "blk0002": "requirement", "blk0003": "requirement"}
    assert result.prompt_tokens == 120 and result.completion_tokens == 60


def test_missing_verdicts_and_call_failures_are_visible_not_hidden():
    blocks = [Block("p1", 1, 1, "paragraph", "Scope of supply"), Block("p2", 2, 1, "paragraph", A), Block("p3", 3, 1, "paragraph", B)]

    def script(user: str) -> dict:
        if "p2" in unit_blocks(user):
            raise LLMError("模型服务返回 503")
        return {"verdicts": [{"block_id": "p1", "verdict": "not_requirement"}], "requirements": [requirement("p3", B)]}

    result = extract_with_llm(blocks, FakeLLM(script), max_chars=30)
    assert result.ok is False and result.calls == 2
    assert result.errors == [{"unit": 1, "error": "模型服务返回 503", "block_ids": ["p2"]}]
    assert result.verdicts == {"p1": "not_requirement", "p3": "requirement"}
    assert [item.raw.quote for item in result.accepted] == [B]


def test_quote_must_be_long_enough_to_be_evidence():
    blocks = _blocks(A)
    assert gate_a(_raw(quote="应"), blocks, "") == ["quote_too_short"]
    assert gate_a(_raw(quote="12 %", requirement_text="主变压器在主分接位置下的短路阻抗电压为 12 %"), blocks, "")[0] == "quote_too_short"
    assert gate_a(_raw(quote="型式试验报告", requirement_text="投标人提供型式试验报告"), blocks, "") == []


def test_unit_cap_skips_without_failing_and_same_quote_split_survives():
    blocks = [Block(f"p{index}", index, 1, "paragraph", f"{index}.1 设备应满足要求{index}。") for index in range(1, 4)]
    script = lambda user: {"verdicts": verdicts_for(user), "requirements": [requirement(block_id, info["text"]) for block_id, info in unit_blocks(user).items()]}  # noqa: E731
    result = extract_with_llm(blocks, FakeLLM(script), max_chars=30, max_units=2)
    assert result.ok and result.truncated and result.calls == 2 and result.units == 3
    assert [item["unit"] for item in result.skipped] == [2] and result.skipped_blocks == {"p3"}
    sentence = "卖方应提供备品备件清单，并明确供货周期。"
    split_script = lambda user: {"verdicts": verdicts_for(user), "requirements": [requirement("p1", sentence, text="卖方应提供备品备件清单。"), requirement("p1", sentence, text="卖方应明确备件供货周期。")]}  # noqa: E731
    result = extract_with_llm([Block("p1", 1, 1, "paragraph", sentence)], FakeLLM(split_script))
    assert [item.raw.requirement_text for item in result.accepted] == ["卖方应提供备品备件清单。", "卖方应明确备件供货周期。"]


def test_all_calls_failing_is_not_ok():
    result = extract_with_llm(_blocks(A), FakeLLM(lambda user: (_ for _ in ()).throw(LLMError("连接模型服务失败"))))
    assert result.ok is False and result.accepted == [] and result.errors[0]["error"] == "连接模型服务失败"


def test_usage_reported_by_failed_calls_is_kept():
    """失败的调用也可能已经计费：服务端报告过的用量跟着错误带出来，累加进结果，不让真实开销变成 0。"""
    failing = lambda user: (_ for _ in ()).throw(LLMError("模型输出无法解析为约定结构", prompt_tokens=900, completion_tokens=1200))  # noqa: E731
    result = extract_with_llm(_blocks(A, B), FakeLLM(failing), max_chars=10)
    failed = len(result.errors)
    assert result.ok is False and result.calls == 0 and failed > 1
    assert (result.prompt_tokens, result.completion_tokens) == (900 * failed, 1200 * failed)


def test_parse_structured_tolerates_fences_and_prose_and_reports_errors():
    payload = {"verdicts": [{"block_id": "x", "verdict": "requirement"}], "requirements": []}
    text = json.dumps(payload)
    assert parse_structured(f"```json\n{text}\n```", UnitExtraction)[0] is not None
    assert parse_structured(f"结果如下：{text} 以上。", UnitExtraction)[0] is not None
    parsed, error = parse_structured('{"verdicts": "oops"}', UnitExtraction)
    assert parsed is None and "verdicts" in error
    parsed, error = parse_structured("not json", UnitExtraction)
    assert parsed is None and "JSON" in error
    assert PROMPT_VERSION == "extract-v2"


# ---------- 参数与标准号（门 A 的结构化检查） ----------

IMPEDANCE = "短路阻抗：12 %（允许偏差 ± 5 %）"


def _parameter_errors(**overrides) -> list[str]:
    """一条引 C 句的候选，带一个参数（短路阻抗 = 12 %），其余取默认；返回门 A 报的全部原因。"""
    parameter = {"name": "短路阻抗", "value": "12", "unit": "%", "comparator": "=", "tolerance": "± 5 %", **overrides}
    for key, value in list(parameter.items()):
        if value is ...:
            parameter.pop(key)
    return gate_a(_raw(block_ids=["blk0001"], quote=IMPEDANCE, requirement_text="短路阻抗为 12 %。", parameters=[parameter]), _blocks(IMPEDANCE), "")


def test_comparator_none_means_no_relation_and_layout_variants_are_normalised_before_judging():
    """comparator 为空表示"没有比较关系"，是合法的：检查必须是"不是 None 且不属于七个取值"才算非法，否则带参数的需求整条被误拒。"""
    assert _parameter_errors(comparator=None) == [] and _parameter_errors(comparator=...) == [] and _parameter_errors(comparator="  ") == []
    for written, stored in (("≤", "<="), ("≥", ">="), ("Range", "range"), ("RANGE", "range"), ("＜＝", "<="), ("＝", "="), ("±", "±")):
        assert _parameter_errors(comparator=written) == [], written
        assert Parameter.model_validate({"name": "短路阻抗", "value": "12", "comparator": written}).comparator == stored, written
    assert COMPARATORS == {"<", "<=", "=", ">=", ">", "±", "range"}
    for written in ("~", "不超过", "小于等于", "0"):
        assert _parameter_errors(comparator=written) == ["parameter_format_invalid: 短路阻抗"], written


@pytest.mark.parametrize("field, value, code", [("name", "  ", ""), ("name", None, ""), ("value", "", "短路阻抗"), ("value", None, "短路阻抗"), ("value", "   ", "短路阻抗")])
def test_parameter_needs_a_name_and_a_value(field, value, code):
    assert _parameter_errors(**{field: value}) == [f"parameter_format_invalid: {code}"]
    assert _parameter_errors(name=" 短路阻抗 ", value=" 12 ") == []  # 首尾空白不算内容


def test_parameter_values_tolerances_and_units_must_come_from_the_cited_block():
    loss = [Block("blk0003", 3, 2, "paragraph", "空载损耗：10.50 kW，1,000 台")]

    def errors(value, **extra) -> list[str]:
        parameter = {"name": "空载损耗", "value": value, **extra}
        return gate_a(_raw(block_ids=["blk0003"], quote="空载损耗：10.50 kW", requirement_text="空载损耗不超过 10.5 kW。", parameters=[parameter]), loss, "")

    assert errors("10.50", unit="kW", comparator="<=") == []  # 10.50 与 10.5 kW：写法差异不误拒
    assert errors("10.5", unit="kW") == [] and errors("1,000", unit="台", tolerance="± 1,000 台") == []
    assert errors("10.50", unit="ｋＷ") == []  # 全角单位：排版差异
    assert errors("10.50", unit=None, tolerance=None) == []
    assert errors("36", unit="kW") == ["parameter_number_not_in_source: 36"]
    assert errors("10.51", unit="kW") == ["parameter_number_not_in_source: 10.51"]
    assert errors("10.50", tolerance="± 0.5 kW") == ["parameter_number_not_in_source: 0.5"]
    assert errors("10.50", unit="kA") == ["parameter_unit_not_in_source: kA"]
    assert errors("36", unit="kA") == ["parameter_number_not_in_source: 36", "parameter_unit_not_in_source: kA"]
    # 对照的是所引块的全文，不是单元里更宽的范围：数值只出现在别的块里一样拒收
    elsewhere = _blocks("额定容量为 240 MVA。", "空载损耗：10.50 kW")
    claim = {"name": "空载损耗", "value": "240", "unit": "kW"}
    assert gate_a(_raw(block_ids=["blk0002"], quote="空载损耗：10.50 kW", requirement_text="空载损耗为 240 kW。", parameters=[claim]), elsewhere, "") == [
        "number_not_in_source: 240", "parameter_number_not_in_source: 240",
    ]


def test_standard_codes_are_cleaned_for_layout_then_checked_as_evidence():
    sentence = "变压器应按 GB 1094.1-2013 的规定执行。"

    def errors(code: str, blocks=None) -> list[str]:
        blocks = blocks or _blocks(sentence)
        return gate_a(_raw(block_ids=[blocks[0].block_id], quote=blocks[0].text, requirement_text=blocks[0].text, standards=[{"code": code}]), blocks, "")

    assert errors("GB 1094.1-2013") == []
    # 模型照抄原文时带上的句号、书名号、括号，以及小写：归一之后通过，存成去掉标点的写法
    for written, stored in (("GB 1094.1-2013。", "GB 1094.1-2013"), ("《GB 1094.1-2013》", "GB 1094.1-2013"), ("（GB 1094.1-2013），", "GB 1094.1-2013"), ("gb 1094.1-2013", "gb 1094.1-2013")):
        assert errors(written) == [], written
        assert StandardRef.model_validate({"code": written}).code == stored, written
    assert errors("GB 1094.1-2013", [Block("blk0001", 1, 2, "paragraph", "按 GB\n1094.1-2013 执行。")]) == []  # 原文里标准号被换行拆开
    for code in ("GB 1094.1-2014", "GB 99999-2099", "GB/T 1094.1-2013"):  # 格式合法，但原文里没有（年份不对、凭记忆补的、多了部分号）
        assert errors(code) == [f"standard_not_in_source: {code}"], code
    odd = [Block("blk0009", 9, 2, "paragraph", "证书应符合 GB/T-99999 与 9001 的要求。")]
    for code in ("GB/T-99999", "9001", ""):  # 格式非法：就算原文里就是这么写的也拒收，不再查原文
        assert errors(code, odd) == [f"standard_format_invalid: {code}"], code
    assert gate_a(_raw(block_ids=["blk0001"], quote=sentence, requirement_text=sentence, standards=[{"code": "GB 99999-2099"}], parameters=[{"name": "阻抗", "value": "12", "unit": "kA"}]), _blocks(sentence), "") == [
        "parameter_number_not_in_source: 12", "parameter_unit_not_in_source: kA", "standard_not_in_source: GB 99999-2099",
    ]
    assert gate_a(_raw(block_ids=["blk0001"], quote=sentence, requirement_text=sentence, parameters=[], standards=[{"code": "GB 1094.1-2013"}]), _blocks(sentence), "") == []  # 没有参数、标准号时什么都不查


def _errors(source: str, parameters=None, standards=None) -> list[str]:
    """一条引用整个块（块文本就是 source）的候选过门 A 的全部原因。"""
    blocks = _blocks(source)
    return gate_a(_raw(block_ids=["blk0001"], quote=source, requirement_text=source, parameters=parameters or [], standards=standards or []), blocks, "")


def test_units_and_standard_codes_are_matched_as_whole_tokens_not_as_substrings():
    """单位和标准号按完整的记号回查，与数值的回查同一强度：单位丢前缀（kVA 写成 V、mm 写成 m，差 1000 倍）、
    标准号被截短或从中间截取都过不了。空白、换行、大小写的差异不算。"""
    source = "额定电压：36 kV；运输限值：120 mm；额定容量：240 kVA。"

    def unit_errors(value: str, unit: str) -> list[str]:
        return _errors(source, [{"name": "限值", "value": value, "unit": unit}])

    for value, unit in (("36", "kV"), ("120", "mm"), ("240", "kVA"), ("36", "KV"), ("240", "kva")):
        assert unit_errors(value, unit) == [], (value, unit)
    for value, unit in (("36", "V"), ("120", "m"), ("240", "V"), ("240", "A"), ("240", "VA")):
        assert unit_errors(value, unit) == [f"parameter_unit_not_in_source: {unit}"], (value, unit)
    # 单位后面的空白隔开的字母不是单位的一部分：220 kV AC、110 V DC 里的 kV、V 仍是完整的记号；数字可以紧挨着（36个月、220kV）
    for source, value, unit in (("额定电压 220 kV AC，控制电压 110 V DC。", "220", "kV"), ("额定电压 220 kV AC，控制电压 110 V DC。", "110", "V"), ("质保期为 36 个月。", "36", "个月"), ("质保期为36个月。", "36", "个月"), ("电压 220kV。", "220", "kV")):
        assert _errors(source, [{"name": "取值", "value": value, "unit": unit}]) == [], (source, unit)
    assert _errors("额定电压 220 kV AC，控制电压 110 V DC。", [{"name": "控制电压", "value": "110", "unit": "V DC"}]) == []  # 记号内部的空白不算：V DC 与 VDC 是同一个单位
    assert _errors("额定电压 220 kV AC，控制电压 110 V DC。", [{"name": "控制电压", "value": "110", "unit": "VAC"}]) == ["parameter_unit_not_in_source: VAC"]  # 另一个量的单位，原文里没有这个记号

    def standard_errors(code: str, text="应符合 GB/T 1094.1-2013 与 DL/T 5027 的规定。") -> list[str]:
        return _errors(text, standards=[{"code": code}])

    for code in ("GB/T 1094.1-2013", "GB/T 1094.1", "DL/T 5027", "gb/t 1094.1-2013", "GB/T1094.1-2013"):
        assert standard_errors(code) == [], code
    for code in ("GB/T 1094", "GB/T 1094.1-20", "GB/T 1094.1-201", "B/T 1094.1-2013", "DL/T 50", "DL/T 502"):
        assert standard_errors(code) == [f"standard_not_in_source: {code}"], code
    for code in ("GB 1094", "GB 1", "B 1094.1-2013", "1094.1-2013"):
        assert standard_errors(code, "变压器应按 GB 1094.1-2013 执行。")[0].startswith(("standard_not_in_source", "standard_format_invalid")), code
    assert standard_errors("GB 1094.1-2013", "变压器应按 GB 1094.1-2013 执行。") == []
    # 省略年份只容忍年份这一段：GB 1094.1 指向的仍是原文引的那个标准，GB 1094 不是
    assert standard_errors("GB 1094.1", "变压器应按 GB 1094.1-2013 执行。") == [] and standard_errors("GB 1094", "变压器应按 GB 1094.1-2013 执行。") == ["standard_not_in_source: GB 1094"]
    assert standard_errors("IEC 60076-3", "按 IEC 60076-3:2018 执行。") == [] and standard_errors("IEC 60076-3:2018", "按 IEC 60076-3 执行。") == ["standard_not_in_source: IEC 60076-3:2018"]
    assert standard_errors("GB 1094.1-2013", "应符合 GB 1094.11-2013 的要求。") == ["standard_not_in_source: GB 1094.1-2013"]  # 以前按子串能通过


def test_the_unit_must_be_the_one_that_follows_the_value_in_the_cited_block():
    """数值和单位各自都在原文里，也要是配对的那一组：原文是"36 kV；240 MVA"，参数写 240 kV 过不了。
    只在原文里每一处这个取值后面跟的都是别的字母单位时才拒收；取值出现多次时有一处对得上就行；
    后面是中文单位、容差、范围号、表格里并排的下一个数，或者单位是复合写法时不下结论。"""
    source = "额定电压：36 kV；运输限值：120 mm；额定容量：240 kVA。"

    def errors(value: str, unit: str, text=source) -> list[str]:
        return _errors(text, [{"name": "取值", "value": value, "unit": unit}])

    for value, unit in (("36", "kV"), ("36", "KV"), ("120", "mm"), ("240", "kVA"), ("240", "kva")):
        assert errors(value, unit) == [], (value, unit)
    assert errors("240", "kV") == ["parameter_unit_mismatched: 240 kV"]  # kV 在原文里（另一个量的），240 也在，但 240 后面跟的是 kVA
    assert errors("36", "mm") == ["parameter_unit_mismatched: 36 mm"]
    mixed = "电压 220 kV，容量 240 MVA，电流 240 A。"
    assert errors("240", "MVA", mixed) == [] and errors("240", "A", mixed) == [] and errors("220", "kV", mixed) == []
    assert errors("240", "kV", mixed) == ["parameter_unit_mismatched: 240 kV"]  # 两处 240 后面跟的都是别的单位
    assert errors("240", "kW", mixed) == ["parameter_unit_not_in_source: kW"]  # 单位本身不在原文里：报的还是那一条
    both = "电压 10 kV，电容 10 μF，数量 10 台。"
    assert errors("10", "kV", both) == [] and errors("10", "μF", both) == []  # 取值出现多次：有一处后面是这个单位就行
    # 不下结论的写法
    for text, value, unit in (
        ("质保期为 36 个月。", "36", "个月"),  # 中文单位
        ("尺寸为 10 ± 0.5 mm。", "10", "mm"),  # 取值后面是容差
        ("工作温度为 10~20 ℃。", "10", "℃"),  # 范围的下限，单位跟在上限后面
        ("额定容量（MVA） | 240 | 360", "240", "MVA"),  # 单位在表头，取值后面是并排的下一个数
        ("转速为 1500 r/min。", "1500", "r/min"),  # 复合单位
        ("噪声不大于 55 dB(A)。", "55", "dB(A)"),
        ("转矩为 65 N·m。", "65", "N·m"),
        ("储能电机电压为 110 V DC。", "110", "V DC"), ("储能电机电压为 110 V DC。", "110", "VDC"), ("控制电压为 110 VDC。", "110", "VDC"),
        ("电容为 120 m2。", "120", "m2"),
        ("空载损耗：10.50 kW。", "10.5", "kW"),  # 写法差异
        ("备品有 1,000 台。", "1,000", "台"),
    ):
        assert errors(value, unit, text) == [], (text, unit)


def test_standard_codes_tolerate_every_kind_of_dash_the_source_may_use():
    """原文里的标准号用 en dash、em dash、全角横线时，模型逐字照抄不应被格式校验拒收：比较之前两边的连接线都归一成短横线。"""
    for dash in ("\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212", "\uff0d", "~", "～"):
        source = f"变压器应按 GB 1094.1{dash}2013 执行。"
        assert _errors(source, standards=[{"code": f"GB 1094.1{dash}2013"}]) == [], dash
        assert StandardRef.model_validate({"code": f"GB 1094.1{dash}2013"}).code == "GB 1094.1-2013", dash
        assert _errors("变压器应按 GB 1094.1-2013 执行。", standards=[{"code": f"GB 1094.1{dash}2013"}]) == [], dash  # 写法不同、指向相同
        assert _errors(source, standards=[{"code": "GB 1094.1-2013"}]) == [], dash
    assert _errors("按 IEC 60076\u20133:2018 执行。", standards=[{"code": "IEC 60076\u20133:2018"}]) == []
    # 全角的字母、数字、点、冒号也是排版：归一之后格式合法，与原文的写法对得上
    assert StandardRef.model_validate({"code": "ＧＢ　１０９４．１－２０１３"}).code == "GB 1094.1-2013"
    assert StandardRef.model_validate({"code": "IEC 60076-3：2018"}).code == "IEC 60076-3:2018"
    assert _errors("按 ＧＢ　１０９４．１－２０１３ 执行。", standards=[{"code": "GB 1094.1-2013"}]) == []
    assert _errors("变压器应按 GB 1094.1\u20132013 执行。", standards=[{"code": "GB 1094.1\u20142013"}]) == []  # en dash 与 em dash 混用也是同一个标准号


def test_a_parameter_value_without_digits_must_be_found_in_the_cited_block():
    """取值里没有数字时（三相、ONAN）它就是一段文字：必须能在所引块里找到。以前这种取值完全不做回查，原文没有的值会带着"已通过校验"进入待评审。"""
    source = "变压器应为单相变压器，冷却方式为 ONAF，绝缘油应为 25 号。"
    for value in ("单相", "ONAF", "onaf", "25 号", "25"):
        assert _errors(source, [{"name": "取值", "value": value}]) == [], value
    for value in ("三相", "ONAN", "矿物油", "三十六", "NAF"):
        assert _errors(source, [{"name": "取值", "value": value}]) == [f"parameter_value_not_in_source: {value}"], value
    single = "变压器应为单相变压器，额定电压：36 kV。"
    fabricated = ("三相", "ONAN", "三十六")
    assert [_errors(single, [{"name": "相数", "value": value}]) for value in fabricated] == [[f"parameter_value_not_in_source: {value}"] for value in fabricated]
    assert _errors(single, [{"name": "相数", "value": "37"}]) == ["parameter_number_not_in_source: 37"]  # 带数字的取值查的是数字


def test_tolerance_units_and_words_must_also_come_from_the_cited_block():
    """容差里除了数字，单位和文字也要能回到原文：数字对得上、单位是编的（± 5 kW）不行；没有数字的容差是一段文字，原文里得有。"""
    source = "短路阻抗：12 %，储能时间 5 分钟。"

    def errors(tolerance) -> list[str]:
        return _errors(source, [{"name": "短路阻抗", "value": "12", "unit": "%", "comparator": "=", "tolerance": tolerance}])

    assert errors("± 5 %") == [] and errors(None) == [] and errors("") == [] and errors("±2 %") == ["parameter_number_not_in_source: 2"]
    assert errors("± 5 kW") == ["parameter_unit_not_in_source: kW"]
    assert errors("± 5 MVar") == ["parameter_unit_not_in_source: MVar"]
    assert errors("按业主现场确定") == ["parameter_tolerance_not_in_source: 按业主现场确定"]
    assert errors("由供需双方另行商定") == ["parameter_tolerance_not_in_source: 由供需双方另行商定"]
    stated = "短路阻抗：12 %，允许偏差由供需双方另行商定。"
    assert _errors(stated, [{"name": "短路阻抗", "value": "12", "unit": "%", "tolerance": "由供需双方另行商定"}]) == []  # 原文确实这么写的
    assert _errors(stated, [{"name": "短路阻抗", "value": "12", "unit": "%", "tolerance": "按业主现场确定"}]) == ["parameter_tolerance_not_in_source: 按业主现场确定"]


def test_a_comparator_opposite_to_the_direction_the_source_states_is_refused():
    """比较符的方向不能与原文写明的关系相反（原文"不少于 36 个月"，比较符写成 <=）。只在原文明确写了反方向、又没有同方向表述时才拒收。"""
    warranty = "质保期应不少于 36 个月。"

    def warranty_errors(comparator, text=warranty) -> list[str]:
        return _errors(text, [{"name": "质保期", "value": "36", "unit": "个月", "comparator": comparator}])

    for comparator in ("<=", "<"):
        assert warranty_errors(comparator) == [f"parameter_comparator_not_in_source: {comparator}"], comparator
    for comparator in (">", ">=", "=", None, "±", "range"):
        assert warranty_errors(comparator) == [], comparator
    # 否定词让方向反过来（不超过、不得低于）；界限词和符号本身就是方向
    high = ("绝缘水平不得低于 750 kV。", "750", "kV"), ("套管至少应有 4 只。", "4", "只"), ("油温下限为 -25 ℃。", "-25", "℃"), ("油位在 20 mm 及以上。", "20", "mm"), ("电压 ≥ 220 kV。", "220", "kV"), ("备品备件不少于 5 套。", "5", "套"), ("电流不应小于 100 A。", "100", "A")
    for text, value, unit in high:
        assert _errors(text, [{"name": "取值", "value": value, "unit": unit, "comparator": "<="}]) == ["parameter_comparator_not_in_source: <="], text
        assert _errors(text, [{"name": "取值", "value": value, "unit": unit, "comparator": ">="}]) == [], text
    low = ("空载损耗不超过 10.5 kW。", "10.5", "kW"), ("套管至多应有 4 只。", "4", "只"), ("备件最多 5 套。", "5", "套"), ("油温上限为 95 ℃。", "95", "℃"), ("高度最大 2 m。", "2", "m"), ("湿度 ≤ 85 %。", "85", "%"), ("噪声不超过 55 dB。", "55", "dB"), ("油位在 20 mm 及以下。", "20", "mm"), ("油量不足 5 L 时应补充。", "5", "L")
    for text, value, unit in low:
        assert _errors(text, [{"name": "取值", "value": value, "unit": unit, "comparator": ">="}]) == ["parameter_comparator_not_in_source: >="], text
        assert _errors(text, [{"name": "取值", "value": value, "unit": unit, "comparator": "<="}]) == [], text
    # 两个方向都写了（一句话里两个参数），或者原文没有写明方向：不下结论，交给人工评审
    both = "质保期不少于 36 个月，投标有效期不超过 90 天。"
    assert warranty_errors("<=", both) == [] and warranty_errors(">=", both) == []
    for text in ("质保期为 36 个月。", "质保期为 36 个月，样本不足以证明质量。", "质保期为 36 个月。以上要求适用于本工程。", "质保期为 36 个月，详见以下各表。"):
        assert warranty_errors("<=", text) == [] and warranty_errors(">=", text) == [], text


def test_words_meaning_none_are_read_as_absent_not_as_evidence():
    """模型在没有单位、容差、比较关系时除了 null 还常写"无""N/A""—"：都按"没有"处理，不当成一段证据去原文里查。"""
    for written in ("无", "N/A", "n/a", "na", "—", "-", "/", "None"):
        assert Parameter.model_validate({"name": "短路阻抗", "value": "12", "unit": written, "comparator": written, "tolerance": written}).model_dump() == {"name": "短路阻抗", "value": "12", "unit": None, "comparator": None, "tolerance": None}, written
        assert _parameter_errors(unit=written, comparator=written, tolerance=written) == [], written
    assert _parameter_errors(comparator="~") == ["parameter_format_invalid: 短路阻抗"]  # 真正的非法取值照旧拒收


# ---------- 文档标识与承接上文 ----------


def test_messages_carry_the_document_name_and_the_carry_over_of_a_split_block():
    heading, short = Block("h1", 1, 1, "heading", "3 试验", level=1), Block("p0", 2, 1, "paragraph", "全部绕组应进行雷电冲击试验。")
    blocks = [heading, short, Block("p1", 3, 1, "paragraph", "长" * 500)]
    units = build_units(blocks, max_chars=300)
    assert [[item.block.block_id for item in unit.items] for unit in units] == [["h1", "p0", "p1"], ["p1"], ["p1", "p1"]]
    assert units[0].carry_over is None  # 单元的开头不是从上一个单元接着拆过来的块
    first_tail = units[0].items[-1].text
    assert len(first_tail) == 150 and units[1].carry_over == CarryOver("p1", first_tail, 150)  # 承接文字取自同一个块：上一个单元里它的最后一段
    assert units[2].carry_over == CarryOver("p1", units[1].items[0].text, 150)
    plain = [messages_for(unit)[-1]["content"] for unit in units]
    assert plain[0].startswith("【标题上下文】3 试验\n\n【文档片段】\n") and "【文档】" not in plain[0]
    assert all("【承接上文】" in message for message in plain[1:])  # 不带文件名时不编一个，承接上文照常带上
    named = build_units(blocks, max_chars=300, document_name="技术规范书.txt")
    messages = [messages_for(unit)[-1]["content"] for unit in named]
    assert messages[0].startswith("【文档】技术规范书.txt\n【标题上下文】3 试验\n\n【文档片段】\n") and "【承接上文】" not in messages[0]
    carry = f"【承接上文】同一个块 p1 在上一个单元的末尾是：{first_tail}（仅供参考；quote 和 block_ids 仍然必须取自下面的片段）"
    assert messages[1].startswith(f"【文档】技术规范书.txt\n【标题上下文】3 试验\n{carry}\n\n【文档片段】\n[BLOCK p1 | 段落]\n")
    assert "[BLOCK p1 | 段落]\n" + units[1].items[0].text in messages[1]  # 片段本身与不带承接时相同
    assert unit_blocks(messages[1]) == {"p1": {"kind": "段落", "text": units[1].items[0].text}}  # 测试替身仍能从片段里读出块，承接那一行不会被当成块
    assert units[0].context_summary() == {"heading": "3 试验", "carry_over": None}
    assert units[1].context_summary() == {"heading": "3 试验", "carry_over": {"block_id": "p1", "chars": 150}}
    assert list(units[1].context_summary()["carry_over"]) == ["block_id", "chars"] and "长" not in json.dumps(units[1].context_summary(), ensure_ascii=False)  # 摘要不存正文
    wide = build_units([Block("t", 1, 1, "paragraph", "长" * 900)], max_chars=600)
    assert [len(unit.items) for unit in wide] == [1, 1, 1] and wide[1].carry_over == CarryOver("t", "长" * CARRY_OVER_CHARS, CARRY_OVER_CHARS)  # 上一段超过 200 字时只带末尾 200 字
    assert CARRY_OVER_CHARS == 200


# ---------- 输出结构 ----------


def test_output_schema_dropped_confidence_but_old_output_still_parses():
    schema = UnitExtraction.model_json_schema()
    fields = schema["$defs"]["RawRequirement"]["properties"]
    assert "confidence" not in fields and "confidence" not in json.dumps(schema, ensure_ascii=False)
    assert {"parameters", "standards", "uncertainty_reason"} <= set(fields) and "confidence" not in SYSTEM_PROMPT
    assert list(schema["$defs"]["Parameter"]["properties"]) == ["name", "value", "unit", "comparator", "tolerance"]
    assert list(schema["$defs"]["StandardRef"]["properties"]) == ["code"]
    old = requirement("blk0001", A)  # 旧格式：带 confidence，没有三个新字段
    assert "confidence" in old
    parsed = RawRequirement.model_validate(old)
    assert (parsed.parameters, parsed.standards, parsed.uncertainty_reason) == ([], [], None)
    numeric = RawRequirement.model_validate({**old, "parameters": [{"name": "额定容量", "value": 240, "unit": "MVA"}, {"name": "阻抗", "value": 12.0, "comparator": None}, {"name": "温升", "value": 10.50, "unit": " ", "tolerance": ""}], "standards": None, "uncertainty_reason": "  "})
    assert [parameter.model_dump() for parameter in numeric.parameters] == [
        {"name": "额定容量", "value": "240", "unit": "MVA", "comparator": None, "tolerance": None},
        {"name": "阻抗", "value": "12", "unit": None, "comparator": None, "tolerance": None},
        {"name": "温升", "value": "10.5", "unit": None, "comparator": None, "tolerance": None},
    ]
    assert numeric.standards == [] and numeric.uncertainty_reason is None
    assert RawRequirement.model_validate({**old, "uncertainty_reason": "参数单位缺失"}).uncertainty_reason == "参数单位缺失"
    with pytest.raises(ValidationError):
        RawRequirement.model_validate({**old, "parameters": [{"value": "12"}]})  # name 是必填的：缺了是结构错误，交给格式修正
