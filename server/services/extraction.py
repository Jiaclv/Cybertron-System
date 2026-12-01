from __future__ import annotations

import re

TRIGGERS = ("应", "须", "需要", "不得", "严禁", "必须", "不低于", "不超过", "至少", "满足", "符合", "支持", "提供", "具备", "遵循", "按照", "通过")
MANDATORY = ("必须", "须", "应", "不得", "严禁", "不低于", "不超过", "至少", "满足", "符合")

CATEGORY_RULES = {
    "性能参数": ("效率", "容量", "功率", "防护", "温度", "湿度", "噪声", "响应时间", "ip"),
    "接口集成": ("接口", "协议", "通讯", "通信", "接入", "api", "modbus", "iec"),
    "安全合规": ("消防", "安全", "认证", "验收", "防爆", "接地", "绝缘", "应急"),
    "交付验收": ("交付", "工期", "验收", "测试", "试运行", "到货", "调试"),
    "文档服务": ("报告", "文档", "图纸", "手册", "培训", "质保", "运维"),
    "企业资质": ("资质", "业绩", "证书", "投标"),
}
DISCIPLINE_RULES = {
    "消防": ("消防", "火灾", "灭火", "可燃气体"),
    "电气": ("电气", "电压", "电流", "接地", "绝缘", "并网", "pcs"),
    "热管理": ("温度", "湿度", "空调", "液冷", "热管理"),
    "软件与通信": ("软件", "系统", "接口", "协议", "通信", "通讯", "bms", "ems"),
    "结构": ("结构", "防护", "箱体", "基础", "抗震"),
    "项目管理": ("交付", "工期", "培训", "文档", "报告", "验收", "质保"),
}


def _classify(text: str, rules: dict[str, tuple[str, ...]], default: str) -> str:
    lowered = text.lower()
    for label, keywords in rules.items():
        if any(keyword in lowered for keyword in keywords):
            return label
    return default


def extract_requirements(pages: list[dict]) -> list[dict]:
    """Deterministic first-pass candidates. Every item retains its exact source span text."""
    candidates: list[dict] = []
    seen: set[str] = set()
    for page in pages:
        paragraph_number = 0
        for raw_line in page["text"].splitlines():
            line = raw_line.strip()
            if not line:
                continue
            paragraph_number += 1
            fragments = re.split(r"(?<=[。；;！!])\s*", line)
            for fragment in fragments:
                text = re.sub(r"\s+", " ", fragment).strip()
                if len(text) < 8 or not any(trigger in text for trigger in TRIGGERS):
                    continue
                if len(text) > 600:
                    continue
                normalized = text.casefold()
                if normalized in seen:
                    continue
                seen.add(normalized)
                risk = "high" if any(word in text for word in ("不得", "严禁", "必须", "消防", "安全", "验收", "资质", "质保")) else "medium"
                candidates.append({
                    "source_locator": f"第 {page['page']} 页 · 段落 {paragraph_number}",
                    "original_text": text,
                    "normalized_text": text,
                    "category": _classify(text, CATEGORY_RULES, "功能要求"),
                    "discipline": _classify(text, DISCIPLINE_RULES, "通用"),
                    "mandatory": any(word in text for word in MANDATORY),
                    "risk": risk,
                    "extraction_method": "规则候选 v1 · 待人工确认",
                })
    return candidates
