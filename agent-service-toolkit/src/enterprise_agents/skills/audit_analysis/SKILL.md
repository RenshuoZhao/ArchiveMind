---
name: archive-audit-analysis
description: Explain deterministic employment interval, evidence coverage and bounded access audit metrics.
---

仅管理员可读取访问审计。程序计算任职重叠、缺失任职来源与拒绝访问样本数量；模型解释结果并引用计算来源。

明确最近200条全局访问日志是样本，不是全库统计。不能将缺材料判定为违规，也不能将拒绝访问判定为恶意。禁止任意SQL或代码执行。

## 适用任务

- 员工任职记录与材料覆盖的完整性分析；
- 给定样本范围内的访问日志统计解释。

## 不适用

- 认定违规、作出处分或给出人事结论；
- 推断全量、月度或趋势统计；
- 判断某次访问行为是否合法。

## 输入

- 员工编号；
- 分析基准日 as_of；
- 只读的任职、材料与访问日志数据。

## 输出

- 记录数、缺来源记录、区间重叠等只读指标；
- 样本范围与上限（200 条）说明；
- 阻断项列表。

## 工具范围

只读：`employment-history`、`employment-evidence`、`access-audit`。禁止任意 SQL 或代码执行。

## 风险与确认

风险等级 read_only。所有计数必须同时标明样本范围；缺材料不等于违规，拒绝访问不等于恶意。

## 版本

1.0.0
