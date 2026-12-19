#!/bin/zsh
# 准备「自包含」发布版所需的运行时（都放在 app/ 下，均已被 .gitignore 忽略）：
#   1) app/python-runtime/  独立的 Python 3.13（python-build-standalone，约 63MB 解压后体积）
#   2) app/pylib/           与内置 Python 匹配的 lxml、pypinyin（离线拼音首字母）
# 之后运行 app/build.sh，会把它们一起打进 文件助手.app，用户无需自行安装 Python / lxml。
# 仅支持 Apple Silicon（arm64）。用法：zsh scripts/prepare-python-runtime.sh
set -e
HERE="$(cd "$(dirname "$0")/.." && pwd)"
APP="$HERE/app"
PY_VER="3.13.18"
PBS_TAG="20261215"
TARBALL="cpython-${PY_VER}+${PBS_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}/cpython-${PY_VER}%2B${PBS_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
RT="$APP/python-runtime"
LXML_VER="${LXML_VER:-6.2.1}"
PINYIN_VER="${PINYIN_VER:-0.55.0}"

# 全程不生成 __pycache__，避免被打进 App 后污染签名封印
export PYTHONDONTWRITEBYTECODE=1

if [[ "$(uname -m)" != "arm64" ]]; then
  echo "该运行时为 arm64（Apple Silicon）构建，当前架构：$(uname -m)" >&2
  exit 1
fi

if [[ ! -x "$RT/bin/python3" ]]; then
  TMP="$(mktemp -d /tmp/filehelper-pyrt.XXXXXX)"
  echo "== 下载独立 Python ${PY_VER}（约 23MB）"
  curl -fL --retry 3 -C - -o "$TMP/py.tgz" "$URL"
  tar xzf "$TMP/py.tgz" -C "$TMP"
  rm -rf "$RT"
  mv "$TMP/python" "$RT"
  rm -rf "$TMP"
fi
"$RT/bin/python3" --version

echo "== 安装 lxml ${LXML_VER} / pypinyin ${PINYIN_VER} 到 app/pylib（供内置 Python 使用）"
rm -rf "$APP/pylib"
mkdir -p "$APP/pylib"
"$RT/bin/python3" -m pip install --no-cache-dir --disable-pip-version-check \
    --target "$APP/pylib" "lxml==${LXML_VER}" "pypinyin==${PINYIN_VER}"

echo "== 自检"
PYTHONPATH="$APP/pylib" "$RT/bin/python3" -c "import lxml.etree as e; from pypinyin import lazy_pinyin, Style; print('lxml', e.LXML_VERSION, 'pypinyin', ''.join(lazy_pinyin('王明', style=Style.FIRST_LETTER)), 'ok')"
du -sh "$RT" "$APP/pylib"
echo "完成。接着运行：cd app && ./build.sh"
