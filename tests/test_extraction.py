from __future__ import annotations

from server.services.document_model import Block
from server.services.extraction import extract_rule_candidates, has_trigger, is_mandatory, modality_evidence, rule_hit_block_ids, split_fragments


def _block(text: str, kind: str = "paragraph", index: int = 1, table: dict | None = None) -> Block:
    return Block(block_id=f"b{index:04d}", index=index, page=1, kind=kind, text=text, table=table)


def test_triggers_are_bilingual_and_exclude_common_false_positives():
    assert has_trigger("The Bidder shall submit the drawings.")
    assert has_trigger("Bidders must state any derating.")
    assert has_trigger("供应商应提供中文测试报告。")
    assert has_trigger("响应时间不得超过 5 ms。")
    assert not has_trigger("本工程应用场景包括变电站。")
    assert not has_trigger("相应的技术方案见附件。")
    assert not has_trigger("技术需求见第 3 章。")
    assert is_mandatory("变压器应为全新产品。") and modality_evidence("变压器应为全新产品。") == "应"
    assert is_mandatory("Impedance shall be 12 %.") and modality_evidence("Impedance shall be 12 %.") == "shall"
    assert not is_mandatory("The Bidder should provide a schedule.")


def test_ying_separates_modal_from_engineering_terms():
    engineering = ("感应耐压试验按 IEC 60076-3 的规定进行。", "系统的响应特性见附表。", "油箱应力的计算见附录 A。", "应变片测量结果如下。", "应急照明灯具随主变供货。", "内应力已在出厂前消除。", "热应力分布见图 5。", "应用环境条件如下。", "供应范围见附件。")
    assert all(not has_trigger(text) for text in engineering), [text for text in engineering if has_trigger(text)]
    modal = ("变压器应当为全新产品。", "应给出运输冲击记录。", "应交付全套图纸。", "卖方应能提供备件。")
    assert all(is_mandatory(text) and modality_evidence(text) == "应" for text in modal)


def test_english_document_yields_candidates_instead_of_nothing():
    candidates = extract_rule_candidates([_block("2.1 The on-load tap changer shall be suitable for at least 70,000 operations between overhauls. 2.2 Impedance voltage at principal tapping: 12.0 %.")])
    assert len(candidates) == 1
    assert candidates[0]["quote"].startswith("2.1 The on-load tap changer shall")
    assert candidates[0]["mandatory"] is True and candidates[0]["discipline"] == "组件与附件"
    assert candidates[0]["block_ids"] == ["b0001"] and candidates[0]["source"] == "rules"
    assert candidates[0]["risk_reason"].startswith("规则")


def test_long_fragments_are_split_not_dropped():
    text = "投标人应提供" + "完整的技术文件和图纸以证明设备满足本规范要求，" * 20 + "并经过买方审批。"
    fragments = split_fragments(_block(text))
    assert fragments and all(len(fragment) <= 400 for fragment in fragments)
    assert extract_rule_candidates([_block(text)])


def test_table_rows_become_candidates_only_with_triggers():
    table = {"rows": [["Parameter", "Requirement"], ["Insulation level", "shall comply with IEC 60076-3"], ["Noise level", "≤ 65 dB(A)"]]}
    candidates = extract_rule_candidates([_block("Parameter | Requirement\n...", kind="table", table=table)])
    assert [candidate["quote"] for candidate in candidates] == ["Insulation level | shall comply with IEC 60076-3"]


def test_rule_hits_are_block_level_and_skip_running_headers():
    blocks = [_block("Copyright", kind="header_footer", index=1), _block("投标人须提供铭牌。", index=2), _block("Scope of supply", index=3)]
    assert rule_hit_block_ids(blocks) == {"b0002"}
    assert [candidate["block_ids"] for candidate in extract_rule_candidates(blocks)] == [["b0002"]]
