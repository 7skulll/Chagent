# Chagent 文档索引

本目录维护与当前代码同步的工程文档。每一类事实只在一个权威位置维护，其他文档通过相对链接引用。历史流水账与一次性诊断快照保留在 Git 历史中（如提交 `3c003c1` 之前），不在当前文档树中重复保留。

## 核心文档

- **[项目主页](../README.md)**：项目定位、核心能力、快速启动与常见故障处理
- **[系统架构](ARCHITECTURE.md)**：真实运行时架构、核心数据流、执行边界与当前实现状态（含 P0 / M1 核实口径）
- **[开发路线图](ROADMAP.md)**：M2–M4 规划、任务规格、优先级、回退策略与量化验收指标体系
- **[开发指南](DEVELOPMENT.md)**：本地开发、源码模块职责、工具/迁移扩展方式与工程约束
- **[测试与基准](TESTING.md)**：测试分层、全量/专项回归命令、离线基准与验收状态定义
- **[自主评测体系](EVALUATION.md)**：评测平台架构、两臂对照协议、容器独立判分与费用门禁

## 专项参考

- **[模型配置](configuration/models.md)**：供应商预设、默认预算/超时、环境变量优先级与 Prompt Caching
- **[数据库配置](configuration/database.md)**：PostgreSQL 连接池、全部 30 项迁移清单（`0001`–`0030`）与多账户 schema 隔离
- **[宿主主控与执行边界](execution/host-controller.md)**：三轴执行模型、Docker 常驻守护进程、多账户限制与历史方案界定
- **[Terminal-Bench 接入](benchmarks/terminal-bench.md)**：Harbor / Terminal-Bench 桥接架构、TB0–TB2.3 现状与待决项
