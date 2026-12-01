"""一次抽取运行：规则通道、LLM 通道（经校验门）、合并与落库。

模式：
- rules：只用规则候选；
- llm：只用通过校验的 LLM 建议，规则命中但未覆盖的片段只统计不生成（A/B 对照用）；
- hybrid：LLM 建议为主，规则命中而 LLM 未覆盖的片段作为"需复核"候选进入人工队列。
重跑只新增、不修改已有需求行；相同引文映射到已有需求，人工评审状态不受影响。
"""
from __future__ import annotations

import json
import os
import struct
import uuid
from collections import Counter, defaultdict

from ..db import connect, now, transaction
from ..embeddings import get_provider
from ..llm.base import LLMProvider
from ..taxonomy import TAXONOMY_VERSION
from .document_model import Block
from .extraction import RULES_VERSION, extract_rule_candidates, rule_hit_block_ids
from .llm_extraction import DEFAULT_UNIT_CHARS, PROMPT_VERSION, extract_with_llm, normalize_for_match
from .retrieval import fts_content

MODES = ("rules", "llm", "hybrid")
SKIPPED_KINDS = {"header_footer", "image_only_page"}

REQUIREMENT_COLUMNS = (
    "id, document_id, source_locator, original_text, normalized_text, category, discipline, mandatory, risk, compliance_status, workflow_state, owner, review_note, revision, "
    "extraction_method, created_at, updated_at, block_ids_json, page, source, suggestion_id, run_id, needs_review, review_reason, modality, risk_type, risk_reason, confidence, model, prompt_version"
)
SUGGESTION_COLUMNS = (
    "id, run_id, document_id, source, block_ids_json, quote, requirement_text, mandatory, modality, category, discipline, risk, risk_type, risk_reason, confidence, context, "
    "validation_status, validation_errors, needs_review, review_reason, requirement_id, model, prompt_version, created_at"
)
REQUIREMENT_INSERT = f"INSERT INTO requirements({REQUIREMENT_COLUMNS}) VALUES({','.join('?' * len(REQUIREMENT_COLUMNS.split(',')))})"
SUGGESTION_INSERT = f"INSERT INTO requirement_suggestions({SUGGESTION_COLUMNS}) VALUES({','.join('?' * len(SUGGESTION_COLUMNS.split(',')))})"


def blocks_from_rows(rows: list[dict]) -> list[Block]:
    return [Block(block_id=row["id"], index=row["idx"], page=row["page"], kind=row["kind"], text=row["text"], level=row["level"], bbox=tuple(row["bbox"]) if row.get("bbox") else None, table=row.get("table"), page_estimated=bool(row["page_estimated"]), needs_ocr=bool(row["needs_ocr"])) for row in rows]


def _covered(fragment: str, quotes: list[str]) -> bool:
    """片段级覆盖判断：块级覆盖会掩盖同一块里被漏掉的其他句子。"""
    normalized = normalize_for_match(fragment)
    return any(normalized in quote or quote in normalized for quote in quotes)


def _candidate_key(candidate: dict) -> str:
    return normalize_for_match(candidate["quote"]) + "\x1f" + normalize_for_match(candidate["requirement_text"])


def _search_text(candidate: dict) -> str:
    """检索与向量化使用的文本：规范化文本与引文不同时合并两者。入库与重建索引共用这一规则。"""
    quote, text = candidate["quote"], candidate["requirement_text"]
    return quote if normalize_for_match(quote) == normalize_for_match(text) else f"{quote} {text}"


def _suggestion_values(run_id: str, document_id: str, candidate: dict, requirement_id: str | None, status: str, errors: list[str], timestamp: str) -> tuple:
    return (
        str(uuid.uuid4()), run_id, document_id, candidate["source"], json.dumps(candidate["block_ids"]), candidate["quote"], candidate.get("requirement_text", ""),
        int(bool(candidate["mandatory"])), candidate.get("modality"), candidate.get("category"), candidate.get("discipline"), candidate.get("risk"), candidate.get("risk_type"), candidate.get("risk_reason"),
        candidate.get("confidence"), candidate.get("context"), status, json.dumps(errors, ensure_ascii=False), int(bool(candidate.get("needs_review"))), candidate.get("review_reason"), requirement_id,
        candidate.get("model") or None, candidate.get("prompt_version"), timestamp,
    )


def run_extraction(blocks: list[Block], document_id: str, mode: str = "hybrid", llm: LLMProvider | None = None, parser_version: str = "") -> dict:
    warnings: list[str] = []
    effective = mode if mode in MODES else "hybrid"
    if effective in {"llm", "hybrid"} and llm is None:
        warnings.append("LLM 未配置：本次只使用规则通道，隐含义务和表格参数可能漏抽。")
        effective = "rules"
    rule_candidates = extract_rule_candidates(blocks)
    hit_ids = rule_hit_block_ids(blocks)
    llm_result = None
    if llm is not None and effective in {"llm", "hybrid"}:
        llm_result = extract_with_llm(blocks, llm, int(os.getenv("CYBERTRON_LLM_UNIT_CHARS", str(DEFAULT_UNIT_CHARS))), int(os.getenv("CYBERTRON_LLM_MAX_UNITS", "500")))
        if not llm_result.ok:
            if effective == "llm":
                return _record_failed(blocks, document_id, effective, llm, parser_version, llm_result, warnings)
            warnings.append(f"LLM 调用全部失败，已退回规则通道：{llm_result.errors[0]['error'] if llm_result.errors else '未知错误'}")
            llm_result = None
            effective = "rules"
        elif llm_result.errors:
            warnings.append(f"{len(llm_result.errors)} 个片段 LLM 调用失败，这些片段只保留规则候选")
        if llm_result is not None and llm_result.truncated:
            warnings.append(f"达到单次运行单元上限，{len(llm_result.skipped)} 个片段未调用模型；这些片段只保留规则候选，可调大 CYBERTRON_LLM_MAX_UNITS 后重新抽取")

    accepted_llm = llm_result.accepted if llm_result else []
    quotes_by_block: dict[str, list[str]] = defaultdict(list)
    for item in accepted_llm:
        for block_id in item.raw.block_ids:
            quotes_by_block[block_id].append(normalize_for_match(item.raw.quote))
    uncovered_blocks = sorted(hit_ids - set(quotes_by_block))
    candidates: list[dict] = []
    for item in accepted_llm:
        raw = item.raw
        candidates.append({
            "source": "llm", "block_ids": raw.block_ids, "quote": raw.quote, "requirement_text": raw.requirement_text,
            "mandatory": raw.mandatory, "modality": raw.modality, "category": raw.category, "discipline": raw.discipline,
            "risk": raw.risk, "risk_type": raw.risk_type, "risk_reason": raw.risk_reason, "confidence": raw.confidence,
            "context": item.context, "model": llm.model if llm else "", "prompt_version": PROMPT_VERSION,
            "extraction_method": f"LLM 建议已通过校验 · {llm.model if llm else ''} · {PROMPT_VERSION}", "needs_review": False, "review_reason": None,
        })
    rule_added = rule_ignored = 0
    safety_blocks: set[str] = set()
    for candidate in rule_candidates:
        if llm_result is not None and _covered(candidate["quote"], quotes_by_block[candidate["block_ids"][0]]):
            continue
        if llm_result is None:
            candidate.update({"model": "", "prompt_version": None, "context": None})
            candidates.append(candidate)
        elif effective == "hybrid":
            candidate.update({"needs_review": True, "review_reason": "规则命中但 LLM 未抽取，请复核是否漏抽", "model": "", "prompt_version": None, "context": None, "extraction_method": f"规则候选 {RULES_VERSION} · LLM 未覆盖，需复核"})
            candidates.append(candidate)
            safety_blocks.update(candidate["block_ids"])
            rule_added += 1
        else:
            rule_ignored += 1

    # 去重键同时包含引文和规范化文本：一句话拆成两条需求时会共用引文，不能只看引文。
    seen: set[str] = set()
    unique: list[dict] = []
    for candidate in candidates:
        key = _candidate_key(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    with connect() as conn:
        existing_rows = conn.execute("SELECT id, original_text, normalized_text FROM requirements WHERE document_id = ? ORDER BY rowid", (document_id,)).fetchall()
    existing_by_key = {_candidate_key({"quote": row["original_text"], "requirement_text": row["normalized_text"]}): row["id"] for row in existing_rows}
    existing_by_quote: dict[str, list[str]] = defaultdict(list)
    for row in existing_rows:
        existing_by_quote[normalize_for_match(row["original_text"])].append(row["id"])
    fresh: list[tuple[dict, None]] = []
    duplicates: list[tuple[dict, str]] = []
    for candidate in unique:
        key = _candidate_key(candidate)
        quote_key = normalize_for_match(candidate["quote"])
        target = None
        if key in existing_by_key:
            target = existing_by_key[key]
            existing_by_quote[quote_key] = [identifier for identifier in existing_by_quote[quote_key] if identifier != target]
        elif existing_by_quote[quote_key]:
            # 同一段引文只认领一个已有候选：LLM 重述可以挂到规则候选上，但第二条同引文需求必须新建。
            target = existing_by_quote[quote_key].pop(0)
        if target:
            duplicates.append((candidate, target))
        else:
            fresh.append((candidate, None))
    # 安全网命中却与已有候选重复时，给尚未评审的已有需求打上"需复核"标记；不触碰人工评审字段。
    safety_duplicates = [(target, candidate["review_reason"]) for candidate, target in duplicates if candidate.get("needs_review")]
    with connect() as conn:
        flaggable = {row["id"] for row in conn.execute(f"SELECT id FROM requirements WHERE workflow_state = 'pending' AND needs_review = 0 AND id IN ({','.join('?' * len(safety_duplicates))})", [identifier for identifier, _ in safety_duplicates])} if safety_duplicates else set()
    flagged_existing = [(identifier, reason) for identifier, reason in safety_duplicates if identifier in flaggable]
    provider = get_provider()
    vectors = provider.embed([_search_text(candidate) for candidate, _ in fresh]) if fresh else []

    verdicts: dict[str, str] = {}
    for block in blocks:
        if block.kind == "image_only_page":
            verdicts[block.block_id] = "needs_ocr"
        elif block.kind in SKIPPED_KINDS or not block.text:
            verdicts[block.block_id] = "skipped"
        elif llm_result is None:
            verdicts[block.block_id] = "rule_hit" if block.block_id in hit_ids else "no_rule_hit"
        elif block.block_id in llm_result.skipped_blocks:
            verdicts[block.block_id] = "not_processed"
        elif block.block_id in safety_blocks and llm_result.verdicts.get(block.block_id) != "requirement":
            verdicts[block.block_id] = "rule_hit_uncovered"
        else:
            verdicts[block.block_id] = llm_result.verdicts.get(block.block_id, "missing")

    block_index = {block.block_id: block for block in blocks}
    run_id, timestamp = str(uuid.uuid4()), now()
    stats = {
        "blocks": len(blocks),
        "eligible_blocks": sum(1 for verdict in verdicts.values() if verdict not in {"skipped", "needs_ocr"}),
        "verdicts": dict(Counter(verdicts.values())),
        "units": llm_result.units if llm_result else 0,
        "units_skipped": len(llm_result.skipped) if llm_result else 0,
        "llm_calls": llm_result.calls if llm_result else 0,
        "llm_errors": llm_result.errors if llm_result else [],
        "llm_accepted": len(accepted_llm),
        "llm_rejected": len(llm_result.rejected) if llm_result else 0,
        "rejected_by_reason": dict(Counter(item.errors[0].split(":")[0] for item in llm_result.rejected)) if llm_result else {},
        "rule_candidates": len(rule_candidates),
        "rule_hit_blocks": len(hit_ids),
        "rule_hits_uncovered_blocks": uncovered_blocks,
        "rule_candidates_added": rule_added,
        "rule_hits_ignored": rule_ignored,
        "requirements_created": len(fresh),
        "duplicates_existing": len(duplicates),
        "needs_review": sum(1 for candidate, _ in fresh if candidate.get("needs_review")),
        "needs_review_flagged_existing": len(flagged_existing),
        "prompt_tokens": llm_result.prompt_tokens if llm_result else 0,
        "completion_tokens": llm_result.completion_tokens if llm_result else 0,
        "elapsed_ms": llm_result.elapsed_ms if llm_result else 0,
        "warnings": warnings,
    }

    with transaction() as conn:
        conn.execute(
            "INSERT INTO extraction_runs(id, document_id, mode, status, llm_configured, model, prompt_version, parser_version, taxonomy_version, stats_json, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, document_id, effective, "completed", int(llm_result is not None), llm.model if llm_result else None, PROMPT_VERSION if llm_result else None, parser_version, TAXONOMY_VERSION, json.dumps(stats, ensure_ascii=False), timestamp),
        )
        conn.executemany("INSERT INTO block_verdicts(run_id, block_id, verdict) VALUES(?,?,?)", [(run_id, block_id, verdict) for block_id, verdict in verdicts.items()])
        if llm_result:
            conn.executemany(SUGGESTION_INSERT, [_suggestion_values(run_id, document_id, {**item.raw, "source": "llm", "context": ""}, None, "rejected", item.errors, timestamp) for item in llm_result.rejected])
        for (candidate, _), vector in zip(fresh, vectors):
            first = block_index[candidate["block_ids"][0]]
            locator = f"第 {first.page} 页 · 块 {first.index}" if first.page else f"块 {first.index}"
            requirement_id, suggestion_id = str(uuid.uuid4()), str(uuid.uuid4())
            conn.execute(REQUIREMENT_INSERT, (
                requirement_id, document_id, locator, candidate["quote"], candidate["requirement_text"], candidate["category"], candidate["discipline"], int(bool(candidate["mandatory"])), candidate["risk"],
                "unknown", "pending", "", "", 1, candidate["extraction_method"], timestamp, timestamp, json.dumps(candidate["block_ids"]), first.page, candidate["source"], suggestion_id, run_id,
                int(bool(candidate.get("needs_review"))), candidate.get("review_reason"), candidate.get("modality"), candidate.get("risk_type"), candidate.get("risk_reason"), candidate.get("confidence"), candidate.get("model") or None, candidate.get("prompt_version"),
            ))
            conn.execute("INSERT INTO requirements_fts(requirement_id, content) VALUES(?,?)", (requirement_id, fts_content(_search_text(candidate))))
            conn.execute("INSERT INTO embeddings(requirement_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)", (requirement_id, provider.provider, provider.model, provider.dimension, struct.pack(f"{len(vector)}f", *vector)))
            conn.execute(SUGGESTION_INSERT, _suggestion_values(run_id, document_id, candidate, requirement_id, "accepted", [], timestamp))
        for candidate, target in duplicates:
            conn.execute(SUGGESTION_INSERT, _suggestion_values(run_id, document_id, candidate, target, "accepted", [], timestamp))
        conn.executemany("UPDATE requirements SET needs_review = 1, review_reason = ? WHERE id = ?", [(reason, identifier) for identifier, reason in flagged_existing])
        conn.execute("UPDATE documents SET requirement_count = (SELECT COUNT(*) FROM requirements WHERE document_id = ?), last_run_id = ? WHERE id = ?", (document_id, run_id, document_id))
        conn.execute(
            "INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL,'extraction_run',?,?)",
            (json.dumps({"run_id": run_id, "mode": effective, "model": llm.model if llm_result else None, "created": len(fresh), "duplicates": len(duplicates), "llm_accepted": len(accepted_llm), "llm_rejected": stats["llm_rejected"], "needs_review": stats["needs_review"] + len(flagged_existing)}, ensure_ascii=False), timestamp),
        )
    return {"run_id": run_id, "mode": effective, "status": "completed", "stats": stats, "requirements_created": len(fresh)}


def _record_failed(blocks: list[Block], document_id: str, mode: str, llm: LLMProvider | None, parser_version: str, result, warnings: list[str]) -> dict:
    run_id, timestamp = str(uuid.uuid4()), now()
    verdicts = {block.block_id: "missing" for block in blocks if block.text and block.kind not in SKIPPED_KINDS}
    error = result.errors[0]["error"] if result.errors else "模型未返回任何结果"
    stats = {"blocks": len(blocks), "eligible_blocks": len(verdicts), "verdicts": {"missing": len(verdicts)}, "units": result.units, "llm_calls": result.calls, "llm_errors": result.errors, "requirements_created": 0, "warnings": warnings}
    with transaction() as conn:
        conn.execute(
            "INSERT INTO extraction_runs(id, document_id, mode, status, llm_configured, model, prompt_version, parser_version, taxonomy_version, stats_json, error, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, document_id, mode, "failed", int(llm is not None), llm.model if llm else None, PROMPT_VERSION, parser_version, TAXONOMY_VERSION, json.dumps(stats, ensure_ascii=False), error, timestamp),
        )
        conn.executemany("INSERT INTO block_verdicts(run_id, block_id, verdict) VALUES(?,?,?)", [(run_id, block_id, "missing") for block_id in verdicts])
    return {"run_id": run_id, "mode": mode, "status": "failed", "stats": stats, "error": error}
