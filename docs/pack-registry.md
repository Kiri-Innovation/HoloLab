# HoloLab 包注册表

节点 `pack_sources` 配置额外的注册表根地址，默认官方源
`https://packs.xenotech.studio/` 排在首位。显式 CLI `--source` 可覆盖
安装、解析和状态查询的源列表。HTTP(S) 精确查询读取
`/packs/<scope>/<name>/`，再按发布记录的 `archive` 相对源根下载。
`/packs/` 用于列出包名。源配置填写根地址。精确查询无需下载全站索引。
本地可写 `file://` 注册表保存 `index.json` 和
`objects/<archive_sha256>.tar.gz`。线上读写接口见
[注册表 API](../website/content/zh/contributor/registry-api.md)。

算法仓库维护固定的 `packs/<name>/`，版本写在 `manifest.yaml` 中。
需要保留的版本先发布到社区注册表，再在原目录升版。正式版本使用三段数字，
发布后代码和清单均不可变。通过 `hololab pack install scope/name@MAJOR.MINOR.PATCH`
恢复指定版本，有历史代码哈希时传 `--expected-hash`。旧无作用域包名按
`kiri/` 别名解析。版本范围和自动选最新不适用于这个命令。
节点扫描、库存和中央索引的关系见[写包指南](writing-a-pack.md#what-the-node-scans)。

## 索引与发布

索引包含 format=1、authority、以 canonical name@version 为键的 releases。
每条记录包含 name/version、code_sha256、archive_sha256、archive/manifest 相对地址、
archive_bytes/unpacked_bytes、env/requires、external、完整 evidence、published_at/publisher、
yanked/yank_reason/yank_updated_at。哈希提供完整性；发布者字段不是签名。
源的可信度依赖本地目录权限或 HTTPS 源配置。

`pack publish` 使用已有 Scope.entries 枚举热/冷内容，沿用 `.packignore`，
选中的 manifest 与忽略文件仍必入身份。保持 root 与 manifest 的相对布局，
只在归档中将 dev 的末尾 `+` 去掉；源目录不改。发版刷新冷基线，复制后重算身份，
与源不一致则拒绝。包体记录符号链接本身，不跟随；外部依赖不会自动打进包。
因此成功发布不等于任意算法均可独立搬运或环境可复现。

### 包级源码排除

`root/.gitignore` 与 `root/.packignore` 保持原有 gitignore 语义，包括 `!`
和父目录必须先重新包含的规则。若 manifest 目录与 root 不同，额外读取
`manifest_dir/.packignore`：其中的路径也相对 root，但仅应用于当前 manifest。
最终内容是 root 规则的热/冷内容再减去本包排除项；其他包的规则不会被加载。

包级规则只允许排除，遇到 `!` 重新包含或含 `..` 的路径段直接报错；注释、
通配符和转义的字面量 `\!`、`\#` 可用。规则匹配从不用于访问 root 外的文件。
包级控制文件必须是普通文件，不能是符号链接。选中 manifest、setup 脚本和
两级 ignore 控制文件继续受保护，不能被规则排除。包级规则可排除 cold 内容。

包级文件进入身份与发布归档，修改、增加或删除都会使原身份校验失败；冷基线
也按本包规则隔离。没有独立包级文件时，原身份格式和哈希不变。如果 manifest
目录就是 root，同一个 `.packignore` 仍只按原有 root 规则处理，不重复读取。
哈希、执行前校验、内容展示和发布继续共用 `Scope.entries()`。

本地发布者用 flock 串行化；先持久化内容对象，再原子替换索引。同版本重复发布一律拒绝，
不同身份给出冲突。对象不可覆盖；失败可能留下未引用对象，v1 没有自动回收。
索引最大 16 MiB，归档最多 200,000 条目。旧包无需迁移。

### 发布到官方注册表

`pack publish` 总是需要可写的本地 `--source file://…`。传入
`--publish-to https://packs.xenotech.studio/` 会将归档提交到远程，
并在远程成功后更新本地索引。CLI 从 `--token-env` 指定的环境变量
读取凭据，默认变量名为 `PUBLISHER_TOKEN`。凭据放在仓库之外的
权限为 `0600` 的文件中，通过发布者环境加载。命令行仅传变量名。

保留归档所需的源码、adapter、依赖声明、setup、权重规格及实际适用的许可文件。
检查归档排除本机环境、缓存、数据集、运行产物、密钥和权重文件。
临时验证优先使用 `file://`。确需验证公共发布时使用独立测试身份，
并与注册表维护者确认验收后删除测试版本的数据库记录和 COS 归档。
正式版本撤回使用 yank。

## 安装与三态

`pack install/resolve` 优先本地：已有包不重复下载，源离线仍可用。
有期望哈希或安装收据时比较完整身份；旧本地包没有这两者时明确标为
“未提供期望哈希，不声称中央认证”，不伪造中央匹配。

- 找到且哈希匹配：可安装；索引命中但未下载时明确“包体将在安装时校验”。
- 找不到：明确错误；有源不可达时报告源不可达，不伪称不存在。
- 找到但哈希不匹配：硬停，不覆盖、不回退另一源、不提供强制安装。

安装先检查传输 SHA-256 与字节数，再安全解包，重算热、冷、manifest 总身份。
拒绝路径穿越、硬链接、特殊文件与通过符号链接写文件。成功后原子提升目录。
落点为 `<destination>/<scope>/<name>@<version>/content/`，保留原相对布局；
外层 `.hololab-install.json` 保存来源、发布记录和安装时身份，位于哈希范围外。
扫描器识别收据。节点 `config.yaml` 可独立指定社区包安装目录：

```yaml
installed_packs: /home/user/hololab-installed-packs   # 旧名 install_dir 仍可读取
pack_dirs:
  - /home/user/my-algorithm-repo  # scans its packs/ container
```

`installed_packs`（原名 `install_dir`，旧配置照常加载，保存时写成新名；两者同时出现且不一致时拒绝）
必须是绝对目录路径，首次安装时自动创建。它隐式加入扫描和文件服务，
并排在 `pack_dirs` 前：同名同版本优先使用安装目录中的包；内置包的保留命名空间规则不变。
无需把它重复写入 `pack_dirs`。`pack_dirs` 继续用于本地开发包来源。
修改配置文件后重启节点；也可在 NODE SETTINGS 的 Install dir 中编辑，保存后立即重扫并更新文件服务。
清空该字段会恢复节点数据目录下的默认安装目录；输入框提示显示节点计算出的默认路径。
之后页面安装完成会立即重扫注册，无需再重启。
安装弹窗只读显示节点报告的目标目录，不提供目录编辑框。

未配置 `installed_packs` 时，页面和 CLI 一律安装到 `node_data_dir()/installed_packs`，通常为
`~/.hololab/node/installed_packs`（数据根遵循 `HOLOLAB_HOME` / `XDG_DATA_HOME`）。默认目录也隐式扫描。
旧默认目录 `node_data_dir()/packs` 里只要还有安装收据，就继续隐式扫描（排在新目录之后），
节点启动时提示迁移；不会自动搬动。
`pack_dirs` 仅指定本地开发包来源，不再决定下载落点。升级后未配置 `install_dir` 的部署
将从原先开发目录的安装落点切换至默认数据目录；已有包不迁移，仍按原扫描配置加载。
CLI `pack install --destination` 优先于 `install_dir`；指定其它目录时仍需将该目录加入
`pack_dirs` 才能长期扫描，安装命令不会自动修改配置。已有同版本且哈希匹配的本地包
仍直接复用，不因设置 `install_dir` 自动迁移或重新下载。环境依赖仍需单独准备。
运行沿用已有的 manifest/ignore 优先、热范围启动前校验；冷代码仍只记基线。
注册表不可变不等于安装目录只读，也不保证运行途中源码不变。

## yank 与历史

CLI 的 `pack yank` 和 `pack unyank` 操作本地 `file://` 索引。
官方源用注册表 API 的鉴权写接口。

`yank` 拒绝新安装，不删除对象；已有安装与精确历史身份仍可解析。
`unyank` 可恢复，重复相同操作幂等，仅改变 yank 元数据，不改发布身份。
离线解析不要求查询中央；UI 安装收据状态明确标注“安装时记录”，可以手动查询当前状态。
旧节点不支持查询时说明需升级，不影响原有运行。

发布后按包名、dev 对应版本与代码哈希扫描快照。匹配结果写独立
`published_as_notes` 表，不改 snapshot.graph_json 或旧 code_evidence。
无身份的历史快照不补算、不关联。注记失败不撤销已成功发布，CLI 明示并提供
`pack annotate` 修复；可用 `--snapshot-db` 指定数据库。

## 本地自验

用临时目录分别存放源包、索引和安装结果。以下命令假定
`/path/to/self-contained-pack/manifest.yaml` 声明
`community/registry-linkcheck@0.0.1`。

```bash
DEMO=$(mktemp -d)
SOURCE="file://$DEMO/central"
printf 'installed_packs: "%s"\n' "$DEMO/installed" > "$DEMO/node.yaml"

hololab pack publish /path/to/self-contained-pack --source "$SOURCE" --publisher local --snapshot-db "$DEMO/snapshots.sqlite"
hololab pack install community/registry-linkcheck@0.0.1 --config "$DEMO/node.yaml" --source "$SOURCE"
hololab pack resolve community/registry-linkcheck@0.0.1 --config "$DEMO/node.yaml" --source "$SOURCE"
hololab pack yank community/registry-linkcheck@0.0.1 --source "$SOURCE" --reason regression
hololab pack status community/registry-linkcheck@0.0.1 --config "$DEMO/node.yaml" --source "$SOURCE"
hololab pack unyank community/registry-linkcheck@0.0.1 --source "$SOURCE"
```

临时数据库不存在时，注记扫描报告 `no_snapshot_database`，不创建历史。
显式指定这些临时路径可隔离现有节点和注册表。可运行
`python -m pytest tests/test_pack_registry.py tests/test_pack_registry_urls.py -q`
检查不可变约束、三态解析、哈希校验、yank、离线运行、本机 HTTP 镜像和不安全归档的拒绝。
目标环境和实际执行需要单独验收，见[写包验证步骤](writing-a-pack.md#7-verify-the-pack-at-three-levels)。

## Versioned Type Packs

A Type Pack has a global `name` (the registry's `typename`). Use a
three-part release `version` and a Python module/class in `codec`.
This module is a single `.py` file next to the manifest. Use a distinctive
module name. The class implements `hololab.typed_values.HType`.

```yaml
apiVersion: hololab.dev/v1
kind: Type
name: example-points
version: 0.1.0
codec: example_points_codec:Points
dependencies: [example-cameras@0.1.0]
```

Omit `dependencies` when the codec is self-contained. Codec modules may
import the canonical modules of their declared Type Pack dependencies.
Type Packs can include preview and summary assets. The installed dependency
lock is used by the worker. The existing gateway preview registry continues
to discover configured source definitions and built-in previews.

Use `--publisher-scope` to select a Type Pack's authorized release scope.
The first successful release establishes the global name's owner. Leave
`--publish-to` out to publish only to a writable local registry directory.

```bash
hololab pack publish ./example-points \
  --source file:///absolute/path/to/staging-registry \
  --publisher example --publisher-scope example \
  --publish-to https://registry.example --token-env PUBLISHER_TOKEN
```

The HTTP client posts multipart `metadata` and `archive` to
`/types/publish`. It reads `GET /types/<typename>/` and selects the exact
`typename@version` release from the response. The archive path is relative
to the registry root. Read requests use the same source as the algorithm.
A static file authority uses `types/<typename>/index.json`.

In an algorithm manifest, bind the exact release to each relevant typed
port. The port name must be unambiguous and non-union.

```yaml
exec:
  typed:
    api: 1
    entry: main.py:run
    type_packs:
      points: example-points@0.1.0
```

Import `Points` from `example_points_codec` in the entry. The typed worker
uses the same module and class for port reads, validation, and writes in the
algorithm's Python environment. Existing built-in codecs and
`custom_codecs` still apply to other ports. Declare third-party Python
dependencies in the algorithm's runtime requirements.

`hololab pack install SCOPE/ALGORITHM@VERSION --source REGISTRY` resolves
and verifies all declared Type dependencies. The installation keeps
`.hololab-types.json` beside its algorithm receipt and extracts its pinned
Type payloads under `.types/` in the same installation directory. The lock
records the source, port bindings, exact releases, ownership and digests.
A failed dependency install leaves the algorithm undiscoverable. Reinstall
of a valid local copy uses its existing lock. Separate algorithm
installations own their dependency copies, even when they resolve the same
global Type version. This client has no pack uninstall command.
