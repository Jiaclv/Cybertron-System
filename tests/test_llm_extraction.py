from __future__ import annotations

import json

from server.llm.base import LLMError
from server.llm.openai_compatible import parse_structured
from server.services.document_model import Block, _table_text
from server.services.llm_extraction import PROMPT_VERSION, RawRequirement, UnitExtraction, build_units, extract_with_llm, gate_a, gate_b, messages_for, normalize_for_match, quote_in_source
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


def test_parse_structured_tolerates_fences_and_prose_and_reports_errors():
    payload = {"verdicts": [{"block_id": "x", "verdict": "requirement"}], "requirements": []}
    text = json.dumps(payload)
    assert parse_structured(f"```json\n{text}\n```", UnitExtraction)[0] is not None
    assert parse_structured(f"结果如下：{text} 以上。", UnitExtraction)[0] is not None
    parsed, error = parse_structured('{"verdicts": "oops"}', UnitExtraction)
    assert parsed is None and "verdicts" in error
    parsed, error = parse_structured("not json", UnitExtraction)
    assert parsed is None and "JSON" in error
    assert PROMPT_VERSION == "extract-v1"
