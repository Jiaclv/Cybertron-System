"""领域标签集与规则词典。

当前是变压器出口业务的草稿（见 TAXONOMY_VERSION），最终标签集需由工厂确认后升级版本号。
LLM 提示词与规则通道共用同一份标签，保证 A/B 对照的口径一致。
"""
from __future__ import annotations

TAXONOMY_VERSION = "transformer-draft-1"

CATEGORIES: dict[str, str] = {
    "性能参数": "可量化的技术指标：容量、电压、损耗、阻抗、温升、效率、过载、绝缘水平、声级等",
    "接口与匹配": "与系统或其他设备的连接、配合和接口尺寸，含套管、CT、端子、法兰、基础",
    "标准与认证": "引用标准（IEC/GB/IEEE 等）、型式试验认证、能效等级、第三方认证、入网要求",
    "安全与环保": "人身与设备安全、消防、接地、环保（噪声、油、电磁兼容）、警示与标识",
    "资质与业绩": "投标人资质、类似业绩、财务能力、体系证书、生产与试验能力",
    "交付与验收": "交货期、包装运输、到货检验、试验见证、现场安装调试、验收条件",
    "文件与资料": "图纸、计算书、试验报告、说明书、铭牌、备品备件清单等资料的提交与审批",
    "服务与质保": "培训、售后服务、质保期、响应时间、备件供应、技术支持",
    "商务与合同": "合同条款、违约罚则、付款、保函、责任限制、保密、知识产权",
    "其他": "无法归入以上类别的规定",
}

# 字典顺序即匹配优先级：越具体的越靠前，避免"系统""项目"这类泛词先命中。
DISCIPLINES: dict[str, str] = {
    "组件与附件": "套管、分接开关、冷却器、储油柜、气体继电器、压力释放阀、测温、CT/PT、在线监测装置",
    "控制与保护": "控制回路、保护继电器、智能终端、通信与远传（如 IEC 61850）、SCADA 接口、二次接线",
    "运输与安装": "运输尺寸与重量、充氮/充油运输、冲击记录仪、吊装、现场保管、安装与注油",
    "绝缘与试验": "绝缘水平（LI/SI/AC）、外绝缘爬距、局部放电、温升试验、型式/例行/交接试验、试验方法与判据",
    "结构与油箱": "油箱强度与真空、密封与渗漏、防腐涂装、噪声与声级、铁心夹件、外形尺寸与重量",
    "电磁与损耗": "额定容量、电压比、联结组别、阻抗电压、空载/负载损耗、效率、过载能力、励磁特性",
    "项目管理与商务": "进度计划、协调与会议、变更、培训、质保、罚则、文件提交计划",
    "总体与方案": "总体技术方案、运行环境条件（海拔、温度、地震）、项目范围与工程概况",
}

RISK_LEVELS: dict[str, str] = {
    "high": "涉及人身或设备安全、否决/废标、重大违约罚则，或关键性能不满足即拒收",
    "medium": "影响交付、成本、验收，或存在需要澄清的歧义",
    "low": "常规的资料、服务或流程性要求",
}

RISK_TYPES: dict[str, str] = {
    "人身与设备安全": "可能造成人身伤害或设备损坏",
    "合同与责任": "违约、罚则、索赔、责任限制、合同终止",
    "交付与工期": "交货期、运输、安装调试与验收时间风险",
    "性能与成本": "性能指标、参数偏差、成本或制造难度风险",
    "合规与认证": "标准、认证、资质、入网与法规要求",
    "无": "未识别出实质性风险",
}

RULE_KEYWORDS: dict[str, dict[str, tuple[str, ...]]] = {
    "category": {
        "商务与合同": ("合同", "罚", "付款", "保函", "违约", "责任", "索赔", "保密", "知识产权", "contract", "penalty", "liquidated", "payment", "liability", "claim"),
        "资质与业绩": ("资质", "业绩", "投标人", "制造商", "生产许可", " iso", "财务", "证书", "资格", "qualification", "bidder", "manufacturer", "reference", "track record", "experience"),
        "交付与验收": ("交货", "交付", "工期", "到货", "验收", "包装", "运输", "见证", "安装", "调试", "delivery", "schedule", "packing", "transport", "acceptance", "installation", "commissioning", "witness"),
        "文件与资料": ("图纸", "计算书", "报告", "说明书", "手册", "铭牌", "清单", "资料", "文件", "审批", "提交", "drawing", "calculation", "manual", "report", "datasheet", "nameplate", "document", "submit"),
        "服务与质保": ("培训", "质保", "保修", "售后", "备件", "备品", "响应时间", "技术支持", "warranty", "training", "spare", "after-sales", "service"),
        "安全与环保": ("安全", "消防", "环保", "接地", "警示", "标识", "泄漏", "电磁兼容", "safety", "earthing", "grounding", "fire", "environment", "noise"),
        "标准与认证": ("标准", "iec ", "gb ", "ieee", "ansi", "认证", "入网", "能效", "standard", "certif", "comply", "in accordance"),
        "接口与匹配": ("接口", "配合", "连接", "法兰", "端子", "尺寸", "匹配", "phase", "terminal", "flange", "connection", "interface", "clearance"),
        "性能参数": ("容量", "电压比", "阻抗", "损耗", "温升", "效率", "过载", "空载", "负载", "联结", "绝缘水平", "局放", "局部放电", "声级", "噪声", "爬", "短路", "额定", "capacity", "impedance", "loss", "temperature rise", "efficiency", "overload", "sound", "creepage", "withstand", "rated", "rating"),
    },
    "discipline": {
        "组件与附件": ("套管", "分接", "开关", "有载", "无励磁", "冷却", "风机", "散热", "储油柜", "油位", "气体继电器", "瓦斯", "压力释放", "测温", "温度计", "互感器", "附件", "bushing", "tap changer", "oltc", "detc", "cooler", "radiator", "conservator", "buchholz", "accessor"),
        "控制与保护": ("控制", "保护", "继电器", "监测", "智能", "通信", "61850", "scada", "远传", "二次", "接线", "control", "protection", "relay", "monitoring", "communication", "alarm"),
        "运输与安装": ("运输", "充氮", "充油", "冲击记录", "吊装", "现场", "安装", "注油", "保管", "贮存", "transport", "shipping", "nitrogen", "shock", "impact", "lifting", "installation", "storage"),
        "绝缘与试验": ("绝缘", "局放", "局部放电", "试验", "冲击", "耐压", "爬", "型式", "例行", "交接", "介损", "insulation", "impulse", "withstand", "discharge", "test", "routine", "breakdown"),
        "结构与油箱": ("油箱", "真空", "密封", "渗漏", "涂装", "防腐", "油漆", "噪声", "声级", "铁心", "夹件", "尺寸", "重量", "tank", "vacuum", "tightness", "painting", "coating", "sound", "core", "dimension", "weight"),
        "电磁与损耗": ("容量", "电压比", "阻抗", "损耗", "温升", "效率", "过载", "空载", "负载", "联结", "励磁", "额定", "capacity", "impedance", "loss", "overload", "rating", "vector group", "no-load"),
        "项目管理与商务": ("进度", "计划", "协调", "会议", "变更", "培训", "质保", "罚", "付款", "合同", "schedule", "coordination", "meeting", "warranty", "training", "contract"),
        "总体与方案": ("总体", "方案", "运行条件", "海拔", "环境", "地震", "范围", "工程概况", "气象", "site", "ambient", "altitude", "seismic", "scope", "general"),
    },
}

RISK_HIGH_KEYWORDS: dict[str, tuple[str, ...]] = {
    "人身与设备安全": ("不得", "严禁", "人身", "安全", "消防", "爆炸", "燃烧", "接地", "死亡", "伤害", "safe", "fatal", "injury", "earthing", "grounding"),
    "合同与责任": ("罚", "违约", "索赔", "终止", "解除", "责任", "penalty", "liquidated", "terminat", "liability", "claim"),
    "合规与认证": ("废标", "否决", "拒收", "取消", "资格", "资质", "disqualif", "reject"),
}


def _first_hit(lowered: str, keywords: tuple[str, ...]) -> str | None:
    return next((keyword for keyword in keywords if keyword in lowered), None)


def classify_by_keywords(text: str) -> dict:
    """规则通道的基线分类：首个命中的词典决定标签，没有命中则落到兜底值。"""
    lowered = " " + text.lower() + " "
    category = next((name for name, keywords in RULE_KEYWORDS["category"].items() if _first_hit(lowered, keywords)), "其他")
    discipline = next((name for name, keywords in RULE_KEYWORDS["discipline"].items() if _first_hit(lowered, keywords)), "总体与方案")
    for name, keywords in RISK_HIGH_KEYWORDS.items():
        hit = _first_hit(lowered, keywords)
        if hit:
            return {"category": category, "discipline": discipline, "risk": "high", "risk_type": name, "risk_reason": f"规则：命中“{hit.strip()}”"}
    medium = ("必须", "须", "不得", "shall", "must", "required", "验收", "见证", "交货", "交付", "试验", "质保")
    hit = _first_hit(lowered, medium)
    if hit:
        risk_type = {"性能参数": "性能与成本", "交付与验收": "交付与工期"}.get(category, "合规与认证")
        return {"category": category, "discipline": discipline, "risk": "medium", "risk_type": risk_type, "risk_reason": f"规则：命中“{hit}”"}
    return {"category": category, "discipline": discipline, "risk": "low", "risk_type": "无", "risk_reason": "规则：未命中风险关键词"}


def taxonomy_for_prompt() -> str:
    """渲染成提示词里的标签说明，LLM 与规则共用同一份定义。"""
    lines = ["【需求分类 category】"]
    lines += [f"- {name}：{description}" for name, description in CATEGORIES.items()]
    lines.append("【专业 discipline】")
    lines += [f"- {name}：{description}" for name, description in DISCIPLINES.items()]
    lines.append("【风险等级 risk】")
    lines += [f"- {name}：{description}" for name, description in RISK_LEVELS.items()]
    lines.append("【风险类型 risk_type】")
    lines += [f"- {name}：{description}" for name, description in RISK_TYPES.items()]
    return "\n".join(lines)
