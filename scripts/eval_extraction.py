"""抽取 A/B 对照评测：在同一份金标上比较 rules / llm / hybrid 三种模式。

用法（项目根目录）：
    .venv\\Scripts\\python.exe scripts\\eval_extraction.py --scaffold --gold <金标文件.json> --document <文档>
    .venv\\Scripts\\python.exe scripts\\eval_extraction.py --gold <金标文件.json> --modes rules,llm,hybrid --repeat 3

金标格式见 evaluation/README.md。评测在临时数据库中进行，不触碰正式工作区数据。
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import itertools
import json
import os
import sys
import tempfile
import uuid
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.db import connect, init_database, list_requirements, now, transaction  # noqa: E402
from server.embeddings.factory import load_env_file  # noqa: E402
from server.jobs import AnalysisError  # noqa: E402
from server.llm import LLMError, get_llm  # noqa: E402
from server.services.document_model import parse_document  # noqa: E402
from server.services.extraction import is_mandatory  # noqa: E402
from server.services.extraction_runs import run_extraction  # noqa: E402
from server.services.llm_extraction import normalize_for_match  # noqa: E402

MATCH_THRESHOLD = 0.85
EXIT_UNAVAILABLE = 2  # 模型未配置或配置有误：评测根本没有开始


def model_for(modes: list[str]) -> tuple[object, int]:
    """评测要用的模型和退出码（0 表示可以继续）。

    请求的模式里有 llm 或 hybrid 而模型不可用时明确失败：评测不会退回规则通道，否则表里的 llm / hybrid 一行其实是规则通道的成绩。
    这个检查在创建任何数据库之前做。
    """
    try:
        llm = get_llm()
    except LLMError as exc:
        print(f"失败：模型配置有误，评测没有开始：{exc}")
        return None, EXIT_UNAVAILABLE
    if llm is None and any(mode in ("llm", "hybrid") for mode in modes):
        print("失败：请求的模式里有 llm 或 hybrid，但 LLM 未配置，评测没有开始。请在 .env 中配置模型后重试，或只用 --modes rules 评测规则通道；评测不会自动退回规则通道。")
        return None, EXIT_UNAVAILABLE
    return llm, 0


def covers(gold: str, prediction: str) -> bool:
    """预测覆盖金标：互相包含（过短的碎片不算）或字符级相似度足够高。"""
    if not gold or not prediction:
        return False
    if gold in prediction or (prediction in gold and len(prediction) >= 0.5 * len(gold)):
        return True
    return difflib.SequenceMatcher(None, gold, prediction, autojunk=False).ratio() >= MATCH_THRESHOLD


def match_predictions(gold: list[str], predictions: list[str]) -> dict:
    """覆盖语义：找到即计入召回；合并错误（一个预测覆盖多条金标）和拆分错误（多条预测切碎同一条金标）单独统计。"""
    cover = [[covers(g, p) for p in predictions] for g in gold]
    gold_covered = {gi for gi in range(len(gold)) if any(cover[gi])}
    pred_covered = {pi for pi in range(len(predictions)) if any(row[pi] for row in cover)}
    merged = sum(1 for pi in range(len(predictions)) if sum(1 for gi in range(len(gold)) if cover[gi][pi]) >= 2)
    split = sum(1 for gi in range(len(gold)) if sum(1 for pi in range(len(predictions)) if cover[gi][pi] and predictions[pi] in gold[gi] and len(predictions[pi]) < len(gold[gi]) * 0.9) >= 2)
    return {"gold_of": gold_covered, "pred_of": pred_covered, "merged": merged, "split": split}


def evaluate(gold_items: list[dict], predictions: list[dict], table_texts: list[str], stats: dict) -> dict:
    gold_quotes = [normalize_for_match(item["quote"]) for item in gold_items]
    predicted_quotes = [normalize_for_match(item["original_text"]) for item in predictions]
    matching = match_predictions(gold_quotes, predicted_quotes)

    def recall(indices: list[int]) -> float | None:
        return round(sum(1 for index in indices if index in matching["gold_of"]) / len(indices), 4) if indices else None

    mandatory = [index for index, item in enumerate(gold_items) if item.get("mandatory", is_mandatory(item["quote"]))]
    in_table = [index for index, quote in enumerate(gold_quotes) if any(quote in text for text in table_texts)]
    implicit = [index for index, item in enumerate(gold_items) if not is_mandatory(item["quote"])]
    return {
        "gold": len(gold_items), "predictions": len(predictions), "tp": len(matching["gold_of"]),
        "precision": round(len(matching["pred_of"]) / len(predictions), 4) if predictions else None,
        "recall": recall(list(range(len(gold_items)))), "recall_mandatory": recall(mandatory),
        "recall_table": recall(in_table), "recall_implicit": recall(implicit),
        "merged": matching["merged"], "split": matching["split"],
        "missed": [{"quote": item["quote"], "mandatory": item.get("mandatory", is_mandatory(item["quote"]))} for index, item in enumerate(gold_items) if index not in matching["gold_of"]],
        "extra": [predictions[index]["original_text"] for index in range(len(predictions)) if index not in matching["pred_of"]],
        "llm_accepted": stats.get("llm_accepted", 0), "llm_rejected": stats.get("llm_rejected", 0),
        "rejected_by_reason": stats.get("rejected_by_reason", {}), "uncovered_rule_hits": len(stats.get("rule_hits_uncovered_blocks", [])),
        "prompt_tokens": stats.get("prompt_tokens", 0), "completion_tokens": stats.get("completion_tokens", 0),
        "elapsed_ms": stats.get("elapsed_ms", 0), "warnings": stats.get("warnings", []),
    }


def run_in_temp_database(model, mode: str, llm) -> tuple[dict, list[dict]]:
    with transaction() as conn:
        document_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO documents(id, name, extension, size, sha256, status, page_count, requirement_count, created_at, content_json, stored_path, embedding_model, parser_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (document_id, model.filename, "x", 0, model.document_hash, "ready", model.page_count, 0, now(), "[]", "", "", model.parser_version),
        )
        conn.executemany(
            "INSERT INTO document_blocks(id, document_id, page, page_estimated, idx, kind, level, text, bbox, table_json, needs_ocr, parser_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            [(block.block_id, document_id, block.page, int(block.page_estimated), block.index, block.kind, block.level, block.text, None, None, int(block.needs_ocr), model.parser_version) for block in model.blocks],
        )
    run = run_extraction(model.blocks, document_id, mode, llm, model.parser_version, document_name=model.filename)
    with connect() as conn:
        predictions = [item for item in list_requirements(conn) if item["document_id"] == document_id]
    return run, predictions


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 1.0


def main() -> int:
    parser = argparse.ArgumentParser(description="抽取 A/B 对照评测")
    parser.add_argument("--gold", required=True, help="金标 JSON 文件")
    parser.add_argument("--document", help="文档路径（默认取金标里的 document 字段，相对金标文件）")
    parser.add_argument("--modes", default="rules", help="逗号分隔：rules,llm,hybrid")
    parser.add_argument("--repeat", type=int, default=1, help="每个模式重复运行次数（用于稳定性）")
    parser.add_argument("--scaffold", action="store_true", help="按块生成标注骨架后退出")
    parser.add_argument("--output", help="结果 JSON 输出路径")
    args = parser.parse_args()

    load_env_file()
    gold_path = Path(args.gold).resolve()
    gold = json.loads(gold_path.read_text(encoding="utf-8")) if gold_path.exists() else {}
    document_path = Path(args.document) if args.document else gold_path.parent / gold.get("document", "")
    payload = document_path.read_bytes()
    model = parse_document(document_path.name, payload, hashlib.sha256(payload).hexdigest())

    if args.scaffold:
        blocks = [block for block in model.blocks if block.kind not in {"header_footer", "image_only_page"} and block.text]
        skeleton = {
            "document": os.path.relpath(document_path, gold_path.parent).replace("\\", "/"),
            "document_sha256": model.document_hash,
            "annotator": "", "reviewed_by": "", "date": "",
            "requirements": [{"quote": block.text, "mandatory": None, "category": "", "discipline": "", "notes": ""} for block in blocks],
        }
        gold_path.parent.mkdir(parents=True, exist_ok=True)
        gold_path.write_text(json.dumps(skeleton, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已生成标注骨架：{gold_path}（{len(blocks)} 个块；请删掉非需求条目，补齐 mandatory / category / discipline，由第二人复核）")
        return 0

    gold_items = [item for item in gold.get("requirements", []) if item.get("quote")]
    if not gold_items:
        print("金标文件没有 requirements；先运行 --scaffold 并完成人工标注。")
        return 2
    if any(item.get("mandatory") is None for item in gold_items):
        print("提示：金标里存在未填写 mandatory 的条目，召回统计将按原文是否含强制表达推断。")

    modes = [item.strip() for item in args.modes.split(",") if item.strip()]
    llm, exit_code = model_for(modes)
    if exit_code:
        return exit_code

    # 评测只看抽取结果：强制使用本地 Embedding，避免把 .env 里配置的外部 Embedding API 当成评测开销。
    os.environ["CYBERTRON_EMBEDDING_PROVIDER"] = "local"
    results: dict[str, dict] = {}
    # Windows 下 SQLite 句柄可能到进程退出才释放，临时目录清理失败不应影响评测结果。
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        os.environ["CYBERTRON_DB_PATH"] = os.path.join(temp, "eval.db")
        init_database()
        table_texts = [normalize_for_match(block.text) for block in model.blocks if block.table]
        for mode in modes:
            runs = []
            for _ in range(max(1, args.repeat)):
                try:
                    run, predictions = run_in_temp_database(model, mode, llm)
                except AnalysisError as exc:  # 没有自动降级：需要模型而没有模型、或任何一个单元调用失败，都明确失败
                    print(f"失败：模式 {mode} 的抽取没有完成，评测中止：{exc.message}")
                    return 1
                runs.append(evaluate(gold_items, predictions, table_texts, run["stats"]))
            first = runs[0]
            summary = {key: first[key] for key in ("gold", "predictions", "tp", "precision", "recall", "recall_mandatory", "recall_table", "recall_implicit", "merged", "split", "llm_accepted", "llm_rejected", "rejected_by_reason", "uncovered_rule_hits", "warnings", "missed", "extra")}
            summary["recall_per_run"] = [run["recall"] for run in runs]
            summary["tokens_per_run"] = [[run["prompt_tokens"], run["completion_tokens"]] for run in runs]
            summary["elapsed_ms_per_run"] = [run["elapsed_ms"] for run in runs]
            if len(runs) > 1:
                missed_sets = [set(item["quote"] for item in run["missed"]) for run in runs]
                pairs = list(itertools.combinations(missed_sets, 2))
                summary["stability_missed_jaccard"] = round(sum(jaccard(a, b) for a, b in pairs) / len(pairs), 4)
            results[mode] = summary

    output = Path(args.output) if args.output else ROOT / "evaluation" / "results" / f"{document_path.stem}-{now()[:19].replace(':', '')}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"document": document_path.name, "gold": str(gold_path), "model": llm.model if llm else None, "repeat": args.repeat, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")

    cell = lambda value: "   —" if value is None else f"{value:.2f}"  # noqa: E731
    print(f"\n文档 {document_path.name} · 金标 {len(gold_items)} 条 · 模型 {llm.model if llm else '未配置'}")
    print(f"{'模式':<8}{'预测':>6}{'TP':>5}{'精确率':>8}{'召回':>8}{'强制':>8}{'表格':>8}{'隐含':>8}{'合并':>6}{'拆分':>6}{'拒收':>6}")
    for mode, summary in results.items():
        print(f"{mode:<8}{summary['predictions']:>6}{summary['tp']:>5}{cell(summary['precision']):>8}{cell(summary['recall']):>8}{cell(summary['recall_mandatory']):>8}{cell(summary['recall_table']):>8}{cell(summary['recall_implicit']):>8}{summary['merged']:>6}{summary['split']:>6}{summary['llm_rejected']:>6}")
    for mode, summary in results.items():
        if summary["missed"]:
            print(f"\n[{mode}] 漏抽 {len(summary['missed'])} 条：")
            for item in summary["missed"]:
                print(f"  - {'强制' if item['mandatory'] else '非强制'} | {item['quote'][:80]}")
        if summary["extra"]:
            print(f"[{mode}] 金标外多抽 {len(summary['extra'])} 条（请仲裁是标注遗漏还是误抽）：")
            for text in summary["extra"][:10]:
                print(f"  + {text[:80]}")
        if summary["warnings"]:
            print(f"[{mode}] 警告：{'; '.join(summary['warnings'])}")
    print(f"\n结果已写入 {output}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
