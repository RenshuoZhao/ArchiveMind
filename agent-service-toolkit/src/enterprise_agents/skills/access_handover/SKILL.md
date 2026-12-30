---
name: access-handover
description: Review an approved transfer and prepare a human-confirmed simulated access handover.
---

读取调岗审批和当前任职，核对两者一致后解释规则生成的撤权与交接计划。目标部门访问权不得自动授予。

等待人工确认，提交前重读业务状态与模拟权限版本。重复调用返回既有回执。仅执行本项目的模拟系统事务，不声称接入真实企业IAM。

## 适用任务

- 已批准的调岗申请；
- 需要解释撤权与交接计划，并等待人工确认的场景。

## 不适用

- 未批准、已撤销或已执行的调岗申请；
- 真实企业 IAM 的任何操作；
- 为目标部门自动授予访问权。

## 输入

- 调岗申请编号；
- 员工当前部门；
- 模拟权限版本。

## 输出

- 撤权与交接动作清单；
- `simulation_only` 标记；
- `target_access_granted` 恒为 false。

## 工具范围

`transfer`、`employee` 只读；`simulated-access` 仅作用于本项目模拟系统，且必须经人工确认。

## 风险与确认

风险等级 human_confirmed_simulation。提交前重读审批状态、当前任职与模拟权限版本；人工确认前不得写入。

## 版本

1.0.0
