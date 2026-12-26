# Scan 客户端分发与验收

本文介绍完整客户端。Windows 工作台可连接[家庭算力机整书服务](WHOLE_BOOK.md)，传统逐页模式使用 PaddleOCR-VL 1.8 网关。客户端只需要 CPU，镜像没有 CUDA 或 OCR 权重。预检、复核和导出可在本地执行。识别需要能访问匹配的网关。配置远程网关意味着向该节点发送待识别内容。

本版构建脚本生成的源码和原生平台 ZIP 都附带独立的 [scan.py](../scan.py) 和使用文档。单独使用脚本只需要 Python 3.11+ 和可用的服务连接，详见 [首页](../README.md)。旧版压缩包、wheel 和容器不保证包含该脚本。

## 启动本地界面

M9 起，Windows 解压后双击 scan.exe 自动打开本地工作台。Linux 运行 `./scan web`。CLI 各子命令保持可用。桌面工作台仅监听本机回环，容器镜像仍主要用于 CLI。使用步骤见 [工作台说明](WORKBENCH.md)。

## 选择安装包

校验下载文件后再解压。Linux 在下载目录运行 `sha256sum -c SHA256SUMS --ignore-missing`。Windows 用 `Get-FileHash 文件名 -Algorithm SHA256` 对照清单。清单用于检查传输完整性，当前包没有代码签名。

| 文件 | 用法 |
|---|---|
| scan-0.1.0-windows-x64-portable.zip | 推荐。完整解压，保留同目录的 _internal，在 PowerShell 运行 `.\scan.exe --help` |
| scan-0.1.0-windows-x64.zip | 单文件程序，启动时需要可写且允许加载动态库的临时目录 |
| scan-0.1.0-linux-x64.zip | 解压后运行 `chmod +x scan && ./scan --help`。基于 Ubuntu 24.04 x86-64 构建，需 glibc 2.39 兼容环境和 libz |
| scan-linux-x64.docker.tar | Linux amd64 容器归档，使用下方 Docker 命令 |
| scan-0.1.0-py3-none-any.whl | Python 3.12+，用 `python -m pip install ./scan-0.1.0-py3-none-any.whl` 安装，依赖另行下载 |
| scan-0.1.0-source.zip | 本次客户端源码、构建脚本和依赖锁文件 |

本机运行 SSH 隧道或预上传需安装 OpenSSH，并先验证主机指纹和配置非交互认证。Windows 若提示 Could not create temporary directory，可直接使用便携版。原生 CLI 命令见 [命令参考](WORKBENCH.md#unified-cli)。示例中的服务器名需替换成自己的已登记节点。

~~~powershell
.\scan.exe server add gpu1 --url http://127.0.0.1:8080
.\scan.exe run .\books --server gpu1 --hourly-yuan 1.58
.\scan.exe status
.\scan.exe resume
~~~

## Docker

本地 M8 归档的镜像名为 `localhost/paddleocr-vl-scan:m8`。CI 生成的镜像名为 `paddleocr-vl-scan:local`。以 load 显示的名称为准。以下示例使用 Linux Bash，网关在宿主机可达的网络接口上监听。容器内 127.0.0.1 指容器自身。也可以改成局域网网关或同一 Docker 网络中的服务名。

~~~bash
docker load -i scan-linux-x64.docker.tar
image=localhost/paddleocr-vl-scan:m8
mkdir -p scan-work scan-state
docker run --rm --network=none "$image" --help
scan_client() {
  docker run --rm --user "$(id -u):$(id -g)" \
    --add-host=host.docker.internal:host-gateway \
    -v "$PWD/books:/books:ro" -v "$PWD/scan-work:/work" \
    -v "$PWD/scan-state:/state" "$image" "$@"
}
scan_client run /books --base-url http://host.docker.internal:8080 --output /work/books
scan_client status
scan_client resume
scan_client export --format jsonl -o /work/jsonl
~~~

保留相同的三个挂载路径。/state 存储任务和节点配置，/work 保存输出及断点。默认用户为 10001:10001，可使用有目录写权限的非 root UID。SSH 模式另需给容器用户配置已验证的 SSH 别名和密钥访问权限。不要将密钥复制到构建上下文。容器需要可执行的临时目录。

## 从源码构建

在洁净的源码目录使用 uv 0.11.14。Windows x64 使用 uv 管理的 Python 3.12.13。Ubuntu 24.04 安装 python3.12、libpython3.12t64 和 binutils，并设置 `export UV_PYTHON=/usr/bin/python3.12`。按目标平台分别执行，跨平台归档汇总时统一放入 dist/release。

~~~bash
uv sync --locked --group build
uv run --no-sync python packaging/freeze.py
uv run --no-sync python packaging/notices.py
~~~

Windows 上另外执行以下命令。

~~~powershell
uv run --no-sync python packaging/freeze.py --portable
uv run --no-sync python packaging/smoke.py dist/windows-x64/scan.exe
uv run --no-sync python packaging/smoke.py dist/windows-x64-portable/scan/scan.exe
uv run --no-sync python packaging/bundle.py windows-x64
uv run --no-sync python packaging/bundle.py windows-x64-portable
~~~

Ubuntu 上执行以下命令。Docker 构建上下文限定为已生成的 Linux 程序目录，禁止使用工作区根目录。测试服务仅监听本机回环，容器测试通过主机网络访问该合成网关。

~~~bash
uv run --no-sync python packaging/smoke.py dist/linux-x64/scan
uv run --no-sync python packaging/bundle.py linux-x64
uv build --wheel
uv run --no-sync python packaging/bundle.py source
docker build -f Dockerfile -t paddleocr-vl-scan:local dist/linux-x64
uv run --no-sync python packaging/smoke.py --engine docker paddleocr-vl-scan:local
docker save -o dist/release/scan-linux-x64.docker.tar paddleocr-vl-scan:local
# 合入两个 Windows ZIP 后执行
uv run --no-sync python packaging/bundle.py checksums
~~~

`packaging/bundle.py checksums` 在生成校验清单前检查每个 ZIP。缺少 `ZIP_FILES` 中的文件或随包文档的相对链接指向包外文件都会报错。新增使用说明时将文件列入 `ZIP_FILES`，再检查源码和原生平台包。

仓库的 distribution.yml 支持手动触发和 scan-v* 标签构建。工作流要求仓库测试目录，源码 ZIP 包含运行与打包所需文件、文档和独立冒烟脚本。工作流仅生成 Actions 构建产物，不创建公开 Release 或推送镜像。公开仓库中的构建产物可能被有访问权的用户下载。

## 许可范围

项目自身源文件沿用 MIT。原生程序随附 notices/，容器对应 /usr/share/doc/scan/。清单来自冻结后的 Python 模块和原生库，wheel 安装环境的完整依赖以 uv.lock 和实际安装结果为准。PyMuPDF 采用 GNU AGPLv3 或 Artifex 商业许可，见 [Artifex 许可说明](https://artifex.com/licensing/)。公开分发前需确认适用许可，按所选方式履行对应源码、声明和其他分发义务，并核对 Windows 运行库、容器系统包及原生依赖。客户端源码 ZIP 没有打包全部第三方对应源码。当前检查属于构建清单核验，不构成法律意见或公开分发授权。

## M8 家庭工作台单独打包

在已同步 build 依赖的 Windows 环境下运行 python packaging/freeze.py --m8 和 python packaging/notices.py --m8。将 docs/WHOLE_BOOK.md 复制到 dist/m8/windows-x64-portable/scan 后打包整个 scan 目录。保留 _internal 和 notices，禁止打包用户凭据和工作区。使用方法见 [整书说明](WHOLE_BOOK.md)。
