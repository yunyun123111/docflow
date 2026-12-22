# DocFlow 文流

本地优先的文档整理与业务档案工具。导入文件后，DocFlow 会提取内容、识别类型、建议名称并整理归档；不确定的结果交给人工确认。它也支持合同归集、台账对账、全文搜索和文件预览。

**原则：机器处理确定的事，人处理不确定的事。**

[![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/License-PolyForm%20Noncommercial%201.0.0-blue)](LICENSE)
[![Status: Source Available](https://img.shields.io/badge/Status-Source%20Available-lightgrey)]

## 功能一览

- **整理与审核**：扫描目录、预演分类和重命名结果，确认后归档；低置信度项目进入人工审核；支持文件名清洗与直达规则。
- **文档管理**：全文搜索、PDF/图片/表格预览、重复件与版本管理、回收站批量恢复/彻底删除、批量撤销与批量重新识别。
- **业务归集与对账**：按合同号归集合同和相关单据，查看必备单据齐备度，核对结算和回款；支持客户/期间视角、发票唯一性校验、催办清单、外部明细参考与巡检变化提醒。
- **自动处理**：可选目录监控、邮箱收件与台账数据源管理；OCR 在本机运行（含文本清洗与可选视觉字段抽取），AI 接口为可选项。
- **数据保护**：提供备份与恢复、整理预演、操作记录、系统自检与桌面版应用内更新（SHA256 校验）。

## 快速开始

需要 Python、Node.js 和 npm。首次运行前安装依赖并构建前端：

```powershell
python -m pip install -r requirements.txt
cd frontend
npm ci
npm run build
cd ..
python run.py
```

默认打开 `http://127.0.0.1:8000`。服务启动后也可以直接在浏览器输入该地址。

运行测试：

```powershell
python -m pytest tests -q
```

当前共 534 项自动化测试（58 个测试文件，使用系统临时目录与临时数据库，不会影响本机数据）。

### 局域网访问

```powershell
python run.py --lan
```

首次使用局域网模式且未设置访问密码时，程序会生成密码并在终端显示。只把地址和密码提供给需要访问的人。

### 前端开发

先在项目根目录运行 `python run.py`，再另开终端启动前端开发服务器：

```powershell
cd frontend
npm run dev
```

开发服务器地址为 `http://localhost:5173`，API 请求会代理到本机后端。

## 配置与数据

默认配置可直接使用。需要调整时，将 [.env.example](.env.example) 复制为项目根目录的 `.env`，再按需设置：

| 用途 | 常用配置 |
|---|---|
| 访问与上传 | `HOST`、`ACCESS_PASSWORD`、`MAX_UPLOAD_MB` |
| AI 辅助识别 | `AI_ENABLED`、`AI_BASE_URL`、`AI_API_KEY`、`AI_MODEL` |
| 目录监控 | `WATCH_ENABLED`、`WATCH_DIRS` |
| 邮箱收件 | `EMAIL_ENABLED`、`EMAIL_IMAP_HOST`、`EMAIL_USER`、`EMAIL_PASSWORD` |

AI、目录监控和邮箱收件均为可选功能。未配置 AI 时，仍可使用规则、OCR 和已确认样例进行整理。

源码运行时，数据库、归档文件、备份和日志默认保存在项目目录下的 `data/`。桌面版默认把这些数据保存在 `%LOCALAPPDATA%\DocFlow`，升级程序不会覆盖该目录。

服务默认只监听本机地址 `127.0.0.1`。需要通过局域网访问时使用 `--lan`，并设置访问密码。

## 桌面版

桌面版免安装 Python，带有运行时、OCR 模型和前端资源。解压后运行 `dist\DocFlow\DocFlow.exe`。窗口无法启动时，可以使用包内的 `兼容模式启动.bat`，或设置 `DOCFLOW_SHELL=browser` 通过浏览器打开。

从源码构建桌面版：

```powershell
cd frontend
npm ci
npm run build
cd ..
python -m pip install pyinstaller pywebview
python -m PyInstaller packaging/docflow.spec --noconfirm
```

打包输出位于 `dist\DocFlow\`。分发和版本更新步骤见[发布与更新](docs/发布与更新.md)。

## 项目结构

```text
backend/      FastAPI 后端、数据模型与业务服务
frontend/     Vue 前端
packaging/    桌面版、安装包与发布脚本
tests/        自动化测试
docs/         发布说明、设计计划与许可维权说明
run.py        源码启动入口
desktop_app.py 桌面版启动入口
```

## 文档

- [设计说明与重构决策](DESIGN.md)
- [发布与更新](docs/发布与更新.md)
- [重要功能开发计划](docs/重要功能开发计划.md)
- [防倒卖与维权说明](docs/防倒卖与维权.md)
- [英文许可证](LICENSE) · [许可证中文摘要](LICENSE.zh.txt)

## 许可

本项目采用 **PolyForm Noncommercial License 1.0.0**，属于源码可见项目。使用、修改和分发前请阅读 [LICENSE](LICENSE)；中文说明见 [LICENSE.zh.txt](LICENSE.zh.txt)。商业使用或收费分发需要事先取得作者书面授权。
