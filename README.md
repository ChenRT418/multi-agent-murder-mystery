# Multi-Agent Murder Mystery Engine

一个裁判驱动的多 AI 角色互动游戏引擎。系统把剧本规则、角色智能体、线索分发、私聊边界、公开讨论、投票和结算拆成可测试的模块，用大模型扮演角色，用确定性代码守住规则边界。

> 本仓库是公开作品集展示版，只包含引擎代码、自创示例剧本和测试代码；不包含商业剧本原文、角色本、线索卡图片、对局存档、裁判令牌或任何真实 API Key。

![Architecture](docs/assets/architecture.svg)

## 项目亮点

- **裁判驱动流程**：主持、导演和裁判逻辑负责阶段推进、线索发放、规则校验和终局结算；角色智能体只在被允许的时机发言、搜证、私聊、公开线索和投票。
- **私密信息边界**：角色只能看到自己的剧本、线索和私聊；公开池、私人背包和裁判视图分开管理，避免私密线索泄漏到公共频道。
- **线索公开决策**：线索是否公开由持有者结合自身利益判断；公开类线索必须公开，内部/密封类线索不进入公共池。
- **多模型配置**：裁判、玩家、编译和管理侧可分别配置模型，支持 OpenAI 兼容接口，并记录调用用量与费用估算。
- **剧本编译管线**：支持把结构化剧本材料编译为可运行数据，包含角色、线索、轮次、接收人、地图和特殊规则。
- **多游戏扩展**：同一套房间与智能体基础设施上扩展了狼人杀、血染钟楼风格游戏和多种棋牌游戏引擎。
- **测试与验收**：包含大量离线测试，覆盖投票、线索公开、私聊、持久化、模型配置、棋牌规则和裁判规则等模块。

## 技术栈

- Python 3.12
- FastAPI + Uvicorn
- WebSocket 实时房间状态
- 原生 HTML / CSS / JavaScript
- SQLite 剧本数据存储
- OpenAI 兼容大模型接口
- PyYAML 剧本与规则配置

## 架构概览

```text
Web UI
  |
  v
FastAPI Server ---- WebSocket room state
  |
  +-- AutoPlay / RefereeDirector  阶段推进、线索发放、规则校验
  +-- CharacterAgent              角色发言、搜证、私聊、投票决策
  +-- WorldState                  线索、私聊、投票、阶段等总状态
  +-- Script DB / Compiler        剧本结构化与编译
  +-- LLM Provider Layer          多模型配置、调用、用量统计
  +-- Game Engines                狼人杀 / 血染钟楼风格 / 棋牌
```

更详细的说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 快速开始

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env，填入你自己的 BAILIAN_API_KEY
./start_server.sh
```

然后打开 `http://127.0.0.1:8001/`。

没有 API Key 时，仍可阅读代码、运行部分离线测试，并查看自创示例剧本：

- `sample_script.yaml`：雨夜民宿
- `sample_auto.yaml`：雾港旅馆
- `snow_lodge.yaml`：雪岭疗养院

## 测试

```bash
python -m compileall .
python model_settings_test.py
python card_combos_test.py
python werewolf_test.py
```

部分测试依赖本地剧本数据库、模型接口或历史对局数据，公开版已移除这些私有数据，因此不保证全部测试在无配置环境下通过。测试文件保留在这里，主要用于展示规则覆盖范围和验收方法。

## 我的角色

这个项目使用 AI 编码工具辅助开发。本人主要负责：

- 需求拆解和玩法规则设计
- 角色、私聊、线索公开和投票边界定义
- 完整对局测试、问题复现和验收
- 根据对局记录判断 AI 发言是否违反规则
- 推动问题修复并复测

我正在系统学习 Python、FastAPI、SQL、Git、Vue 和 TypeScript，目标是把 AI 辅助开发能力与自己写代码、读代码、改代码的能力结合起来。

## 内容与安全说明

公开版已做以下清理：

- 删除商业剧本、角色本 PDF、线索卡图片、OCR 中间文件和对局 transcript
- 删除存档、截图、头像、日志和运行状态文件
- 删除裁判令牌和真实模型 Key，只保留 `.env.example`
- 示例剧本为自创内容，可用于演示引擎流程

详见 [docs/SECURITY_AND_CONTENT.md](docs/SECURITY_AND_CONTENT.md)。
