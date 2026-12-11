"""真实模型冒烟：改动提示词或适配器后要运行的真实调用入口，日常检查里只有这一步需要真实调用模型。

用当前生效的配置（项目根目录的 .env，或 CYBERTRON_ENV_FILE 指定的文件）和当前抽取链路（分单元 → 调用 → 校验门 A/B），
对内置样例第一份文档做一次真实抽取。不写数据库；只发送内置样例文本；最多 MAX_CALLS 次 HTTP 请求，重试和格式修正都计入。

用法（项目根目录）：
    .venv\\Scripts\\python.exe scripts\\real_llm_smoke.py                 抽取链路
    .venv\\Scripts\\python.exe scripts\\real_llm_smoke.py --compliance     符合性建议链路

抽取模式的 stdout 只有最后一行一个 JSON 对象，字段：
    model、reasoning_effort、units、calls、elapsed_ms、prompt_tokens、completion_tokens、accepted、rejected_by_reason、warnings
过程和通过校验的建议写到 stderr：逐条"通过"、"拒收"之后另有一行"结构化字段"，统计通过的建议里带参数、带标准引用、标注不确定的条数。

--compliance 走符合性建议链路（证据重排 → 生成建议 → 校验门 C）：需求和三条证据都是脚本里自己编的文字（其中一条已过期），
不读数据库，也不发送任何已有文件。最多 MAX_CALLS_COMPLIANCE 次 HTTP 请求。报告的字段：
    stage、model、reasoning_effort、calls、elapsed_ms、prompt_tokens、completion_tokens、rerank_status、compliance_status、validation_status、validation_errors、warnings
重排通过确定性校验（applied）并且建议通过校验门 C（accepted）时退出码为 0，否则为 1。

两种模式共用：任何一次调用失败、或结果没有通过校验时退出码非 0（未配置或配置有误为 2，其余为 1），
原因也在 stderr；调用因为达到调用上限而停下时，stderr 里同时写着此前真正的失败原因。脚本连配置都读不出来时同样留下一行 JSON。
输出里不含密钥，也不含模型的思考内容。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.embeddings import load_env_file  # noqa: E402
from server.llm import get_llm, llm_status  # noqa: E402
from server.sanitize import display_url, redact_secret  # noqa: E402
from server.services import compliance  # noqa: E402
from server.services.document_model import parse_document  # noqa: E402
from server.services.llm_extraction import DEFAULT_UNIT_CHARS, PROMPT_VERSION, extract_with_llm  # noqa: E402
from server.services.sample_data import SAMPLE_DOCUMENTS  # noqa: E402

MAX_CALLS = 2
SAMPLE_INDEX = 0
REPORT_KEYS = ("model", "reasoning_effort", "units", "calls", "elapsed_ms", "prompt_tokens", "completion_tokens", "accepted", "rejected_by_reason", "warnings")
MAX_CALLS_COMPLIANCE = 3  # 重排一次、建议一次，余下一次留给重试或格式修正
COMPLIANCE_REPORT_KEYS = (
    "stage", "model", "reasoning_effort", "calls", "elapsed_ms", "prompt_tokens", "completion_tokens", "rerank_status", "compliance_status", "validation_status", "validation_errors", "warnings",
)
# 自己编的一条需求和三条证据：两条适用，一条已过期（提示词里标着"不适用"及原因，模型不应引用它）。
SMOKE_REQUIREMENT = {
    "id": "smoke-requirement-1", "category": "性能参数",
    "normalized_text": "变压器应能在 -25 ℃ 的环境温度下满负荷连续运行。", "original_text": "变压器应能在 -25 ℃ 的环境温度下满负荷连续运行。",
}


def _smoke_evidence() -> list[dict]:
    """三条自编的证据，日期相对今天：两条早已生效，一条昨天到期。"""
    past = (date.today() - timedelta(days=300)).isoformat()
    expired = (date.today() - timedelta(days=1)).isoformat()
    return [
        {"ref": "evidence:smoke-1", "kind": "product_data", "title": "S13-240 产品数据表", "source_ref": "S13-240 产品数据表 · 第 3 页", "scope": {"型号": "S13-240"}, "valid_from": past, "valid_until": None, "version": "1",
         "text": "S13-240 型变压器可在 -40 ℃ 至 +45 ℃ 的环境温度下满负荷连续运行，见本表第 3.2 节。"},
        {"ref": "evidence:smoke-2", "kind": "standard_clause", "title": "低温运行能力说明", "source_ref": "低温运行能力说明 · 第 1 页", "scope": {"电压等级": "220 kV 及以下"}, "valid_from": past, "valid_until": None, "version": "2",
         "text": "220 kV 及以下的变压器按低温运行能力说明进行设计，最低环境温度按 -25 ℃ 校核。"},
        {"ref": "evidence:smoke-3", "kind": "product_data", "title": "旧版温升试验报告", "source_ref": "旧版温升试验报告 · 第 5 页", "scope": {"型号": "S13-125"}, "valid_from": past, "valid_until": expired, "version": "1",
         "text": "S13-125 型变压器的温升试验在 -25 ℃ 环境温度下进行，结果合格。本报告已随产品改型作废。"},
    ]


def empty_report() -> dict:
    return {
        "model": None, "reasoning_effort": None, "units": 0, "calls": 0, "elapsed_ms": 0, "prompt_tokens": 0, "completion_tokens": 0,
        "accepted": 0, "rejected_by_reason": {}, "warnings": [],
    }


def empty_compliance_report() -> dict:
    return {
        "stage": "compliance", "model": None, "reasoning_effort": None, "calls": 0, "elapsed_ms": 0, "prompt_tokens": 0, "completion_tokens": 0,
        "rerank_status": None, "compliance_status": None, "validation_status": None, "validation_errors": [], "warnings": [],
    }


def run_smoke(log) -> tuple[dict, list[str]]:
    """返回 (报告, 失败原因)。真实调用发生在这一步；log 接收给人看的过程信息。"""
    report = empty_report()
    load_env_file()
    status = llm_status()
    if not status["configured"]:
        return report, [f"LLM 不可用：{status.get('error') or status.get('note')}"]
    llm = get_llm()
    llm.max_requests = MAX_CALLS
    secret = getattr(llm, "api_key", "")

    def say(text: str) -> None:
        log(redact_secret(text, secret))

    filename, text = SAMPLE_DOCUMENTS[SAMPLE_INDEX]
    payload = text.encode("utf-8")
    blocks = parse_document(filename, payload, hashlib.sha256(payload).hexdigest()).blocks
    report.update(model=llm.model, reasoning_effort=llm.reasoning_effort)
    say(f"真实调用：最多 {MAX_CALLS} 次请求，发往 {display_url(llm.base_url)} · 模型 {llm.model} · 思考深度 {llm.reasoning_effort or '请求里不带'} · 提示词 {PROMPT_VERSION} · 文档《{filename}》")
    try:
        result = extract_with_llm(blocks, llm, int(os.getenv("CYBERTRON_LLM_UNIT_CHARS", str(DEFAULT_UNIT_CHARS))), max_units=MAX_CALLS, document_name=filename)
    except Exception as exc:  # noqa: BLE001 - 链路里任何异常都要变成明确的失败原因，而不是一段崩溃信息
        report["calls"] = llm.requests
        return report, [redact_secret(f"抽取链路异常：{type(exc).__name__}: {exc}", secret)]
    failures = [f"单元 {item['unit']} 调用失败：{item['error']}" for item in result.errors]

    report.update(
        units=result.units, calls=llm.requests, elapsed_ms=result.elapsed_ms, prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
        accepted=len(result.accepted), rejected_by_reason=dict(Counter(item.errors[0].split(":")[0] for item in result.rejected)),
    )
    say(f"单元 {result.units} 个 · 请求 {llm.requests} 次 · 耗时 {result.elapsed_ms} ms · token 输入 {result.prompt_tokens} / 输出 {result.completion_tokens} · 通过 {len(result.accepted)} 条，拒收 {len(result.rejected)} 条")
    for item in result.accepted:
        first = item.unit.blocks[item.raw.block_ids[0]]
        say(f"  通过 · 第 {first.page} 页 块 {first.index} · {item.raw.requirement_text[:80]}")
    for item in result.rejected:
        say(f"  拒收 · 单元 {item.unit_index} · {'；'.join(item.errors)} · {item.raw['requirement_text'][:80]}")
    with_parameters = sum(1 for item in result.accepted if item.raw.parameters)
    with_standards = sum(1 for item in result.accepted if item.raw.standards)
    uncertain = sum(1 for item in result.accepted if item.raw.uncertainty_reason)
    say(f"结构化字段：{with_parameters} 条带参数 · {with_standards} 条带标准引用 · {uncertain} 条标注不确定（已打需复核）")
    if result.skipped:
        report["warnings"].append(f"{len(result.skipped)} 个单元排在 {MAX_CALLS} 次调用上限之后，未调用模型：单元 {', '.join(str(item['unit']) for item in result.skipped)}")
    extra = llm.requests - result.calls
    if extra > 0:
        report["warnings"].append(f"共发出 {llm.requests} 次请求，其中 {extra} 次是重试或格式修正")
    if not failures and result.calls == 0:
        failures.append("没有发出任何模型调用")
    if result.calls and not result.accepted:
        failures.append(f"没有任何一条建议通过校验门（模型给出 {len(result.rejected)} 条，全部被拒收）")
    report["warnings"] = [redact_secret(item, secret) for item in report["warnings"]]
    return report, [redact_secret(item, secret) for item in failures]


def run_compliance_smoke(log) -> tuple[dict, list[str]]:
    """符合性建议链路的冒烟：证据重排 → 生成建议 → 校验门 C。返回 (报告, 失败原因)。

    需求和三条证据都是脚本里自编的文字，候选直接构造，不检索、不读数据库；提示词、输出结构、重排校验和门 C 用的都是正式代码。
    """
    report = empty_compliance_report()
    load_env_file()
    status = llm_status()
    if not status["configured"]:
        return report, [f"LLM 不可用：{status.get('error') or status.get('note')}"]
    llm = get_llm()
    llm.max_requests = MAX_CALLS_COMPLIANCE
    secret = getattr(llm, "api_key", "")

    def say(text: str) -> None:
        log(redact_secret(text, secret))

    today = compliance.today()
    candidates = [compliance.candidate_of(item, rank, requirement_category=SMOKE_REQUIREMENT["category"], date=today) for rank, item in enumerate(_smoke_evidence(), start=1)]
    if [candidate["applicable"] for candidate in candidates] != [True, True, False]:  # 自编数据的前提不成立时这次冒烟说明不了任何问题
        return report, ["自编的测试数据有误：三条证据里应当前两条适用、第三条已过期"]
    report.update(model=llm.model, reasoning_effort=llm.reasoning_effort)
    say(f"真实调用：最多 {MAX_CALLS_COMPLIANCE} 次请求，发往 {display_url(llm.base_url)} · 模型 {llm.model} · 思考深度 {llm.reasoning_effort or '请求里不带'} · 提示词 {compliance.RERANK_PROMPT_VERSION} + {compliance.COMPLIANCE_PROMPT_VERSION} · 自编的一条需求和三条证据（其中一条已过期），不读数据库")
    responses: list = []
    try:
        responses.append(llm.complete(compliance.rerank_messages(SMOKE_REQUIREMENT["original_text"], candidates), compliance.RerankOutput))
        rerank_status, rerank_error, entries = compliance.validate_rerank(responses[-1].parsed, [candidate["ref"] for candidate in candidates])
        candidates = compliance.order_by_rerank(candidates, entries)
        report["rerank_status"] = rerank_status
        say(f"重排：{rerank_status}" + (f"（{rerank_error}）" if rerank_error else "") + " · " + "；".join(f"第 {entry['rerank_rank']} {entry['ref']}" for entry in entries if entry["rerank_rank"] is not None))
        responses.append(llm.complete(compliance.compliance_messages(SMOKE_REQUIREMENT, candidates), compliance.ComplianceOutput))
    except Exception as exc:  # noqa: BLE001 - 链路里任何异常都要变成明确的失败原因，而不是一段崩溃信息
        report["calls"] = llm.requests
        # 服务端已经报告过的用量不丢：失败的调用同样可能计费
        report.update(prompt_tokens=getattr(exc, "prompt_tokens", 0), completion_tokens=getattr(exc, "completion_tokens", 0))
        return report, [redact_secret(f"符合性建议链路异常：{type(exc).__name__}: {exc}", secret)]
    output = responses[-1].parsed
    errors = compliance.gate_c(output, candidates)
    warnings = []
    if rerank_error:
        warnings.append(f"重排结果被拒收，候选保持原顺序：{rerank_error}")
    extra = llm.requests - len(responses)
    if extra > 0:
        warnings.append(f"共发出 {llm.requests} 次请求，其中 {extra} 次是重试或格式修正")
    report.update(
        calls=llm.requests, elapsed_ms=sum(response.elapsed_ms for response in responses),
        prompt_tokens=sum(response.prompt_tokens for response in responses), completion_tokens=sum(response.completion_tokens for response in responses),
        compliance_status=output.status, validation_status="accepted" if not errors else "rejected",
        validation_errors=[redact_secret(error, secret) for error in errors], warnings=[redact_secret(item, secret) for item in warnings],
    )
    say(f"建议：{output.status} · 引用 {len(output.evidence_ids)} 条证据 · 假设 {len(output.assumptions)} 条 · 偏差 {len(output.deviation)} 字 · 理由摘要：{output.reason_summary[:80]}")
    say(f"请求 {llm.requests} 次 · 耗时 {report['elapsed_ms']} ms · token 输入 {report['prompt_tokens']} / 输出 {report['completion_tokens']} · 校验门 C：{report['validation_status']}")
    failures = []
    if rerank_status != "applied":
        failures.append(f"重排结果没有通过确定性校验（{rerank_status}）：{rerank_error}")
    if errors:
        failures.append(f"符合性建议被校验门 C 拒收：{'；'.join(errors)}")
    return report, [redact_secret(item, secret) for item in failures]


def main(argv: list[str] | None = None) -> int:
    compliance_mode = "--compliance" in (sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    def say(line: str) -> None:
        print(line, file=sys.stderr, flush=True)

    try:
        report, failures = run_compliance_smoke(say) if compliance_mode else run_smoke(say)
    except Exception as exc:  # noqa: BLE001 - 连配置都读不出来时也要留下一行 JSON 和明确的退出码，而不是一段 traceback
        report, failures = empty_compliance_report() if compliance_mode else empty_report(), [f"脚本未能开始：{type(exc).__name__}: {redact_secret(str(exc), os.getenv('CYBERTRON_LLM_API_KEY', ''))}"]
    print(json.dumps(report))  # stdout 只有这一行，纯 ASCII，任何终端编码下都能解析
    for failure in failures:
        say(f"失败：{failure}")
    if not failures:
        say(f"通过：重排 {report['rerank_status']}，建议 {report['compliance_status']} 通过校验门 C，{report['calls']} 次真实调用" if compliance_mode else f"通过：{report['accepted']} 条建议通过校验门，{report['calls']} 次真实调用")
    return 0 if not failures else 2 if report["model"] is None else 1


if __name__ == "__main__":
    sys.exit(main())
