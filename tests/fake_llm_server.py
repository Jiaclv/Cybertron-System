"""本地假模型服务：OpenAI 兼容的 /chat/completions stub，只用于联调 LLM 链路和界面，不是真实模型。

它故意做两件事来演示治理逻辑：
- 漏抽含"质保期 / 备品备件"的句子 → 规则安全网应把这些片段标为"需复核"；
- 篡改 2.3 句子里的数字（25 → 30 mm/kV）→ 校验门 A 应以 number_not_in_source 拒收。

另外它输出结构化字段，用来观察界面和校验门的新增检查（内置样例的句子里没有下面这些标记，所以只多出能通过校验的参数和标准号）：
- 句子形如"名称：数值 单位"→ parameters 里一项（name、value、unit 取自句子，comparator 是 "="）；
- 句子里有 GB/T、GB、IEC、IEEE、DL/T 开头的标准号 → standards 里一项（照抄句子里的标准号）；
- 句子含"（改述标记）"→ requirement_text 去掉这个标记（引文不变，用来观察"仅表述变化"的差异）；
- 句子含"（不确定标记）"→ uncertainty_reason 写一段原因（这条候选带"需复核"）；
- 句子含"（伪造参数）"→ 把参数的单位改成原文没有的 kA（校验门应以 parameter_unit_not_in_source 拒收）；
- 句子含"（伪造标准）"→ standards 写成原文没有的 GB 99999-2099（校验门应以 standard_not_in_source 拒收）。
每条建议仍然带着 confidence: 0.9，顺便验证旧格式的输出还能解析。

用户消息第一行是"【任务】符合性建议"或"【任务】证据重排"的请求（生成符合性建议、检索重排）不走抽取，交给 tests/fakes.py 里的假模型按证据 ID 作答：
- 符合性建议默认判 partial，引用前两条适用的证据；证据正文含"（伪造证据）"→ 判 met 并引用一个不存在的证据 ID，含"（无证据判符合）"→ 判 met 却不引用任何证据，
  含"（引用失效证据）"且有不适用的候选 → 引用第一条不适用的（校验门 C 应分别以 evidence_ref_unknown、status_without_evidence、evidence_not_applicable 拒收）；
- 重排默认把候选倒序返回；证据正文含"（伪造重排）"→ 多返回一个不存在的证据 ID（重排校验应整份拒收，保持原顺序）。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tests\\fake_llm_server.py --port 8899 [--delay-ms 1200] [--fail-substring 失败标记]
然后以 CYBERTRON_LLM_BASE_URL=http://127.0.0.1:8899/v1、CYBERTRON_LLM_MODEL=fake-chat 启动后端。用完后删除这两个环境变量。

两个开关只由命令行入口赋值（默认都关闭）：
- --delay-ms：应答之前先 sleep 这么多毫秒，用来观察进行中的任务、单元进度和取消；
- --fail-substring：请求里最后一条消息的内容包含这段文字时，返回 HTTP 500 和 JSON 错误体，用来观察任务失败。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.services.extraction import has_trigger, is_mandatory, modality_evidence  # noqa: E402
from server.taxonomy import classify_by_keywords  # noqa: E402
from fakes import fake_compliance, fake_rerank  # noqa: E402

BLOCK = re.compile(r"\[BLOCK (\S+) \| (\S+)\]\n(.*?)(?=\n\[BLOCK |\Z)", re.S)
SENTENCE = re.compile(r"(?<=[。；;！!？?])\s*|(?<=\.)\s+(?=[A-Z])")
DELAY_SECONDS = 0.0
FAIL_SUBSTRING = ""
# 结构化字段的标记：只有句子里出现这些标记时才有对应的行为。
REWORD_MARKER = "（改述标记）"
UNCERTAIN_MARKER = "（不确定标记）"
FORGED_PARAMETER_MARKER = "（伪造参数）"
FORGED_STANDARD_MARKER = "（伪造标准）"
UNCERTAIN_REASON = "原文只有参数值，没有明确的义务表述"
FORGED_UNIT = "kA"
FORGED_STANDARD = "GB 99999-2099"
# 句子形如"名称：数值 单位"：名称是不含冒号的短文字，数值是数字，单位是紧跟着、由字母或 % ℃ 开头、到空白或标点为止的一段。
PARAMETER = re.compile(r"^(?P<name>[^：:]{1,20})[：:]\s*(?P<value>\d+(?:\.\d+)?)[ \t\u3000]*(?P<unit>[A-Za-z%‰℃°][^\s，,。；（）()；±×+]*)?")
# GB/T、GB、IEC、IEEE、DL/T 开头的标准号（照抄句子里的写法）。
STANDARD = re.compile(r"(?:GB/T|GB|IEC|IEEE|DL/T)[ \t\u3000]*\d+(?:[.\-]\d+)*", re.I)


def parameters_of(sentence: str) -> list[dict]:
    """句子里"名称：数值 单位"的一项参数；含"（伪造参数）"时单位换成原文没有的 kA。"""
    match = PARAMETER.match(sentence)
    if match is None:
        if FORGED_PARAMETER_MARKER not in sentence:
            return []
        return [{"name": "伪造参数", "value": "1", "unit": FORGED_UNIT, "comparator": "=", "tolerance": None}]  # 句子不是参数的写法：照样伪造一条，数值多半也不在原文里
    unit = FORGED_UNIT if FORGED_PARAMETER_MARKER in sentence else match.group("unit")
    return [{"name": match.group("name"), "value": match.group("value"), "unit": unit, "comparator": "=", "tolerance": None}]


def standards_of(sentence: str) -> list[dict]:
    """句子里出现的标准号；含"（伪造标准）"时换成原文没有的标准号。"""
    if FORGED_STANDARD_MARKER in sentence:
        return [{"code": FORGED_STANDARD}]
    return [{"code": code} for code in dict.fromkeys(STANDARD.findall(sentence))]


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
                "block_ids": [block_id], "quote": quote, "requirement_text": sentence.replace(REWORD_MARKER, ""), "mandatory": mandatory,
                "modality": modality_evidence(sentence) if mandatory else None,
                **{key: value for key, value in classify_by_keywords(sentence).items() if key in ("category", "discipline", "risk_type")},
                "risk": "medium" if mandatory else "low", "risk_reason": "假模型：强制表达" if mandatory else "",
                "parameters": parameters_of(sentence), "standards": standards_of(sentence),
                "uncertainty_reason": UNCERTAIN_REASON if UNCERTAIN_MARKER in sentence else None,
                "confidence": 0.9,  # 旧格式的字段：输出结构不再要它，带着也应能解析
            })
            found += 1
        verdicts.append({"block_id": block_id, "verdict": "requirement" if found or (kind != "标题" and has_trigger(text)) else "not_requirement"})
    return {"verdicts": verdicts, "requirements": requirements}


def answer(content: str) -> tuple[int, dict]:
    """假模型对一个请求的应答（状态码，响应体）：含失败标记的请求 500，带块的请求给出抽取结果，其余返回 {"ok": True}。

    用户消息第一行是【任务】符合性建议 或 【任务】证据重排 时改用 tests/fakes.py 里的假模型：按证据 ID 作答，标记见那边的说明。
    """
    if DELAY_SECONDS:
        time.sleep(DELAY_SECONDS)
    if FAIL_SUBSTRING and FAIL_SUBSTRING in content:
        return 500, {"error": {"message": f"fake model failure for the marked unit: {FAIL_SUBSTRING}", "type": "server_error"}}
    first_line = content.split("\n", 1)[0]
    if first_line == "【任务】符合性建议":
        result = fake_compliance(content)
    elif first_line == "【任务】证据重排":
        result = fake_rerank(content)
    else:
        result = fake_extraction(content) if "[BLOCK " in content else {"ok": True}
    return 200, {"choices": [{"message": {"role": "assistant", "content": json.dumps(result, ensure_ascii=False)}, "finish_reason": "stop"}], "usage": {"prompt_tokens": len(content) // 2, "completion_tokens": len(json.dumps(result)) // 3}}


class Handler(BaseHTTPRequestHandler):
    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        messages = body.get("messages") or []
        self._reply(*answer(messages[-1]["content"] if messages else ""))

    def log_message(self, format, *args):  # noqa: A002
        sys.stdout.write("[fake-llm] " + (format % args) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--delay-ms", type=float, default=0.0, help="应答之前先 sleep 的毫秒数")
    parser.add_argument("--fail-substring", default="", help="最后一条消息里包含这段文字时返回 HTTP 500")
    arguments = parser.parse_args()
    DELAY_SECONDS, FAIL_SUBSTRING = arguments.delay_ms / 1000.0, arguments.fail_substring
    sys.stdout.reconfigure(encoding="utf-8")
    print(f"fake LLM listening on http://127.0.0.1:{arguments.port}/v1 (model name: fake-chat)")
    HTTPServer(("127.0.0.1", arguments.port), Handler).serve_forever()
