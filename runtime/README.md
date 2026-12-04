# Windows x64 运行时

`Start-Jinxuan.bat` 从本目录启动 Python。ChatGPT 订阅通过 `codex/bin/codex.exe` 使用同包的 Codex CLI。复制项目时请保留这里的目录结构。

- `python/` 使用官方 CPython 3.13.17 Windows x64 嵌入包。项目的模块路径记录在 `python/python313._pth`。 [CPython 发行页](https://www.python.org/downloads/release/python-31317/)
- `python/Lib/site-packages/` 包含应用及其传递依赖。精确版本见 `requirements-win-x64.lock`，包内的许可文本随 wheel 保留。
- `python/msvcp140.dll` 是随应用加载的 Microsoft C++ 运行库 14.51.36247.0，供 PDF 等原生扩展使用。
- `codex/` 使用官方 Codex CLI 0.172.0 Windows x64 独立发行包，保留其资源与助手程序。 [Codex 发行页](https://github.com/openai/codex/releases/tag/rust-v0.172.0)

维护发行包时，在 Windows x64 上使用构建环境的 Python 3.13 将 wheel 安装到新解压的嵌入包。下列命令从项目根目录运行，`<staging>` 指包含新解压的 `python` 目录的暂存目录。

```powershell
py -3.13 -m pip install --only-binary=:all: --no-compile --target "<staging>/python/Lib/site-packages" -r runtime/requirements-win-x64.lock
```

复制同包的 `python313._pth`，并将匹配架构和版本的 `msvcp140.dll` 放在 `python.exe` 旁。打包时省略 pip 生成且绑定构建机 Python 的 `site-packages/bin/` 启动文件。更换组件后，重新运行测试并更新项目和运行时的校验表。校验表中的路径以项目根目录为基准。
