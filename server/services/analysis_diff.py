"""重跑差异：对比同一份文档两次抽取运行各自的输出。只读，不改动任何需求。

每次运行的输出是 requirement_suggestions 里这次运行通过校验的全部建议行：新建的和与已有需求重复的都算，被校验门拒收的不算。
比较的是两次运行各自的产出，不是需求此刻的值（人工改过的候选内容不参与）。
"""
from __future__ import annotations

import json
import sqlite3

from ..db import suggestion_from_row
from .llm_extraction import normalize_for_match

DIFF_KINDS = ("added", "removed", "modified", "reworded")
# 判定"标签变化"的字段；changes 里按这个顺序列出不同的项。
LABEL_FIELDS = ("mandatory", "modality", "category", "discipline", "risk", "risk_type", "parameters", "standards")
# 给界面看的候选对象：建议行里描述这条候选本身的字段。
CANDIDATE_KEYS = ("run_id", "source", "block_ids", "quote", "requirement_text", "mandatory", "modality", "category", "discipline", "risk", "risk_type", "model", "parameters", "standards")
DIFF_NOTE = "差异只用于对比，不改动任何需求；removed 表示本次运行没有再抽出，是否驳回由人判断。"


class DiffError(Exception):
    """差异算不出来。status 是接口应该返回的 HTTP 状态，message 是给使用者看的中文说明。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def resolve_runs(conn: sqlite3.Connection, document_id: str, base_run_id: str | None = None, target_run_id: str | None = None) -> tuple[str, str]:
    """定下要比较的两次运行，返回 (基线, 目标)。不指定时目标是最近一次完成的运行，基线是它之前最近的一次完成的运行；显式给了运行 ID 就以它为准。

    只有完成的运行才有可比的输出。旧版本会给失败的抽取也写一行运行记录（没有任何建议行）：这种不算一次运行，
    否则它会被当成"这次什么都没抽出"，基线的全部输出都算成移除，已批准的还会带上"已批准需求在本次运行中未再出现"。
    """
    order = [row["id"] for row in conn.execute("SELECT id FROM extraction_runs WHERE document_id = ? AND status = 'completed' ORDER BY created_at DESC, rowid DESC", (document_id,))]
    for identifier in (base_run_id, target_run_id):
        if identifier is not None and identifier not in order:
            if conn.execute("SELECT 1 FROM extraction_runs WHERE id = ? AND document_id = ?", (identifier, document_id)).fetchone():
                raise DiffError(409, "抽取运行没有完成，没有可比较的输出")
            raise DiffError(404, "抽取运行不存在或不属于这份文档")
    if not order:
        raise DiffError(409, "这份文档还没有抽取运行，没有可比较的基线")
    target = target_run_id or order[0]
    if base_run_id is not None:
        base = base_run_id
    elif order.index(target) + 1 < len(order):
        base = order[order.index(target) + 1]
    elif len(order) == 1:
        raise DiffError(409, "这份文档只有一次抽取运行，没有可比较的基线")
    else:
        raise DiffError(409, "目标运行之前没有更早的抽取运行，没有可比较的基线")
    if base == target:
        raise DiffError(422, "基线运行和目标运行不能是同一个")
    return base, target


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _label_changed(field: str, base: dict, target: dict) -> bool:
    """同一个标签字段两边是否不同。参数、标准号忽略键的顺序比较；可空的文字字段把空串和 None 看作相同。"""
    if field in ("parameters", "standards"):
        return _canonical(base[field]) != _canonical(target[field])
    if field in ("modality", "risk_type"):
        return (base[field] or "") != (target[field] or "")
    return base[field] != target[field]


def _text_of(row: sqlite3.Row) -> str:
    return normalize_for_match(row["requirement_text"])


def _text_order(row: sqlite3.Row) -> tuple[str, int]:
    return _text_of(row), row["seq"]


def _grouped_rows(conn: sqlite3.Connection, run_id: str) -> dict[tuple, list[sqlite3.Row]]:
    """一次运行通过校验的全部建议行，按证据键（排序后的块 ID、规范化引文）分组，组内是写入顺序。"""
    groups: dict[tuple, list[sqlite3.Row]] = {}
    rows = conn.execute("SELECT rowid AS seq, * FROM requirement_suggestions WHERE run_id = ? AND validation_status = 'accepted' ORDER BY rowid", (run_id,)).fetchall()
    for row in rows:
        groups.setdefault((tuple(sorted(json.loads(row["block_ids_json"]))), normalize_for_match(row["quote"])), []).append(row)
    return groups


def _pair(base_rows: list[sqlite3.Row], target_rows: list[sqlite3.Row]) -> tuple[list[tuple], list[sqlite3.Row], list[sqlite3.Row]]:
    """同一个证据键下的两批建议行配对，返回 (配对, 基线多出来的, 目标多出来的)。

    先配上规范化文本完全相同的；剩下的（典型的是同一句话被拆成几条、措辞又变了）按规范化文本排序后依次配对，多出来的原样返回。
    """
    unmatched = list(target_rows)
    pairs: list[tuple[sqlite3.Row, sqlite3.Row]] = []
    leftover: list[sqlite3.Row] = []
    for base_row in base_rows:
        match = next((row for row in unmatched if _text_of(row) == _text_of(base_row)), None)
        if match is None:
            leftover.append(base_row)
        else:
            unmatched.remove(match)
            pairs.append((base_row, match))
    leftover.sort(key=_text_order)
    unmatched.sort(key=_text_order)
    pairs += list(zip(leftover, unmatched))
    return pairs, leftover[len(unmatched):], unmatched[len(leftover):]


def _candidate_of(row: sqlite3.Row) -> dict:
    item = suggestion_from_row(row)
    return {"suggestion_id": item["id"], **{key: item[key] for key in CANDIDATE_KEYS}}


def _requirement_summaries(conn: sqlite3.Connection, identifiers: set[str]) -> dict[str, dict]:
    """条目关联的需求此刻的状态。需求已被删除时（建议行的 requirement_id 被置空）不会有它的条目，界面拿到的是 null。"""
    if not identifiers:
        return {}
    placeholders = ",".join("?" * len(identifiers))
    return {
        row["id"]: {"id": row["id"], "workflow_state": row["workflow_state"], "revision": row["revision"], "human_edited": bool(row["human_edited"])}
        for row in conn.execute(f"SELECT id, workflow_state, revision, human_edited FROM requirements WHERE id IN ({placeholders})", sorted(identifiers))
    }


def compute_diff(conn: sqlite3.Connection, document_id: str, base_run_id: str | None = None, target_run_id: str | None = None) -> dict:
    """两次运行的差异。items 按 added、removed、modified、reworded 分组，组内按建议行的写入顺序；两边完全相同的候选不列出，只计入 unchanged。

    每个条目带着它关联的需求此刻的状态（配对的条目看目标运行挂的那条需求）。removed 的条目关联的需求已批准时 approved_missing 为真。
    """
    base_id, target_id = resolve_runs(conn, document_id, base_run_id, target_run_id)
    base_groups, target_groups = _grouped_rows(conn, base_id), _grouped_rows(conn, target_id)
    grouped: dict[str, list[tuple[int, dict, str | None]]] = {kind: [] for kind in DIFF_KINDS}  # (写入顺序, 条目, 关联的需求 id)
    unchanged = 0
    for key in list(base_groups) + [key for key in target_groups if key not in base_groups]:
        pairs, removed, added = _pair(base_groups.get(key, []), target_groups.get(key, []))
        for base_row, target_row in pairs:
            base, target = _candidate_of(base_row), _candidate_of(target_row)
            changes = {field: [base[field], target[field]] for field in LABEL_FIELDS if _label_changed(field, base, target)}
            if changes:
                kind = "modified"
            elif _text_of(base_row) != _text_of(target_row):
                kind = "reworded"
            else:
                unchanged += 1
                continue
            grouped[kind].append((target_row["seq"], {"kind": kind, "base": base, "target": target, "changes": changes}, target_row["requirement_id"] or base_row["requirement_id"]))
        for base_row in removed:
            grouped["removed"].append((base_row["seq"], {"kind": "removed", "base": _candidate_of(base_row), "target": None, "changes": {}}, base_row["requirement_id"]))
        for target_row in added:
            grouped["added"].append((target_row["seq"], {"kind": "added", "base": None, "target": _candidate_of(target_row), "changes": {}}, target_row["requirement_id"]))
    requirements = _requirement_summaries(conn, {owner for entries in grouped.values() for _, _, owner in entries if owner})
    items = []
    for kind in DIFF_KINDS:
        for _, item, owner in sorted(grouped[kind], key=lambda entry: entry[0]):
            requirement = requirements.get(owner)
            items.append({**item, "requirement": requirement, "approved_missing": kind == "removed" and requirement is not None and requirement["workflow_state"] == "approved"})
    summary = {kind: len(grouped[kind]) for kind in DIFF_KINDS}
    summary["unchanged"] = unchanged
    return {"document_id": document_id, "base_run_id": base_id, "target_run_id": target_id, "summary": summary, "items": items, "note": DIFF_NOTE}
