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
| 使用传统逐页网关、预检或导出 | [工作台和命令参考](docs/WORKBENCH.md) | 使用完整客户端的 `scan web` 或 `scan run` 等命令 |

`python scan.py` 和安装后得到的 `scan` 命令是两个独立入口。通过 pip 安装的 wheel 提供完整客户端命令。单文件脚本可直接从仓库或新版 ZIP 里取出使用。

## 维护位置

- [scan.py](scan.py) 只负责连接、提交、等待、校验下载和确认领取。接口约定以服务端仓库 `paddleocr-vl-deploy/docs/BOOK_API.md` 和线上 `/guide` 为准。
- `src/book_quality/` 包含工作台和命令实现。源码开发需要 Python 3.12+，见 [工作台开发与验收记录](docs/DEVELOPMENT.md)。
- `packaging/` 负责构建与分发。新增随包文件时同步检查 `packaging/bundle.py` 的清单和 [分发指南](docs/DISTRIBUTION.md)。
