# 文件助手（doc-assistant-macos）

> macOS 原生文档批量替换工具：**本地规则识别 + 本地小模型（Qwen3-4B）查漏补缺**，把文档里的人名、地名、公司、住址、手机号、身份证号、产权证号等批量替换为化名/掩码，生成 Markdown 映射表；替换后可就原文件**按映射表反向还原**。全程本机运行，文档不上传。

这是 [doc-assistant-android](https://github.com/dead0island/doc-assistant-android) 的 macOS 重写版：保留了「规则识别 + 映射表 + 还原」的思路，并加入长期表复用、拼音缩写化名、本地大模型查漏补缺、候选清单勾选、映射表 Markdown 化、docx 元数据清理等能力。

---

## 功能特性

- **规则识别（离线、全量、毫秒级）**：人名（角色词锚定 + 名用字白名单 + 全文频次补扫）、公司（后缀回溯）、住址、手机号、身份证号、产权证号。
- **本地模型查漏补缺（可选）**：从全文均匀抽样若干段交给本地 Qwen3-4B（LM Studio / MLX，OpenAI 兼容接口 `127.0.0.1:1234`），补充规则没覆盖的人名/地名；所有模型结果都会回到原文做**全文核验 + 字符集/长度/跨类型冲突校验**，原文中不存在的词直接丢弃。模型离线时自动退化为纯规则识别。
- **长期表（固定项免识别）**：`~/Library/Application Support/文件助手/长期表.md` 存放每份文档都一样的固定替换项（`王明-wm`）；识别时自动沿用这些「原名 → 替换名」，不再对它们做规则/模型识别，只按当次文档重算出现次数。点 App 的「长期表」可直接编辑，也可在候选清单里勾选后点「已勾选写入长期表」。勾选「仅用长期表」则连规则识别和本地模型一起跳过，秒出映射表。
- **Markdown 映射表**：一行一项 `原名-改后名字-出现次数`，默认化名是**拼音首字母缩写**，例如 `王明-wm-10`；缩写相同时按正文出现顺序追加数字：`王铭-wm1-12`、`王茗-wm2-3`…。直接改中间的化名即可自定义；删掉某行或行首加 `#` 表示不替换该项。
- **候选清单（App）**：识别后可在界面里逐项勾选/取消、改化名、手动添加漏掉的词（自动生成化名并统计出现次数），也可切到纯文本模式直接编辑映射表。
- **保留格式的 docx 替换**：同一段落内跨 run 拼接后替换，表格、页眉页脚、脚注都能改；长词优先（`王丹丹` 不会被 `王丹` 抢先匹配），替换结果不会被二次替换；同时清空作者/最后修改者/公司等元数据（`docProps/core.xml`、`docProps/app.xml`）。
- **按映射表还原**：对替换后的文档做反向替换（化名 → 原名），**保留你对替换后文件做过的任何修改**（手动改写、新增段落、调整格式等），不依赖备份。元数据不会恢复。
- **隐私**：识别与替换全部在本机完成；本地模型只访问 `127.0.0.1:1234`；不联网、不上传文档。
- **性能**：约 32 万字的 docx（含 30MB 媒体）规则识别约 0.4 秒、替换/还原约 0.7 秒、峰值内存约 65MB；图片等条目流式拷贝不整包驻留内存。

支持格式：`.docx`、`.txt`、`.md`（老式 `.doc` 请先用 Word/WPS 另存为 `.docx`）。

---

## 下载安装（Release）

从 [Releases](../../releases) 下载最新的 `FileHelper-v1.1.0-macOS-arm64.zip`（约 33MB，Apple Silicon，内置独立 Python 3.13 运行时、lxml 与离线拼音库，**无需自己安装 Python 或任何依赖**）。该版本已包含「长期表 / 拼音缩写化名」：

1. 解压得到 `文件助手.app`，拖到「应用程序」。
2. 首次打开若提示「无法验证开发者」（ad-hoc 签名，非 App Store 公证），请**右键点 App → 打开**，或执行：
   ```bash
   xattr -dr com.apple.quarantine /Applications/文件助手.app
   ```
3. 本地模型查漏补缺需要另装 LM Studio + Qwen3-4B 并开启本地服务（见下方环境要求）；不装也能用纯规则识别。

## 环境要求

- macOS 13 及以上（Apple Silicon 推荐；Release 二进制为 arm64）
- 自行从源码构建需要：Xcode 命令行工具（`swiftc`、`sips`、`iconutil`、`codesign`）、Python 3.9 及以上 + `lxml` + `pypinyin`（拼音缩写化名；没有 pypinyin 时引擎会自动退回内置 GB2312 首字母表，依旧可用）
- （可选）[LM Studio](https://lmstudio.ai/) 并加载支持 MLX 的 Qwen3-4B（约 3GB 磁盘 / 约 4GB 内存，8GB 统一内存的 Mac 可流畅运行），开启本地服务 `127.0.0.1:1234`；不装模型也能用，只是没有查漏补缺

## 构建 App

### 方式 A：自包含发布包（推荐用于分发，Release 即由此构建）

```bash
# 1) 下载独立 Python 3.13 运行时到 app/python-runtime，并安装匹配的 lxml / pypinyin 到 app/pylib
zsh scripts/prepare-python-runtime.sh

# 2) 编译打包（自动生成图标、ad-hoc 签名；会把 python-runtime 与 pylib 一起打进 App）
cd app && ./build.sh

# 3) 安装
ditto "app/文件助手.app" /Applications/文件助手.app
```

打包后 App 自带 Python，不再依赖用户机器上的 python3 / lxml。

### 方式 B：使用本机 Python（开发调试更快）

```bash
# 1) 安装引擎依赖（lxml + pypinyin）
python3 -m pip install -r engine/requirements.txt
# 可选：把依赖随 App 一起打包
python3 -m pip install lxml pypinyin --target app/pylib

# 2) 编译打包（自动生成图标、ad-hoc 签名）
cd app && ./build.sh

# 3) 安装
ditto "app/文件助手.app" /Applications/文件助手.app
```

App 启动引擎时按顺序查找 Python：环境变量 `FILEHELPER_PYTHON` → App 内置 `Resources/python/bin/python3` → `/opt/homebrew/bin/python3` → `/usr/local/bin/python3` → `/usr/bin/python3`。用方式 B 且系统 `python3` 没装 `lxml`（或版本与 `app/pylib` 不匹配）时，建议用方式 A，或设置 `FILEHELPER_PYTHON` 指向已安装 lxml 的 Python。

## 使用

### App（图形界面）

1. 打开 `文件助手.app`，点「添加文档」或把文档/文件夹拖进窗口（支持多选，队列逐个处理）。
2. （只需做一次）点 **长期表**，把每份文档都一样的固定项按 `原名-替换名` 写进去，例如 `王明-wm`、`某有限公司-yxgs`；保存后每次识别自动沿用，不用再识别。也可在候选清单里点「已勾选写入长期表」批量导入。
3. 点 **① 识别并生成候选**：长期表固定项 + 规则全量扫描 + 本地模型按设定段数抽样查漏补缺；生成 `文档名_映射.md` 与 `文档名_候选.json`。若文件里的替换项全在长期表里，勾选 **仅用长期表** 可跳过规则与模型，瞬间生成映射表。
4. 点 **候选/映射**：在候选清单里勾选要替换的项、修改化名、手动添加漏项，或切到「文本编辑」直接改 Markdown。
5. 点 **② 逐个替换**：输出 `文档名_替换后.docx`（原文件不改动），界面提示命中次数。
6. 之后可以任意编辑 `_替换后` 文件。需要还原时有两种方式：
   - 文档仍在列表里（状态「已替换」）：点该行的 **还原**。
   - **重启过 App 或清空了列表**：点工具栏的 **还原文件**，选 `_替换后` 文档，会打开还原面板。
   还原面板里可以**手动指定映射表**（点「选择映射表…」挑一个 `_映射.md`），也可以留空由引擎自动定位（历史记录 → 同目录 `_映射.md` → 长期表）。手动指定后标记变为「手动指定」，想改回自动点「改回自动」。
   还原会生成 `文档名_还原.docx`，把映射表里的化名换回原名，你对替换后文件做的修改都会保留（找不到当次 `_映射.md` 时会退回用长期表还原）。若所选映射表与文档不匹配（0 处命中），界面会如实提示「未还原任何内容」并保留还原按钮，方便换一张表重试。

### 命令行 / 双击脚本

```bash
# 识别并生成映射表（长期表自动沿用；--no-llm 只用规则；--no-longterm 忽略长期表）
python3 engine/batch_replace.py scan 文档.docx --samples 10

# 只用长期表：跳过规则识别与本地模型，直接生成当次映射表
python3 engine/batch_replace.py scan 文档.docx --only-longterm

# 查看 / 编辑长期表（也可用 --edit 打开默认编辑器）
python3 engine/batch_replace.py longterm --path
python3 engine/batch_replace.py longterm --add '王明-wm' --add '王铭-wm1'
python3 engine/batch_replace.py longterm --add-from 文档_映射.md --remove 王丹

# 按映射表替换（先 --dry-run 可只统计不改文件）
python3 engine/batch_replace.py apply 文档.docx 文档_映射.md

# 按映射表反向还原（保留对替换后文件的修改）
python3 engine/batch_replace.py restore 文档_替换后.docx --map 文档_映射.md

# 一站式：识别 → 回车确认 → 替换
python3 engine/batch_replace.py run 文档.docx
```

也可以直接双击 `scripts/双击使用-批量替换.command`：把文档拖进终端窗口 → 识别 → 在文本编辑器里核对映射表 → 回车替换。

### 映射表格式

```text
# 原名-改后名字-出现次数（改中间的化名即可自定义；删掉某行或行首加 # 表示不替换）
# --- 人名 ---
王明-wm-10
王铭-wm1-12
张伟-zw-3
# --- 公司 ---
北京华远科技有限公司-bjhykj-2
# --- 手机 ---
13812345678-138****5678-1
```

- 人名/地名/公司：默认拼音首字母缩写（`王明 → wm`），缩写相同、已被占用或正文中已出现时按出现顺序追加数字（`wm1`、`wm2`…）；长名称最多取前 8 个字母。住址保留省市区 + `****`；手机 `138****5678`；身份证前 6 后 4 中间星号；产权证号固定掩码。
- 长期表用同样的行格式（次数可省略）：`王明-wm`；长期表项固定「原名 → 替换名」，不会被重新识别或改写化名；删掉某行/加 `#` 即停用。
- 出现次数仅作参考与展示；**正向替换和反向还原都不按次数截断**，以当前文档实际内容为准。
- 还原时只针对映射表中启用（未加 `#`）的行反向替换；化名若同时是正文普通词，还原后会有校验提示。

## 工作原理

```mermaid
flowchart LR
    A[文档 docx/txt/md] --> B[规则识别<br/>人名/公司/住址/手机/身份证/产权证]
    A --> C[本地 Qwen3-4B<br/>抽样查漏补缺]
    L[长期表 长期表.md<br/>固定项免识别] --> D
    B --> D[候选合并 + 拼音缩写化名<br/>全文核验、长词优先计数]
    C --> D
    D --> E[映射表 _映射.md<br/>+ 候选清单 _候选.json]
    E --> F[替换：跨 run 段落级改写<br/>清空文档元数据]
    F --> G[文档_替换后.docx]
    G --> H[用户可继续手动大改]
    H --> I[还原：按映射表反向替换<br/>化名 → 原名，保留手动修改]
    I --> J[文档_还原.docx]
```

**为什么还原则用映射表而不是备份？** 替换后你往往会继续增删改文档内容，备份字节级恢复会把后续修改全部抹掉；按映射表反向替换只动化名，其他内容原样保留。

### 性能要点

- 候选去包含 `drop_contained` 用 O(n log n) 扫描线，替换原先的 O(n²) 双层比较；大量出现的人名按区间覆盖索引过滤。
- docx 改写逐条目处理：只把文本 XML 读进内存解析，图片/字体/嵌入对象等用 1MB 缓冲流式拷贝。
- 含本地模型的识别耗时主要由模型推理决定（10 段抽样约 1.5–2 分钟，视文档长度与机器而定）；规则部分始终全量且很快。可在界面里调低「模型抽样」段数（4–16）换取速度。

## 目录结构

```text
doc-assistant-macos/
├── app/
│   ├── Sources/main.swift      # SwiftUI 前端（单窗口、文档队列、候选清单、日志）
│   ├── tools/make_icon.swift   # 用代码绘制 App 图标（1024px PNG，build.sh 再转 icns）
│   └── build.sh                # 编译 + 打包 + 签名 → 文件助手.app
├── engine/
│   ├── batch_replace.py        # 识别 / 长期表 / 替换 / 还原 / 拼音缩写化名 引擎（Python）
│   └── requirements.txt        # lxml、pypinyin
├── scripts/
│   ├── prepare-python-runtime.sh   # 下载独立 Python 运行时 + 安装匹配 lxml / pypinyin（自包含发布用）
│   └── 双击使用-批量替换.command
├── .gitignore
└── README.md
```

构建产物（`app/build/`、`app/*.app/`、`app/AppIcon.icns`、`app/pylib/`、`app/python-runtime/`）均被 `.gitignore` 忽略，不会提交进仓库。

运行数据保存在 `~/Library/Application Support/文件助手/`：`history.json` 用于还原时定位映射表，`长期表.md` 为你自己维护的固定替换项（纯文本，只在本机）。

## 已知限制

- 仅支持 macOS 13+，仅支持 `.docx` / `.txt` / `.md`。
- 字段被 Word 拆到不同段落或不同文本框之间时可能匹配不到（同一段落内跨 run 可正常匹配）。
- 化名由拼音首字母缩写自动生成，若正文本身也出现同形英文缩写，引擎会自动加数字避开；极端情况仍请留意界面提示的冲突警告，或手动改化名。
- 替换会清空作者/公司等文档元数据，还原不会恢复这些元数据。
- 本地模型查漏补缺是抽样进行（默认 10 段 × 1800 字），长文档中未被抽样到的冷门人名可能漏掉，可在映射表末尾手动补一行，或在候选清单里手动添加。
