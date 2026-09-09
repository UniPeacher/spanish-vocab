# PalabraHub 🇪🇸

基于 AI 大模型驱动的西班牙语词根助记与动词变位查询服务，专为西语学习者打造。

## ✨ 特性

- 🔍 **词根与词缀拆解**：自动追溯拉丁语/希腊语词源，拆解【前缀 + 核心词根 + 后缀】，提供生动形象的记忆口诀。
- 🔗 **英语同源词联想 (Cognates)**：发掘英西同源词汇，利用已知英语词汇构筑双向记忆网络。
- 📊 **动词全时态智能变位**：支持原形及任意变位词查询，全时态 6 个人称表格化呈现；非动词智能折叠。
- 🌙 **深色/夜间模式**：自动跟随系统，支持一键切换并本地持久化。
- ⚡ **零数据库依赖**：纯无状态 + 结构化 JSON Schema 约束驱动，轻量高效，内置内存级 LRU 缓存。
- 📱 **移动端深度适配**：内置西语特殊字母虚拟键盘，支持软键盘回车快捷检索与一键返回顶部。

## 🚀 快速开始

### 1. 配置环境变量
```bash
cp .env.example .env
# 编辑 .env 文件，填入您的 OpenAI / DeepSeek / Gemini 兼容接口与密钥
```

### 2. 使用 Docker 运行
```bash
docker compose up -d
```
服务启动后访问 `http://localhost:5200` 即可。

## 🛠️ 技术栈
- **后端**：Python 3.11 / FastAPI / Uvicorn / HTTPX
- **前端**：Tailwind CSS / 原生 JavaScript (ES6+) / Web Speech API
- **容器化**：Docker / Docker Compose
