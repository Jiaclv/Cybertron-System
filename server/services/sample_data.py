"""内置演示数据：虚构的变压器出口投标文件，中英各一份，不对应真实招标项目。

中文件含没有"应/必须"的参数行和表格型文本，用于检验隐含义务；英文件用于检验 shall/must 以外的英文表达。
"""

SAMPLE_DOCUMENTS = [
    (
        "东南亚某 230 kV 电站主变压器_技术规范书_演示.txt",
        """东南亚某 230 kV 电站主变压器技术规范书
（演示数据，不对应真实招标项目）
\f
1 总体要求
1.1 本工程位于热带地区，海拔不超过 1000 m，环境温度最高 45 ℃，最低 -5 ℃。
1.2 投标人必须具备 220 kV 及以上电力变压器制造业绩，近五年内不少于 3 台同类产品投入运行。
1.3 变压器应按照 IEC 60076 及本规范书规定的各项要求进行设计、制造和试验。
1.4 投标人应提供完整的型式试验报告和例行试验报告，报告须由具备资质的第三方检测机构出具。
\f
2 额定参数与技术要求
2.1 变压器基本参数见表 1，表中数值为最低要求，投标人可在投标文件中提出更优数值。
表 1 主变压器基本参数
额定容量：240 MVA
额定电压：230 ± 8 × 1.25 % / 66 kV
联结组别：YNd11
短路阻抗：12 %（允许偏差 ± 5 %）
空载损耗：≤ 95 kW
负载损耗：≤ 620 kW（75 ℃）
空载电流：≤ 0.25 %
声级水平：≤ 65 dB(A)
2.2 变压器应能在 110 % 额定容量下连续运行，且温升不超过 IEC 60076-2 规定的限值。
2.3 所有套管爬电比距不得低于 25 mm/kV，套管式电流互感器应满足测量与保护精度的要求。
2.4 有载分接开关应完成不少于 70000 次机械操作试验而不需要检修，分接开关应配备在线滤油装置。
\f
3 试验
3.1 全部绕组应进行雷电冲击试验，试验电压为 950 kV 峰值。
3.2 变压器在 1.5 倍额定电压下进行局部放电试验时，视在放电量不得超过 300 pC。
3.3 温升试验、短路承受能力试验应按 IEC 60076-2 和 IEC 60076-5 执行，买方有权派代表见证全部例行试验。
\f
4 文件、交付与服务
4.1 投标人应在合同生效后 7 天内提交全部设计图纸和计算书供买方审批。
4.2 交货期为合同生效后 10 个月，每延迟一周，卖方应支付合同总价 0.5 % 的违约金，累计不超过合同总价的 10 %。
4.3 变压器应充氮运输，并安装三维冲击记录仪，到货后冲击加速度超过 3 g 视为不合格。
4.4 卖方应提供现场安装指导、调试服务及为期两周的运行维护培训。
4.5 质保期为投运之日起 24 个月，质保期内出现的任何制造缺陷由卖方免费更换或修理。""",
    ),
    (
        "Main Transformer Clarification Addendum No.01_演示.txt",
        """CLARIFICATION ADDENDUM NO. 01 - MAIN TRANSFORMER
(demo data only, not a real tender)
\f
1. General
1.1 The Bidder shall submit the guaranteed technical particulars in the format of Appendix A, and all values shall be stated in SI units.
1.2 The transformer shall be designed for continuous operation at the site conditions specified in the Specification. Bidders must state any derating that applies above 45 °C ambient temperature.
\f
2. Technical Requirements
2.1 The on-load tap changer shall be suitable for at least 70,000 operations between overhauls and shall be supplied with an online oil filtration unit.
2.2 Impedance voltage at principal tapping: 12.0 %, tolerance ± 5 % on the principal tapping position.
2.3 The Supplier shall submit a transportation study demonstrating that the shock impact recorded in transit does not exceed 3 g.
2.4 Routine tests shall be witnessed by the Purchaser's representative. The Supplier shall give 30 days' prior written notice of the test date.""",
    ),
]
