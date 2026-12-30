# 从源码构建 OneSteep

需要 macOS、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Swift 工具链。可用 `xcode-select --install` 安装 Apple 命令行工具。用 uv 提供的可重定位 CPython 3.12 构建应用。

```sh
git clone https://github.com/CoffeeTea-CT/onesteep.git
cd onesteep
uv python install 3.12
uv run --no-project --managed-python --python 3.12 --with-requirements requirements.txt sh -c 'exec python -B build_app.py --runtime-root "$(command -v python)"'
```

构建产物在 `~/Library/Caches/OneSteep/build.nosync/OneSteep.app`。源码包含预构建编辑器。只有重建编辑器时才需要 npm，运行 `bash editor/build.sh`。

如需把应用安装到个人应用程序目录，在仓库根目录运行下面的命令。安装器会写入本机的应用、命令和服务配置，如有正在运行的后台服务，请先等待任务完成。

```sh
uv run --no-project --python 3.12 python -B deploy.py install
```

## 测试与打包

在隔离的临时 HOME、TMPDIR 和 CODEX_HOME 中运行测试。Node.js 用于界面测试，Python 用于后台及安装测试。测试时使用临时项目和模拟账号，避免操作个人会话或正在运行的服务。

```sh
uv run --no-project --python 3.12 --with-requirements requirements.txt python -B -m unittest discover -s tests
node --test tests/*.cjs tests/*_test.mjs
```

`package_app.py` 为部署器生成仅含应用的内部 ZIP 和 `release/LATEST`。对外下载的分享包另含新手教程和许可证，不能拿它替换内部 ZIP。请勿把账号配置、运行数据或个人工作区一起分发。

涉及 DeepSeek Harness 会话标题时，在已安装 DSH 的 Mac 上再运行 `STEEP_TEST_NATIVE_DSH_TITLE=1 python -B -m unittest tests.test_dsh_agy_titles`。测试在临时目录内创建原生会话，验证写锁、改名、冲突保护与列表恢复。打包后要用包内解释器和代码复验，检查原生用例确实运行。

为 Apple 芯片的 2.28.8 生成分享包时，请先核对依赖版本和许可文件。完成上述构建后，在仓库根目录运行以下命令。

```sh
uv run --no-project --python 3.12 python -B package_app.py --app "$HOME/Library/Caches/OneSteep/build.nosync/OneSteep.app"
uv run --no-project --python 3.12 python -B package_share.py
```

上传 `release/OneSteep-2.28.8-macOS-arm64.zip` 及对应的 `.sha256` 文件。用空白工作区检查初始化路径，并核对分享包里的离线图文、提示词、手动指引、代码签名和依赖许可。发布前扫描内嵌压缩包、运行时配置和说明文档，确认不含构建者的个人路径或真实数据。
