# vendor/wheels：dmparser 的随项目分发 wheel

`dmparser`（达梦 SQL 解析器的 Python 绑定，ctypes）未发布到任何包仓库，它的 wheel 作为项目文件随本仓库分发，依赖声明固定精确版本 `dmparser==0.1.0`。本目录只放 `dmparser` 的 wheel 与本说明文件，是依赖的查找来源：

- 本地与 CI：`pyproject.toml` 的 `[tool.uv]` `find-links = ["vendor/wheels"]`，`uv lock` / `uv sync` 按平台标签各选各的 wheel；其它平台没有可装的 wheel 时直接报错，不回退到其它来源。
- Docker 镜像：pip 不读 `[tool.uv]`，`Dockerfile` 把本目录拷进运行期镜像，安装命令用 `pip install --find-links /app/vendor/wheels /wheels/*.whl`，装完删除该目录。

## wheel 清单

wheel 由 dm-sql-parser 侧产出，本项目不构建。两个 wheel 的 Python 绑定里的 registry 指纹相同（`2227638b2be44909`），1322 个 kind 的名字与整数值逐项相同。

| 文件 | 平台与内容 | 字节数 | SHA-256 |
| --- | --- | --- | --- |
| `dmparser-0.1.0-py3-none-win_amd64.whl` | Windows x64；只含 `dmparser.dll` | 520798 | `7c8b06ad3f080ac5b4acf648d8bda30b3ebae85b72dfd86cf8f177cfdebb9cf0` |
| `dmparser-0.1.0-py3-none-manylinux_2_14_x86_64.whl` | Linux x64，glibc 2.14 及以上；只含 `libdmparser.so` | 509722 | `8d96b8537a8c61e0a6ac4ae441a7d7ccde2da7e926b3a53e7fcd85dcbb0a2e42` |

## 换版本

语法树的 kind 编号与节点形状是守卫与共享库之间的隐式约定，所以依赖声明采用精确版本，升级是一次有意识的变更。换版本时：

1. 用新版 wheel 替换本目录里的 wheel 文件，更新上表的文件名、字节数与 SHA-256。
2. 同步 `pyproject.toml` 的 `dependencies` 里的版本声明。
3. 重新 `uv lock` 并提交 `uv.lock`，然后重跑依赖接入验证（feature ast-sql-guard 的 §3）。

## 更换来源

将来改从包仓库安装时，只改上面列的配置（依赖声明、`[tool.uv]`、`Dockerfile`），并删除本目录；守卫代码不出现 wheel 的路径、版本号与平台名，不需要改动。
