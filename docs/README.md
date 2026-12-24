# Chagent 文档索引

项目文档已精简收敛，历史流水账与一次性诊断快照保留在 Git 历史中。

## 核心文档

- **[项目主页](../README.md)**：项目简介、快速启动、测试与基准命令
- **[架构与演进蓝图](ARCHITECTURE.md)**：系统架构、Docker 安全边界、P0 成果与 M1–M4 路线图

## 运维与专项参考

- **[模型配置](模型配置.md)**：OpenAI / DeepSeek / Anthropic / Qwen 供应商配置与预算参数
- **[数据库配置](数据库配置.md)**：PostgreSQL 连接、迁移与多账户 schema 隔离
- **[宿主执行方案](宿主执行方案.md)**：宿主主控 + 每工作区 Docker 容器边界与多服务环境契约
- **[智能体测评与自我迭代方案](智能体测评与自我迭代方案.md)**：自主评测平台协议、两臂回归与判分规则
- **[Terminal-Bench TB2 实施方案](Terminal-Bench-TB2实施方案.md)**：Harbor / Terminal-Bench 评测接入与诊断说明
