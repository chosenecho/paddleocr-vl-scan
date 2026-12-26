# paddleocr-vl-scan

## 扫描一份 PDF

在这台已配置算力机的电脑上，用 Python 3.11 或更新版本运行 [scan.py](scan.py)。单文件，只使用标准库。

```powershell
python scan.py "D:\书库\书名.pdf"
```

脚本自动连接 pc-gpu，读取当前 Windows 用户保存的凭据，上传后等待处理完成，在原件旁保存 `书名.ocr.zip`。解压后打开 `document.md`。保留同目录的图片和质量报告。同名 ZIP 已存在时停止，不会覆盖。请保持脚本运行到结束，中断后再次运行会新建任务。

如果已有可访问的 API，可设置环境变量 `OCR_URL`（HTTPS 基址或本机回环地址）和 `OCR_TOKEN`（不含 Bearer 前缀），跳过自动 SSH 连接。脚本无需安装或启动工作台。

## 什么时候需要工作台

| 需求 | 入口 | 使用条件 |
|---|---|---|
| 提交一份 PDF，等结果下载 | `python scan.py "书名.pdf"` | Python 3.11+，单文件，连接整书服务 |
| 批量选书、关机后继续领取、对照原页复核 | [Windows 工作台整书模式](docs/WHOLE_BOOK.md) | 解压便携包后双击 `scan.exe`，配置家庭算力机连接 |

工作台仅接入整书服务。没有配置授权时仍可本地预检。保留既有工作区和 remote.sqlite，重开工作台即可继续领取整书任务。

## 开发与分发

- [scan.py](scan.py) 只使用 Python 标准库，接口见服务端的 /guide。
- 工作台位于 src/book_quality，使用 Python 3.12+。运行 `uv sync --locked` 后可用 `uv run scan web` 启动，`uv run scan precheck --help` 查看离线预检命令。
- [构建与验证](docs/DISTRIBUTION.md) 说明工作台打包和源码 ZIP 的检查方式。

## 提交前检查

在仓库根目录运行以下命令。需要 Git、Python 3.11+ 和 uv 0.11.14，客户端还需 Node.js。首次运行需要下载 Python 3.12 和依赖。

~~~shell
python tools/check.py
~~~

检查对象是 **Git 暂存区**。请先暂存要提交的改动，包括新增文件。脚本会提示尚未暂存的已跟踪修改，不会把未跟踪文件、当前虚拟环境或旧产物复制到检查目录。只检查文件时用 `python tools/check.py --files-only`。

- 快速检查覆盖 Markdown 行内相对链接和标题锚点、常见私有数据文件与明文凭据特征。它不能识别所有秘密，提交前仍需核对文件清单。
- 完整检查在临时目录创建新虚拟环境。按 uv.lock 安装，检查工作台 JavaScript，构建并验证源码 ZIP 和 wheel，安装新 wheel 后跑测试及离线预检。单文件脚本用回环模拟服务验证下载、校验与确认顺序。
- 分支推送、拉取请求及手动触发会在 Windows 和 Ubuntu 运行同一入口。日常检查不连接算力机，不发布产物。原生程序和容器仍由独立的分发工作流构建。
