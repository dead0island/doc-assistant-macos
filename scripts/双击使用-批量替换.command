#!/bin/zsh
# 双击运行：拖入文档 → 识别（规则 + 本地模型查漏补缺）→ 核对映射表 → 替换
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE="$SCRIPT_DIR/../engine/batch_replace.py"
PY="${FILEHELPER_PYTHON:-$(command -v python3 || echo /usr/bin/python3)}"

clear
echo "============================================================"
echo "   文件助手 · 命令行版（人名 / 地名 / 公司 / 号码 等批量替换）"
echo "   支持 .docx / .txt / .md，原文件不会被修改"
echo "============================================================"
echo
echo "把要处理的文档直接拖到这个窗口里（或粘贴完整路径），然后按回车："
read -r doc

# 清理拖拽带来的引号、转义空格与首尾空白
doc="${doc#"${doc%%[![:space:]]*}"}"
doc="${doc%"${doc##*[![:space:]]}"}"
doc="${doc//\'/}"
doc="${doc//\"/}"
doc="${doc//\\ / }"
doc="${doc/#\~/$HOME}"

if [[ ! -f "$doc" ]]; then
  echo
  echo "找不到文件：$doc"
  echo "按任意键退出…"
  read -k1 -s
  exit 1
fi

echo
echo ">>> 开始识别（本地 Qwen3 会读 12 段样本，通常 1~2 分钟，请稍候，不要关闭窗口）…"
echo
"$PY" "$ENGINE" scan "$doc" --samples 12
rc=$?
if [[ $rc -ne 0 ]]; then
  echo
  echo "识别失败（退出码 $rc）。常见原因：本地模型没启动或正在被卸载，稍等重试即可。"
  echo "按任意键退出…"
  read -k1 -s
  exit $rc
fi

EXT="${doc:t:e}"
STEM="${doc:t:r}"
MD="${doc:h}/${STEM}_映射.md"

echo
echo ">>> 现在打开映射表：$MD"
echo ">>> 每行格式：原名-改后名字-出现次数（例：王明-王a-13）"
echo ">>> 改中间的化名即可自定义；删掉某行或在行首加 # 表示不替换这一项。"
echo ">>> 漏掉的词可在末尾手动加一行，例如： 某冷门人名-王戊-3"
open -e "$MD"
echo
echo "改好并保存、关闭映射表后，回到这里按回车开始替换（输入 q 再回车则取消）："
read -r ans
if [[ "$ans" == "q" || "$ans" == "Q" ]]; then
  echo "已取消，文档未被修改。映射表保留在：$MD"
  echo "按任意键退出…"; read -k1 -s
  exit 0
fi

echo
"$PY" "$ENGINE" apply "$doc" "$MD"
rc=$?
if [[ $rc -ne 0 ]]; then
  echo
  echo "替换失败（退出码 $rc），请查看上面的提示。"
  echo "按任意键退出…"; read -k1 -s
  exit $rc
fi

OUT="${doc:h}/${STEM}_替换后.${EXT}"
if [[ -f "$OUT" ]]; then
  open -R "$OUT"
else
  # 已存在同名时输出带时间戳，找最新的
  newest=("${doc:h}/${STEM}_替换后_"*(.om[1]))
  [[ -n "$newest" ]] && open -R "$newest"
fi

echo
echo ">>> 已完成！输出文件已选中显示在访达中，原文档未改动。"
echo ">>> 之后可以随意修改输出文件；需要还原时用："
echo ">>>   python3 \"$ENGINE\" restore \"$OUT\" --map \"$MD\""
echo ">>> 按任意键关闭本窗口…"
read -k1 -s
