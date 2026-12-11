"""一次抽取运行：规则通道、LLM 通道（经校验门）、合并与落库。

模式：
- rules：只用规则候选；
- llm：只用通过校验的 LLM 建议，规则命中但未覆盖的片段只统计不生成（A/B 对照用）；
- hybrid：LLM 建议为主，规则命中而 LLM 未覆盖的片段作为"需复核"候选进入人工队列。
重跑只新增、不修改已有需求行；相同引文映射到已有需求，人工评审状态不受影响。
同一句话换了引文范围（去重不上）时会作为新的待评审候选再出现一次：它带着"需复核"标记，原因里写明与此前哪条需求文本相同。

分两步：plan_extraction 算出全部候选（规则、模型调用、合并安全网、去重、向量），commit_extraction 在一个事务里落库。
没有自动降级：需要模型而没有模型、或任何一个单元调用失败，都抛 AnalysisError，不写任何表，模式不变。
要走规则通道只能显式选择 rules。
候选经统一接口产出（见 extractors）：规则通道和模型通道给出同一种候选。重跑只新增候选，人工改过的候选和已批准需求在重跑时不动。
"""
from __future__ import annotations

import json
import struct
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import httpx

from ..db import connect, now, sync_suggestion_decisions, transaction
from ..embeddings import get_provider
from ..embeddings.base import EmbeddingProvider
from ..jobs import ERROR_LIMIT, NO_BLOCKS_TEXT, NOT_CONFIGURED_JOB, AnalysisError, clip
from ..llm.base import LLMProvider
from ..taxonomy import TAXONOMY_VERSION
from .document_model import Block
from .extraction import RULES_VERSION
from .extractors import ExtractionContext, ExtractorResult, LLMExtractor, RequirementCandidate, RuleExtractor
from .llm_extraction import PROMPT_VERSION, normalize_for_match, unit_chars
from .retrieval import fts_content

MODES = ("rules", "llm", "hybrid")
SKIPPED_KINDS = {"header_footer", "image_only_page"}

REQUIREMENT_COLUMNS = (
    "id, document_id, source_locator, original_text, normalized_text, category, discipline, mandatory, risk, compliance_status, workflow_state, owner, review_note, revision, "
    "extraction_method, created_at, updated_at, block_ids_json, page, source, suggestion_id, run_id, needs_review, review_reason, modality, risk_type, risk_reason, confidence, model, prompt_version, "
    "parameters_json, standards_json, uncertainty_reason, human_edited"
)
SUGGESTION_COLUMNS = (
    "id, run_id, document_id, source, block_ids_json, quote, requirement_text, mandatory, modality, category, discipline, risk, risk_type, risk_reason, confidence, context, "
    "validation_status, validation_errors, needs_review, review_reason, requirement_id, model, prompt_version, created_at, "
    "parameters_json, standards_json, uncertainty_reason, decision, decided_at"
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


def _reappearance_reason(candidate: dict, same_text: list) -> str:
    """同一句话换了引文范围重新出现时的复核原因：此前驳回过的先说，其次是不再待评审的；候选原有的复核原因（模型标注不确定、安全网）留在前面。"""
    states = {row["workflow_state"] for row in same_text}
    if "rejected" in states:
        hint = "与此前已驳回的候选文本相同，只是引文不同：请确认是否确实要新增"
    elif states & {"approved", "in_review"}:
        hint = "文本与已批准或评审中的需求相同，只是引文不同：请确认是否重复"
    else:
        hint = "文本与已有待评审候选相同，只是引文不同：请确认是否重复"
    return f"{candidate['review_reason']}；{hint}" if candidate.get("review_reason") else hint


def _suggestion_values(run_id: str, document_id: str, candidate: dict, requirement_id: str | None, status: str, errors: list[str], timestamp: str) -> tuple:
    # confidence 列保留，新写入的候选一律写 NULL。新建的建议行的决定先是 pending，提交时按运行对齐一次（见 commit_extraction）。
    return (
        str(uuid.uuid4()), run_id, document_id, candidate["source"], json.dumps(candidate["block_ids"]), candidate["quote"], candidate.get("requirement_text", ""),
        int(bool(candidate["mandatory"])), candidate.get("modality"), candidate.get("category"), candidate.get("discipline"), candidate.get("risk"), candidate.get("risk_type"), candidate.get("risk_reason"),
        candidate.get("confidence"), candidate.get("context"), status, json.dumps(errors, ensure_ascii=False), int(bool(candidate.get("needs_review"))), candidate.get("review_reason"), requirement_id,
        candidate.get("model") or None, candidate.get("prompt_version"), timestamp,
        json.dumps(candidate.get("parameters") or [], ensure_ascii=False), json.dumps(candidate.get("standards") or [], ensure_ascii=False), candidate.get("uncertainty_reason"), "pending", None,
    )


@dataclass
class ExtractionPlan:
    """算好但还没有写入的一次抽取。提交阶段只做落库：不再调用模型，也不改任何判定。"""

    blocks: list[Block]
    document_id: str
    mode: str
    used_model: str
    parser_version: str
    llm_result: ExtractorResult | None
    llm_candidates: list[RequirementCandidate]
    uncovered_blocks: list[str]
    rule_candidates: list[dict]
    hit_ids: set[str]
    rule_added: int
    rule_ignored: int
    safety_blocks: set[str] = field(default_factory=set)
    fresh: list[tuple[dict, list[float]]] = field(default_factory=list)
    duplicates: list[tuple[dict, str]] = field(default_factory=list)
    flagged_existing: list[tuple[str, str, int]] = field(default_factory=list)  # (需求 id, 复核原因, 读到它时的修订号)
    verdicts: dict[str, str] = field(default_factory=dict)
    provider: EmbeddingProvider | None = None
    run_id: str = ""
    timestamp: str = ""
    stats: dict = field(default_factory=dict)


def run_extraction(blocks: list[Block], document_id: str, mode: str = "hybrid", llm: LLMProvider | None = None, parser_version: str = "", *, job=None, document_name: str = "") -> dict:
    """不走任务的同步路径：算候选，然后立刻提交。job 是任务路径的运行器（见 extraction_job），同步调用时不传。"""
    return commit_extraction(plan_extraction(blocks, document_id, mode, llm, parser_version, job=job, document_name=document_name), job=job)


def plan_extraction(blocks: list[Block], document_id: str, mode: str = "hybrid", llm: LLMProvider | None = None, parser_version: str = "", *, job=None, document_name: str = "") -> ExtractionPlan:
    """算出这次抽取的全部候选，不写任何表。job 不为 None 时单元由它调用（并发、预算、取消），向量算不出来转成明确的任务失败。"""
    effective = mode if mode in MODES else "hybrid"
    context = ExtractionContext(blocks, document_id, document_name, unit_chars(), job)
    rule_result = RuleExtractor().extract(context)
    llm_result = None
    used_model = ""
    if effective in {"llm", "hybrid"} and llm is None:
        # 没有自动降级：需要模型而没有模型就明确失败。要走规则通道只能显式选择 rules。
        raise AnalysisError("llm_not_configured", NOT_CONFIGURED_JOB)
    if llm is not None and effective in {"llm", "hybrid"}:
        used_model = llm.model
        llm_result = LLMExtractor(llm).extract(context)
        if not llm_result.ok:
            if not llm_result.errors:  # 一个单元都没有（没有可送入模型的文本）
                raise AnalysisError("no_blocks", NO_BLOCKS_TEXT)
            # 任何一个单元失败，整次失败：llm 和 hybrid 一视同仁，模式不变，不写任何表。
            first = min(llm_result.errors, key=lambda item: item["unit"])
            raise AnalysisError("llm_call_failed", clip(f"第 {first['unit'] + 1} 个单元调用失败：{first['error']}", ERROR_LIMIT))
    warnings: list[str] = []

    llm_candidates = llm_result.candidates if llm_result else []
    hit_ids = rule_result.hit_blocks
    quotes_by_block: dict[str, list[str]] = defaultdict(list)
    for item in llm_candidates:
        for block_id in item.block_ids:
            quotes_by_block[block_id].append(normalize_for_match(item.quote))
    uncovered_blocks = sorted(hit_ids - set(quotes_by_block))
    candidates: list[dict] = [item.as_record() for item in llm_candidates]
    rule_candidates = [item.as_record() for item in rule_result.candidates]
    rule_added = rule_ignored = 0
    safety_blocks: set[str] = set()
    for candidate in rule_candidates:
        if llm_result is not None and _covered(candidate["quote"], quotes_by_block[candidate["block_ids"][0]]):
            continue
        if llm_result is None:
            candidates.append(candidate)
        elif effective == "hybrid":
            candidate.update({"needs_review": True, "review_reason": "规则命中但 LLM 未抽取，请复核是否漏抽", "context": None, "extraction_method": f"规则候选 {RULES_VERSION} · LLM 未覆盖，需复核"})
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
        existing_rows = conn.execute("SELECT id, original_text, normalized_text, workflow_state FROM requirements WHERE document_id = ? ORDER BY rowid", (document_id,)).fetchall()
    existing_by_key = {_candidate_key({"quote": row["original_text"], "requirement_text": row["normalized_text"]}): row["id"] for row in existing_rows}
    existing_by_quote: dict[str, list[str]] = defaultdict(list)
    for row in existing_rows:
        existing_by_quote[normalize_for_match(row["original_text"])].append(row["id"])
    fresh: list[tuple[dict, list[float]]] = []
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
    # 重跑时引文范围一变（例如模型引用了整个块），同一句话就去重不上，会作为一条新的待评审候选再出现一次。
    # 这不算重复，也不替人决定去留：新候选照常新增，但带上"需复核"标记并写明原因——此前驳回过的尤其要提醒。
    existing_by_text: dict[str, list] = defaultdict(list)
    for row in existing_rows:
        existing_by_text[normalize_for_match(row["normalized_text"])].append(row)
    for candidate, _ in fresh:
        quote_key = normalize_for_match(candidate["quote"])
        same_text = [row for row in existing_by_text[normalize_for_match(candidate["requirement_text"])] if normalize_for_match(row["original_text"]) != quote_key]
        if same_text:
            candidate["needs_review"] = True
            candidate["review_reason"] = _reappearance_reason(candidate, same_text)
    # 安全网命中却与已有候选重复时，给尚未评审的已有需求打上"需复核"标记；不触碰人工评审字段。
    # 这里读到的只是候选，连同此刻的修订号：从现在到提交之间（算向量的那次调用）这条需求可能被评审员保存过，
    # 提交事务里只给状态和修订号都没变的打标记。
    safety_duplicates = [(target, candidate["review_reason"]) for candidate, target in duplicates if candidate.get("needs_review")]
    with connect() as conn:
        flaggable = {row["id"]: row["revision"] for row in conn.execute(f"SELECT id, revision FROM requirements WHERE workflow_state = 'pending' AND needs_review = 0 AND id IN ({','.join('?' * len(safety_duplicates))})", [identifier for identifier, _ in safety_duplicates])} if safety_duplicates else {}
    flagged_existing = [(identifier, reason, flaggable[identifier]) for identifier, reason in safety_duplicates if identifier in flaggable]

    # 向量在事务之外计算。任务路径下算不出来就是明确的失败：这时还没有写入任何数据。
    texts = [_search_text(candidate) for candidate, _ in fresh]
    try:
        provider = get_provider()
        vectors = provider.embed(texts) if fresh else []
    except (httpx.HTTPError, ValueError) as exc:
        if job is not None:
            raise AnalysisError("embedding_unavailable", f"向量计算失败，未写入任何数据：{type(exc).__name__}") from exc
        raise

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

    attempted = llm_result if llm_result is not None else ExtractorResult()
    stats = {
        "blocks": len(blocks),
        "eligible_blocks": sum(1 for verdict in verdicts.values() if verdict not in {"skipped", "needs_ocr"}),
        "verdicts": dict(Counter(verdicts.values())),
        "units": attempted.units,
        "units_skipped": len(llm_result.skipped) if llm_result else 0,
        "llm_calls": attempted.calls,
        "llm_errors": attempted.errors,
        "llm_accepted": len(llm_candidates),
        "llm_rejected": len(llm_result.rejected) if llm_result else 0,
        "rejected_by_reason": dict(Counter(item.errors[0].split(":")[0] for item in llm_result.rejected)) if llm_result else {},
        "rule_candidates": len(rule_candidates),
        "rule_hit_blocks": len(hit_ids),
        "rule_hits_uncovered_blocks": uncovered_blocks,
        "rule_candidates_added": rule_added,
        "rule_hits_ignored": rule_ignored,
        "requirements_created": len(fresh),
        "duplicates_existing": len(duplicates),
        "needs_review": sum(1 for candidate, _ in fresh if candidate.get("needs_review")),  # 含模型标注不确定的候选
        "needs_review_flagged_existing": len(flagged_existing),
        "prompt_tokens": attempted.prompt_tokens,
        "completion_tokens": attempted.completion_tokens,
        "elapsed_ms": attempted.elapsed_ms,
        "warnings": warnings,
    }
    return ExtractionPlan(
        blocks=blocks, document_id=document_id, mode=effective, used_model=used_model, parser_version=parser_version, llm_result=llm_result,
        llm_candidates=llm_candidates, uncovered_blocks=uncovered_blocks, rule_candidates=rule_candidates, hit_ids=hit_ids, rule_added=rule_added, rule_ignored=rule_ignored,
        safety_blocks=safety_blocks, fresh=[(candidate, vector) for (candidate, _), vector in zip(fresh, vectors)], duplicates=duplicates,
        flagged_existing=flagged_existing, verdicts=verdicts, provider=provider, run_id=str(uuid.uuid4()), timestamp=now(), stats=stats,
    )


def commit_extraction(plan: ExtractionPlan, *, job=None) -> dict:
    """把计划写入：一个事务里写运行记录、块判定、建议、需求、全文索引和向量，业务数据只在这里落库。

    job 不为 None 时，事务开头重读任务状态：任务已请求取消、已不存在或已被别的实例结束，就抛 JobStopped，整个事务回滚，
    这里不做任何转换（收尾只由 run_job 做）；全部写完之后在同一个事务里把任务置为待评审。
    """
    llm_result = plan.llm_result
    run_id, timestamp, document_id = plan.run_id, plan.timestamp, plan.document_id
    job_id = job.job_id if job is not None else None
    block_index = {block.block_id: block for block in plan.blocks}
    with transaction() as conn:
        if job is not None:
            job.guard_commit(conn)
        # 给已有需求打"需复核"标记之前，在同一个写事务里再核对一次：算完可打标记的候选之后要算一次向量
        # （任务路径下可能是一次远程调用），这段时间里评审员可能已经批准、复核或保存过这条需求，动过的一律不再改。
        # 影响行数才是真正打了标记的条数：运行统计和审计按它算，不按计划阶段算出来的数。
        flagged_now = conn.executemany(
            "UPDATE requirements SET needs_review = 1, review_reason = ? WHERE id = ? AND revision = ? AND workflow_state = 'pending' AND needs_review = 0",
            [(reason, identifier, revision) for identifier, reason, revision in plan.flagged_existing],
        ).rowcount if plan.flagged_existing else 0
        plan.stats["needs_review_flagged_existing"] = flagged_now
        conn.execute(
            "INSERT INTO extraction_runs(id, document_id, mode, status, llm_configured, model, prompt_version, parser_version, taxonomy_version, stats_json, job_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, document_id, plan.mode, "completed", int(bool(plan.used_model)), plan.used_model or None, PROMPT_VERSION if plan.used_model else None, plan.parser_version, TAXONOMY_VERSION, json.dumps(plan.stats, ensure_ascii=False), job_id, timestamp),
        )
        conn.executemany("INSERT INTO block_verdicts(run_id, block_id, verdict) VALUES(?,?,?)", [(run_id, block_id, verdict) for block_id, verdict in plan.verdicts.items()])
        if llm_result:
            conn.executemany(SUGGESTION_INSERT, [_suggestion_values(run_id, document_id, {**item.raw, "source": "llm", "context": ""}, None, "rejected", item.errors, timestamp) for item in llm_result.rejected])
        for candidate, vector in plan.fresh:
            first = block_index[candidate["block_ids"][0]]
            locator = f"第 {first.page} 页 · 块 {first.index}" if first.page else f"块 {first.index}"
            requirement_id, suggestion_id = str(uuid.uuid4()), str(uuid.uuid4())
            conn.execute(REQUIREMENT_INSERT, (
                requirement_id, document_id, locator, candidate["quote"], candidate["requirement_text"], candidate["category"], candidate["discipline"], int(bool(candidate["mandatory"])), candidate["risk"],
                "unknown", "pending", "", "", 1, candidate["extraction_method"], timestamp, timestamp, json.dumps(candidate["block_ids"]), first.page, candidate["source"], suggestion_id, run_id,
                int(bool(candidate.get("needs_review"))), candidate.get("review_reason"), candidate.get("modality"), candidate.get("risk_type"), candidate.get("risk_reason"), candidate.get("confidence"), candidate.get("model") or None, candidate.get("prompt_version"),
                json.dumps(candidate.get("parameters") or [], ensure_ascii=False), json.dumps(candidate.get("standards") or [], ensure_ascii=False), candidate.get("uncertainty_reason"), 0,
            ))
            conn.execute("INSERT INTO requirements_fts(requirement_id, content) VALUES(?,?)", (requirement_id, fts_content(_search_text(candidate))))
            conn.execute("INSERT INTO embeddings(requirement_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)", (requirement_id, plan.provider.provider, plan.provider.model, plan.provider.dimension, struct.pack(f"{len(vector)}f", *vector)))
            conn.execute(SUGGESTION_INSERT, _suggestion_values(run_id, document_id, candidate, requirement_id, "accepted", [], timestamp))
        for candidate, target in plan.duplicates:
            conn.execute(SUGGESTION_INSERT, _suggestion_values(run_id, document_id, candidate, target, "accepted", [], timestamp))
        # 建议行都写完之后对齐一次决定：与已决定需求重复的新建议行继承那条需求的决定（不另记时间），待评审的不动。
        sync_suggestion_decisions(conn, run_id=run_id)
        conn.execute("UPDATE documents SET requirement_count = (SELECT COUNT(*) FROM requirements WHERE document_id = ?), last_run_id = ? WHERE id = ?", (document_id, run_id, document_id))
        conn.execute(
            "INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL,'extraction_run',?,?)",
            (json.dumps({"run_id": run_id, "mode": plan.mode, "model": plan.used_model or None, "created": len(plan.fresh), "duplicates": len(plan.duplicates), "llm_accepted": len(plan.llm_candidates), "llm_rejected": plan.stats["llm_rejected"], "needs_review": plan.stats["needs_review"] + flagged_now, "job_id": job_id}, ensure_ascii=False), timestamp),
        )
        if job is not None:
            job.finish(conn, run_id, {"run_id": run_id, "requirements_created": len(plan.fresh), "duplicates_existing": len(plan.duplicates), "needs_review": plan.stats["needs_review"]})
    return {"run_id": run_id, "mode": plan.mode, "status": "completed", "stats": plan.stats, "requirements_created": len(plan.fresh)}
