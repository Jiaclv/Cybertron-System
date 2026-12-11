"""证据条目：录入、列表、读取、撤销，以及"这条证据此刻能不能作为依据"的确定性判断。

两类证据共用同一种判断（inapplicable_reason）：证据条目（evidence_items，引用写成 evidence:<id>）和作为历史证据的已批准需求
（不复制，直接引用需求行，写成 requirement:<id>）。已批准的需求自动成为证据，没有单独的录入接口。

证据条目创建后不可修改，只能撤销：被建议引用过的证据要保持可追溯，要更正就新建一条再撤销旧的。撤销时删掉它的全文索引行和向量行，
所以撤销之后检索立即不再返回它。让引用它的建议失效的编排不在这里（见 compliance.revoke_evidence）：本模块不导入 compliance，避免循环导入。
"""
from __future__ import annotations

import json
import sqlite3
import struct
import uuid
from datetime import datetime

from ..db import REQUIREMENT_SELECT, connect, now, transaction
from ..embeddings import get_provider
from .extraction_runs import _search_text
from .retrieval import fts_content

EVIDENCE_KINDS = ("product_data", "standard_clause", "price", "delivery", "regulation", "performance", "product_version")
# 日期敏感类别：价格、交期、法规、性能、产品版本。这些证据必须带适用范围和生效日期才能作为依据。
DATE_SENSITIVE_KINDS = frozenset({"price", "delivery", "regulation", "performance", "product_version"})
# 需求的类别属于这四个之一时，它引用的每一条证据都必须带适用范围和生效日期。这是"价格、交期、法规、性能四类需求要看有日期、
# 有范围的证据"的保守代理（需求一侧没有这四个类别），可能把没有日期的证据判成不适用。
DATE_SENSITIVE_CATEGORIES = frozenset({"性能参数", "标准与认证", "交付与验收", "商务与合同"})
HISTORICAL_KIND = "historical_requirement"
EVIDENCE_REF, REQUIREMENT_REF = "evidence:", "requirement:"
KIND_LABELS = {
    HISTORICAL_KIND: "历史需求", "product_data": "产品资料", "standard_clause": "标准条目", "price": "价格",
    "delivery": "交期", "regulation": "法规", "performance": "性能", "product_version": "产品版本",
}

REVOKED_REASON = "证据已撤销，不能作为依据"
UNAPPROVED_REASON = "历史需求已不再批准，不能作为依据"
MISSING_SCOPE_REASON = "缺少适用范围或日期，不能作为依据"
CATEGORY_DATE_REASON = "这类需求引用的证据必须带适用范围和日期，不能作为依据"
DELETED_REASON = "证据已删除，不能作为依据"


class EvidenceError(Exception):
    """证据操作没法完成。status 是接口应该返回的 HTTP 状态，message 是给使用者看的中文说明。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def day_of(value) -> str | None:
    """一个日期或时间戳的日期部分，用来和"今天"（本地日期）比较。

    证据条目的生效、失效日期本来就是 YYYY-MM-DD；历史需求的生效时间是批准时间，按 UTC 记、带时区：先换算成本地时间再取日期，
    否则本地时间刚过午夜而 UTC 还是前一天（或反过来）的那几个小时里，刚批准的需求会被判成"还没生效"或"已经过期"。
    """
    if not value:
        return None
    if len(value) == 10:
        return value
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return value[:10]
    return (stamp.astimezone() if stamp.tzinfo is not None else stamp).date().isoformat()


def scope_of(raw) -> dict:
    """scope_json 列读成对象；列里是空、字面的 null 或别的类型时都按空对象返回。"""
    value = json.loads(raw) if raw else {}
    return value if isinstance(value, dict) else {}


def evidence_search_text(item) -> str:
    """证据条目的检索文本：标题、换行、正文拼起来。全文索引列写它的 fts_content(...)，向量按它本身算。"""
    return f"{item['title']}\n{item['content']}"


def evidence_from_row(row) -> dict:
    item = dict(row)
    item["scope"] = scope_of(item.pop("scope_json"))
    return item


def create_evidence(payload: dict) -> dict:
    """录入一条证据：证据表、全文索引、向量三张表在一个事务里写入，另写一条审计。

    向量在事务之外算：算不出来时异常原样冒出（接口转成 503），此时三张表一行都没写，也没有审计。
    """
    provider = get_provider()
    search_text = evidence_search_text(payload)
    vector = provider.embed([search_text])[0]
    evidence_id, timestamp = str(uuid.uuid4()), now()
    with transaction() as conn:
        conn.execute(
            "INSERT INTO evidence_items(id, kind, title, content, source_ref, scope_json, valid_from, valid_until, version, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (evidence_id, payload["kind"], payload["title"], payload["content"], payload["source_ref"], json.dumps(payload["scope"], ensure_ascii=False), payload["valid_from"], payload["valid_until"], payload["version"], timestamp),
        )
        conn.execute("INSERT INTO evidence_fts(evidence_id, content) VALUES(?,?)", (evidence_id, fts_content(search_text)))
        conn.execute(
            "INSERT INTO evidence_embeddings(evidence_id, provider, model, dimension, vector) VALUES(?,?,?,?,?)",
            (evidence_id, provider.provider, provider.model, provider.dimension, struct.pack(f"{len(vector)}f", *vector)),
        )
        conn.execute(
            "INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL,'evidence_created',?,?)",
            (json.dumps({"evidence_id": evidence_id, "kind": payload["kind"], "title": payload["title"], "source_ref": payload["source_ref"], "valid_from": payload["valid_from"], "valid_until": payload["valid_until"]}, ensure_ascii=False), timestamp),
        )
    with connect() as conn:
        return get_evidence(conn, evidence_id)


def list_evidence(conn: sqlite3.Connection, kind: str = "", include_revoked: bool = False) -> list[dict]:
    """证据条目，最新在前。默认不含已撤销的。"""
    clauses, params = [], []
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    if not include_revoked:
        clauses.append("revoked_at IS NULL")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(f"SELECT * FROM evidence_items{where} ORDER BY created_at DESC, rowid DESC", params).fetchall()
    return [evidence_from_row(row) for row in rows]


def get_evidence(conn: sqlite3.Connection, evidence_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM evidence_items WHERE id = ?", (evidence_id,)).fetchone()
    return evidence_from_row(row) if row is not None else None


def revoke_in(conn: sqlite3.Connection, evidence_id: str, reason: str, timestamp: str) -> dict:
    """在一个已经打开的写事务里撤销证据：改行、删掉它的全文索引行和向量行、写审计。返回撤销后的证据对象。

    证据不存在是 404，已经撤销过的是 409（不能重复撤销）。调用方在同一个事务里让引用它的建议失效。
    """
    row = conn.execute("SELECT * FROM evidence_items WHERE id = ?", (evidence_id,)).fetchone()
    if row is None:
        raise EvidenceError(404, "证据不存在")
    if row["revoked_at"] is not None:
        raise EvidenceError(409, "证据已撤销，不能重复撤销")
    conn.execute("UPDATE evidence_items SET revoked_at = ?, revoke_reason = ? WHERE id = ?", (timestamp, reason, evidence_id))
    # 撤销之后检索立即不再返回它：全文索引行和向量行都删掉，查询一侧也排除已撤销的。
    conn.execute("DELETE FROM evidence_fts WHERE evidence_id = ?", (evidence_id,))
    conn.execute("DELETE FROM evidence_embeddings WHERE evidence_id = ?", (evidence_id,))
    conn.execute(
        "INSERT INTO audit_events(requirement_id, action, detail, created_at) VALUES(NULL,'evidence_revoked',?,?)",
        (json.dumps({"evidence_id": evidence_id, "kind": row["kind"], "title": row["title"], "reason": reason}, ensure_ascii=False), timestamp),
    )
    return evidence_from_row(conn.execute("SELECT * FROM evidence_items WHERE id = ?", (evidence_id,)).fetchone())


def load_item(conn: sqlite3.Connection, ref: str) -> dict | None:
    """一个证据引用此刻的对象（证据条目，或作为历史证据的需求），两种证据是同一种形状。

    找不到返回 None：证据条目或需求已被删除，或者引用的写法不认识。已撤销的证据条目照样返回，由 inapplicable_reason 判它不适用。
    """
    kind, _, identifier = ref.partition(":")
    if kind == "evidence" and identifier:
        row = conn.execute("SELECT * FROM evidence_items WHERE id = ?", (identifier,)).fetchone()
        if row is None:
            return None
        item = evidence_from_row(row)
        return {
            "ref": ref, "kind": item["kind"], "title": item["title"], "text": item["content"], "source_ref": item["source_ref"], "scope": item["scope"],
            "valid_from": item["valid_from"], "valid_until": item["valid_until"], "version": item["version"], "revoked_at": item["revoked_at"],
        }
    if kind == "requirement" and identifier:
        row = conn.execute(REQUIREMENT_SELECT + " WHERE r.id = ?", (identifier,)).fetchone()
        if row is None:
            return None
        return {
            "ref": ref, "kind": HISTORICAL_KIND, "title": row["normalized_text"],
            # 正文是原文加规范化文本，与这条需求的全文索引、向量用的是同一段文本
            "text": _search_text({"quote": row["original_text"], "requirement_text": row["normalized_text"]}),
            "source_ref": f"{row['document_name']} · {row['source_locator']}", "scope": {"来源文档": row["document_name"]},
            "valid_from": row["approved_at"], "valid_until": None, "version": f"修订 {row['revision']}", "workflow_state": row["workflow_state"],
        }
    return None


def state_reason(item: dict, today: str) -> str | None:
    """只看证据此刻的状态，与需求的类别无关：已撤销、不再批准、已过期、还没生效。适用返回 None。"""
    if item.get("revoked_at"):
        return REVOKED_REASON
    if item.get("kind") == HISTORICAL_KIND and item.get("workflow_state") != "approved":
        return UNAPPROVED_REASON
    valid_until = day_of(item.get("valid_until"))
    if valid_until and valid_until < today:
        return f"证据已失效（有效期至 {valid_until}），不能作为依据"
    valid_from = day_of(item.get("valid_from"))
    if valid_from and valid_from > today:
        return f"证据自 {valid_from} 起生效，不能作为依据"
    return None


def inapplicable_reason(item: dict, requirement_category: str | None, today: str) -> str | None:
    """这条证据能不能作为这条需求的依据（确定性的判断，是门 C 的一部分）。None 表示适用；否则返回以"，不能作为依据"结尾的原因。

    顺序固定：已撤销；历史需求已不再批准；已过期；还没生效；日期敏感类别的证据缺适用范围或生效日期；
    需求属于日期敏感的类别而证据缺适用范围或生效日期。
    适用范围与需求是否匹配（型号、地区）不做自动判断：需求一侧没有这些字段，由人看着界面上列出的范围判断。
    """
    reason = state_reason(item, today)
    if reason is not None:
        return reason
    missing_scope_or_date = not item.get("scope") or not item.get("valid_from")
    if item.get("kind") in DATE_SENSITIVE_KINDS and missing_scope_or_date:
        return MISSING_SCOPE_REASON
    if requirement_category in DATE_SENSITIVE_CATEGORIES and missing_scope_or_date:
        return CATEGORY_DATE_REASON
    return None


def current_reason(conn: sqlite3.Connection, ref: str, requirement_category: str | None, date: str) -> str | None:
    """一个证据引用此刻对这条需求能不能作为依据：与生成建议时是同一个确定性判断，用的是需求此刻的类别。

    None 表示可以；否则是不能作为依据的原因。被引用的证据条目或需求已被删除也算不能。需要按"此刻"复核的三个地方都用它：
    提交建议之前（模型调用期间证据可能变了）、人工接受建议的时候（生成之后证据可能过了失效日期，或者需求的类别被改了）、
    读建议的时候（告诉界面哪些被引用的证据已经不能用了）。
    """
    item = load_item(conn, ref)
    return DELETED_REASON if item is None else inapplicable_reason(item, requirement_category, date)
