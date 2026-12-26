# 扫描客户端构建与验证

单份 PDF 可直接用仓库根目录的 [scan.py](../scan.py)，无需安装客户端。批量处理和离线领取见 [工作台说明](WHOLE_BOOK.md)。

## 从源码验证

在 Python 3.12 环境的仓库根目录运行。

~~~sh
uv sync --locked --group build
uv run --no-sync python -m unittest discover -s tests -v
uv run --no-sync scan web
~~~

## 构建

完整流程见仓库 .github/workflows/distribution.yml。先在目标系统运行以下命令，Windows 下将 linux-x64 换成 windows-x64，将 scan 换成 scan.exe。

~~~sh
uv run --no-sync python packaging/freeze.py
uv run --no-sync python packaging/notices.py
uv run --no-sync python packaging/smoke.py dist/linux-x64/scan
uv run --no-sync python packaging/bundle.py linux-x64
~~~

Windows 便携包追加执行 freeze.py --portable，再验证 dist/windows-x64-portable/scan/scan.exe 并打包 windows-x64-portable。构建源码 ZIP 前先运行 uv build --wheel，然后运行 uv run --no-sync python packaging/bundle.py source。脚本和说明随 ZIP 分发。wheel 提供工作台和预检命令。容器用于离线预检。

汇集各平台产物后运行 packaging/bundle.py checksums，检查 ZIP_FILES 中的文件、随包文档相对链接和产物清单。请勿分发凭据、原件、工作区和任务数据库。

## 许可范围

项目自身源文件沿用 MIT。原生程序随附 notices/，容器对应 /usr/share/doc/scan/。清单来自冻结后的 Python 模块和原生库，wheel 安装环境的完整依赖以 uv.lock 和实际安装结果为准。PyMuPDF 采用 GNU AGPLv3 或 Artifex 商业许可，见 [Artifex 许可说明](https://artifex.com/licensing/)。公开分发前需确认适用许可，按所选方式履行对应源码、声明和其他分发义务，并核对 Windows 运行库、容器系统包及原生依赖。客户端源码 ZIP 没有打包全部第三方对应源码。当前检查属于构建清单核验，不构成法律意见或公开分发授权。
