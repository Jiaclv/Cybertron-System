"""本地假模型服务：OpenAI 兼容的 /chat/completions stub，只用于联调 LLM 链路和界面，不是真实模型。

它故意做两件事来演示治理逻辑：
- 漏抽含"质保期 / 备品备件"的句子 → 规则安全网应把这些片段标为"需复核"；
- 篡改 2.3 句子里的数字（25 → 30 mm/kV）→ 校验门 A 应以 number_not_in_source 拒收。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tests\\fake_llm_server.py --port 8899
然后以 CYBERTRON_LLM_BASE_URL=http://127.0.0.1:8899/v1、CYBERTRON_LLM_MODEL=fake-chat 启动后端。用完后删除这两个环境变量。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.services.extraction import has_trigger, is_mandatory, modality_evidence  # noqa: E402
from server.taxonomy import classify_by_keywords  # noqa: E402

BLOCK = re.compile(r"\[BLOCK (\S+) \| (\S+)\]\n(.*?)(?=\n\[BLOCK |\Z)", re.S)
SENTENCE = re.compile(r"(?<=[。；;！!？?])\s*|(?<=\.)\s+(?=[A-Z])")


def fake_extraction(user_message: str) -> dict:
    verdicts: list[dict] = []
    requirements: list[dict] = []
    for match in BLOCK.finditer(user_message):
        block_id, kind, text = match.group(1), match.group(2), match.group(3).strip()
        sentences = text.splitlines() if kind == "表格" else [item.strip() for item in SENTENCE.split(text) if item.strip()]
        found = 0
        for sentence in sentences:
            if "质保期" in sentence or "备品备件" in sentence:
                continue
            implicit = "：" in sentence and len(sentence) < 60 and kind != "标题"
            if not (is_mandatory(sentence) or implicit):
                continue
            quote = sentence.replace("25 mm/kV", "30 mm/kV") if sentence.startswith("2.3") else sentence
            mandatory = is_mandatory(sentence)
            requirements.append({
                "block_ids": [block_id], "quote": quote, "requirement_text": sentence, "mandatory": mandatory, "modality": modality_evidence(sentence) if mandatory else None,
                **{key: value for key, value in classify_by_keywords(sentence).items() if key in ("category", "discipline", "risk_type")},
                "risk": "medium" if mandatory else "low", "risk_reason": "假模型：强制表达" if mandatory else "", "confidence": 0.9,
            })
            found += 1
        verdicts.append({"block_id": block_id, "verdict": "requirement" if found or (kind != "标题" and has_trigger(text)) else "not_requirement"})
    return {"verdicts": verdicts, "requirements": requirements}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        messages = body.get("messages") or []
        content = messages[-1]["content"] if messages else ""
        result = fake_extraction(content) if "[BLOCK " in content else {"ok": True}
        reply = json.dumps({"choices": [{"message": {"role": "assistant", "content": json.dumps(result, ensure_ascii=False)}, "finish_reason": "stop"}], "usage": {"prompt_tokens": len(content) // 2, "completion_tokens": len(json.dumps(result)) // 3}}, ensure_ascii=False)
        payload = reply.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):  # noqa: A002
        sys.stdout.write("[fake-llm] " + (format % args) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8899)
    arguments = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    print(f"fake LLM listening on http://127.0.0.1:{arguments.port}/v1 (model name: fake-chat)")
    HTTPServer(("127.0.0.1", arguments.port), Handler).serve_forever()
