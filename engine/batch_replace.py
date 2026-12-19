#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地文件助手引擎（人名 / 地名 / 公司 / 手机号等批量替换）

子命令：
  scan    文档.docx                 规则识别 + 本地模型查漏补缺 + 长期表，生成 文档_映射.md
  apply   文档.docx 文档_映射.md     按 md 映射替换，输出 文档_替换后.docx（保留格式）
  restore 文档_替换后.docx          还原：按映射表反向替换（化名 -> 原名），保留你对替换后文件的修改
  longterm                          查看 / 编辑长期表（每次自动沿用的固定替换项）
  run     文档.docx                 一站式：scan -> 确认 -> apply

说明：
  - 全部在本地完成：模型只访问 127.0.0.1:1234，文档不上传任何服务器。
  - 支持 .docx（保留格式，跨 run / 表格 / 页眉页脚 / 脚注都能替换）与 .txt / .md。
  - 映射文件是纯文本 Markdown，每行：原名-改后名字-出现次数（例：王明-wm-13）。
    默认化名为拼音首字母缩写，缩写相同时依次加数字（王铭-wm1-12、王茗-wm2-…）。
    改中间的化名即自定义；删掉某行（或行首加 #）= 不替换该项。
  - 长期表（~/Library/Application Support/文件助手/长期表.md）里的固定项每次识别直接沿用，
    不用重新识别；--only-longterm 可跳过规则与模型，只按长期表生成当次映射表。
"""
import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from bisect import bisect_right
from collections import Counter
from datetime import datetime
from pathlib import Path

# lxml 位置：优先本脚本同级的 pylib（App 打包或手动安装到此处），否则用当前 Python 环境里的 lxml
_HERE = os.path.dirname(os.path.abspath(__file__))
_p = os.path.join(_HERE, "pylib")
if os.path.isdir(_p) and _p not in sys.path:
    sys.path.insert(0, _p)
try:
    from lxml import etree
except Exception as e:  # pragma: no cover
    sys.stderr.write("缺少 lxml，请先安装：python3 -m pip install lxml\n原始错误：%r\n" % (e,))
    raise
# 拼音首字母化名：优先用随工具附带的离线 pypinyin；没有时用内置 GB2312 首字母边界表兜底
try:
    from pypinyin import lazy_pinyin, Style as _PinyinStyle
except Exception:  # pragma: no cover
    lazy_pinyin = None
    _PinyinStyle = None

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = "{%s}" % W_NS
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
NSMAP = {"w": W_NS}
DOCX_TEXT_PART_RE = re.compile(r"^word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$")

DEFAULT_URL = "http://127.0.0.1:1234/v1"
DEFAULT_MODEL = "qwen/qwen3-4b"

APP_NAME = "文件助手"
APPDATA = Path.home() / "Library" / "Application Support" / APP_NAME
HISTORY_FILE = APPDATA / "history.json"

MAP_SUFFIX = "_映射.md"
MD_HEADER = "# 原名-改后名字-出现次数（改中间的化名即可自定义；删掉某行或行首加 # 表示不替换）"
MD_NOTE = "# 说明：人名/地名/公司 -> 拼音首字母缩写（冲突时加数字）；手机/身份证/产权证/住址 -> 固定掩码；删掉某行或行首加 # 表示不替换"

# 长期表：每次识别直接沿用的固定替换项，无需重复识别
LONGTERM_FILE = APPDATA / "长期表.md"
LONGTERM_SOURCE = "长期表"
LONGTERM_HEADER = "# 长期表：每行 原名-替换名（可带 -出现次数）；这些固定项每次识别自动沿用，不用重新识别"
LONGTERM_NOTE = "# 说明：行首加 # 表示停用；本表固定原名与替换名的对应关系，出现次数按当次文档重新统计"

# 常见泛指词 / 明显不该被替换的候选（防止 4B 误抽）
STOPWORDS = {
    "这里", "那里", "这个", "那个", "我们", "他们", "她们", "大家", "自己", "别人", "有人",
    "中国", "全国", "当地", "外地", "城里", "乡下", "老家", "学校", "公司", "医院", "政府",
    "经理", "老师", "医生", "警察", "局长", "书记", "主任", "老板", "师傅", "先生", "女士",
    "早上", "晚上", "今天", "明天", "昨天", "现在", "以前", "后来", "然后",
}


# ----------------------------------------------------------------------------- 通用工具
def eprint(*a, **kw):
    print(*a, file=sys.stderr, **kw)


def normalize_term(s):
    if s is None:
        return ""
    s = str(s).strip().strip("\"'“”‘’「」《》【】[]()（）.,，。;；:：!！?？、 ")
    s = re.sub(r"\s+", "", s)
    return s


def is_valid_term(t):
    if not t or len(t) < 2 or len(t) > 12:
        return False
    if t in STOPWORDS:
        return False
    if re.search(r"[0-9A-Za-z]{3,}", t):  # 纯年份/英文编号一般不是姓名地名
        return False
    return True


def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ----------------------------------------------------------------------------- 本地模型调用
class LocalLLM:
    def __init__(self, url=DEFAULT_URL, model=DEFAULT_MODEL, timeout=180):
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout

    def check(self):
        try:
            req = urllib.request.Request(self.url + "/models")
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status == 200
        except Exception:
            return False

    def chat(self, system, user, max_tokens=420, temperature=0.1):
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        req = urllib.request.Request(
            self.url + "/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer lm-studio"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        msg = d["choices"][0]["message"]
        return (msg.get("content") or "").strip()


EXTRACT_SYSTEM = "你是一名细致的中文实体识别助手。只输出 JSON，不要输出任何解释或 markdown 代码块。"
EXTRACT_USER_TMPL = """请从下面这段文本中找出所有【人名】和【地名】。

规则：
1. 只提取原文中真实出现的专有名字，不要编造、不要改字。
2. 人名：具体的人物姓名（如“王丹”“张伟”）；“张总”“老张”这类称呼归并到对应全名；没有全名时也可列出。同一姓名有更长写法时（如“王丹”与“王丹丹”）分别列出。
3. 地名：具体的城市、区县、街道、乡镇、村庄、山河、小区、建筑等；“这里”“城里”这类泛指不算。
4. 不要输出“经理”“老师”“公安局”等职务或机构词。
5. 严格输出一个 JSON 对象：{{"人名": ["..."], "地名": ["..."]}}，没有就输出空数组 []。

待分析文本：
<<<
{chunk}
>>>

只输出 JSON，不要思考过程。/no_think"""


def parse_entity_json(text):
    """从模型输出里稳健地抠出 {"人名":[], "地名":[]}"""
    if not text:
        return [], []
    t = text.strip()
    t = re.sub(r"^```(?:json)?", "", t, flags=re.I).strip()
    t = re.sub(r"```$", "", t).strip()
    obj = None
    try:
        obj = json.loads(t)
    except Exception:
        m = re.search(r"\{.*\}", t, re.S)
        if m:
            frag = m.group(0)
            try:
                obj = json.loads(frag)
            except Exception:
                try:
                    obj = json.loads(frag.replace("'", '"'))
                except Exception:
                    obj = None
    persons, places = [], []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            vals = v if isinstance(v, list) else ([v] if isinstance(v, str) else [])
            if any(x in str(k) for x in ("人名", "人物", "person")) or kl in ("people", "persons"):
                persons.extend(str(x) for x in vals if isinstance(x, (str, int)))
            elif any(x in str(k) for x in ("地名", "地点", "place", "location")) or kl in ("places", "locations"):
                places.extend(str(x) for x in vals if isinstance(x, (str, int)))
    else:
        for m in re.findall(r"[\"“]([^\"”]{2,8})[\"”]", t):
            persons.append(m)
    return persons, places


# ----------------------------------------------------------------------------- 规则识别（移植自安卓版「文档助手」的离线规则）
RULE_SURNAMES = (
    "王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董潘袁蔡蒋余于杜叶程苏魏吕丁任沈姚卢姜崔钟谭陆汪范金石廖贾夏韦付方白邹孟熊秦邱江尹阴薛闫段雷"
    "侯龙史陶黎贺顾毛郝龚邵钱严覃武戴莫孔向汤"
)
RULE_GIVEN_NAME_CHARS = (
    "伟芳娜敏静丽强磊军洋勇艳杰娟涛明超秀英华平刚桂斌宇琪琳文武玉兰春秋冬雪梅竹菊松柏龙凤虎鹏飞燕鸿鹤峰岭岩江河海湖波洪清洁玲珊媛婷婉娴娇媚怡悦欣欢笑乐甜蜜香芬蕊蕾苗芽森树林木禾谷米豆芹芝荷莲蓉薇蔓藤萱芸芮萌晓晨旭阳光辉耀灿荣富贵安宁康健寿福禄喜庆瑞祥吉利顺达通泰兴旺盛昌隆俊英雄豪大小中上下东南西北一二三四五六七八九十百千万兆亿红黄蓝绿紫青白黑丹朱赤金银铜铁宝珍珠玥琨瑾瑜琼瑶碧翠晶莹石鑫淼焱垚犇赟众品义仁礼智信忠孝廉德善良美好佳优正直诚实勤俭恭谦敬爱温柔毅勇猛健志成才建国兴邦立业守继承传世泽惠恩广博远深厚高崇尚雅洁素静宁逸轩睿哲贤圣君臣民子女儿童少青老长永久恒代宗祖先天地日月星辰云雨风雷电霜露冰寒暖温凉暑夏季时光年岁载明亮暗阴乾坤震巽坎离艮兑生命源泉溪涧洲岛屿岸堤坝坡丘岗巅顶谷壑湾港澳台澎中汉唐宋元清夏商周秦楚燕赵魏韩齐鲁晋吴越蜀闽粤桂湘赣皖苏浙鄂豫冀陕甘青藏川滇黔琼蒙疆辽吉黑宏宪帅倩恬嫣妍姣妹姐弟哥丞侯伯叔仲季孟昊晟昀昕晗晖曦昭朗晴雯霞虹霓霖霏凝姗珑璞琛璋瑞珂琬琮珩璟璇璎璐玺璧环佩珊瑚翡翠玛瑙丰凯韵诗歌谣航毅廷梓帆舟桥城京州润涵沁泓渊灏霁铭锐铮钊钧钦铨键翊博衡衍晟晗邵郅缪胥竺宓蔚荆巩栾濮瞿濮逯昶晏臧昝檀"
)
RULE_NAME_TERMINATORS = (
    "诉的与和及向在为是从对将被把让给跟同由出证如上材本案到说述陈称请经据按依作还就都也又才刚正已未曾将要会能可应该得地了着过使令叫喊讲谈报告递交送付偿赔进去来到走跑吃喝看听写读做干办用拿放取存提供认承担负责判决裁立结受遭遇经据依按照涉关属归处朝往替代当成然则却但只仅再更最很极太非常相互彼此各每某些这那哪谁何怎么打想坐站睡玩买卖拉推退择入"
)
RULE_COMPANY_PREFIX_STOP = "系为是称诉请述说向将把被在与及或但而则于以按照经据依对从到给让令使了由该此已未"
RULE_COMPOUND_SURNAMES = ["欧阳", "司马", "上官", "诸葛", "东方", "独孤", "南宫", "万俟", "闻人", "夏侯", "尉迟", "公孙", "慕容", "长孙", "宇文", "司徒", "鲜于", "司空"]
RULE_CONTEXT_KEYWORDS = ["原告", "被告", "证人", "申请人", "被申请人", "上诉人", "被上诉人", "法官", "律师", "检察官", "审判员", "书记官"]
RULE_EXCLUDE_WORDS = ["证明", "情况", "材料", "证据", "事实", "理由", "如下", "本院", "本庭", "本案", "上述", "下列", "鉴于", "综上"]
RULE_COMPANY_SUFFIXES = ["股份有限公司", "有限责任公司", "有限公司", "股份公司", "事务所", "研究院", "检察院", "公安局", "派出所", "合伙", "集团", "银行"]
RULE_PREFIX_BOUNDARIES = ["申请执行人", "被执行人", "被申请人", "被上诉人", "上诉人", "申请人", "第三人", "原告", "被告", "证人", "出具", "证明", "一家", "开了", "位于", "来自", "名为", "叫做", "成立于", "注册于", "原是", "曾是"]

RULE_SURNAME_SET = set(RULE_SURNAMES)
RULE_GIVEN_SET = set(RULE_GIVEN_NAME_CHARS)
RULE_TERMINATOR_SET = set(RULE_NAME_TERMINATORS)
RULE_COMPANY_STOP_SET = set(RULE_COMPANY_PREFIX_STOP)
RULE_COMPOUND_SORTED = sorted(RULE_COMPOUND_SURNAMES, key=len, reverse=True)

ANCHOR_SEP_RE = re.compile(r"[:：,，、；;\s\u3000]")
CHINESE_RE = re.compile(r"[\u4e00-\u9fa5]")
COMPANY_CHAR_RE = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9（）()·]")
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
ID_RE = re.compile(r"(?<!\d)(?:\d{17}[\dXx]|\d{15})(?!\d)")
ID_KEYWORDS = ["身份证", "公民身份号码", "身份号码", "证件号码"]
PROPERTY_RE = re.compile(r"([\u4e00-\u9fa5]{1,4})[（(](\d{4})[）)]([\u4e00-\u9fa5]{1,10})不动产权第([0-9A-Za-z]{1,20})号")
PROPERTY_EXACT_RE = re.compile(r"^([\u4e00-\u9fa5]{1,4})[（(]\d{4}[）)]([\u4e00-\u9fa5]{1,10})不动产权第[0-9A-Za-z]{1,20}号$")
ADDRESS_MARKER_RE = re.compile(r"[路街道巷弄号村镇乡楼室栋单元]")
_ADDR_BOUNDARY = r"(?<=[，。；、,;:：\s住在为系于的是址地])"
_ADDR_DETAIL_STOP = r"[^\s，。；、,;:：的在于系出向诉称证被告诉请原住为与和及等该其电话]"
ADDRESS_FULL_RE = re.compile(
    _ADDR_BOUNDARY
    + r"([\u4e00-\u9fa5]{2,5}?(?:省|自治区|特别行政区))"
    + r"([\u4e00-\u9fa5]{2,4}?(?:市|自治州|地区|盟))"
    + r"([\u4e00-\u9fa5]{2,6}?(?:区|县|旗|市))"
    + "(" + _ADDR_DETAIL_STOP + r"{2,30})"
)
ADDRESS_CITY_RE = re.compile(
    _ADDR_BOUNDARY
    + r"([\u4e00-\u9fa5]{2,4}?(?:市|自治州|地区|盟))"
    + r"([\u4e00-\u9fa5]{2,6}?(?:区|县|旗))"
    + "(" + _ADDR_DETAIL_STOP + r"{2,30})"
)
ADDRESS_LEAD_WORDS = sorted(["住所地", "所在地", "住址", "地址", "位于"], key=len, reverse=True)

TYPE_LABELS = {
    "name": "人名", "place": "地名", "company": "公司", "address": "住址",
    "phone": "手机", "id": "身份证", "property": "产权证", "number": "编号",
}
LABEL_TYPES = {v: k for k, v in TYPE_LABELS.items()}
TYPE_ORDER = ["name", "place", "company", "address", "phone", "id", "property", "number"]


def _name_near_mask(text):
    mask = bytearray(len(text))
    for kw in RULE_CONTEXT_KEYWORDS:
        frm = 0
        while True:
            pos = text.find(kw, frm)
            if pos == -1:
                break
            s = max(0, pos - 30)
            e = min(len(text), pos + len(kw) + 30)
            mask[s:e] = b"\x01" * (e - s)
            frm = pos + len(kw)
    return mask


def _anchored_starts(text):
    starts = set()
    for kw in RULE_CONTEXT_KEYWORDS:
        frm = 0
        while True:
            pos = text.find(kw, frm)
            if pos == -1:
                break
            i = pos + len(kw)
            while i < len(text) and ANCHOR_SEP_RE.match(text[i]):
                i += 1
            if i < len(text):
                starts.add(i)
            frm = pos + len(kw)
    return starts


def detect_names(text):
    if not text:
        return []
    near = _name_near_mask(text)
    anchored = _anchored_starts(text)
    out = []
    n = len(text)
    for i in range(n):
        if not near[i]:
            continue
        surname = ""
        for comp in RULE_COMPOUND_SORTED:
            if text.startswith(comp, i):
                surname = comp
                break
        if not surname and text[i] in RULE_SURNAME_SET:
            surname = text[i]
        if not surname:
            continue
        fi = i + len(surname)
        if fi >= n:
            continue
        first = text[fi]
        if not CHINESE_RE.match(first) or first in RULE_TERMINATOR_SET:
            continue
        if i not in anchored and first not in RULE_GIVEN_SET:
            continue
        name = surname + first
        si = i + len(name)
        if si < n:
            second = text[si]
            if CHINESE_RE.match(second) and second not in RULE_TERMINATOR_SET and second in RULE_GIVEN_SET:
                name += second
        if any(name == w or name.startswith(w) for w in RULE_EXCLUDE_WORDS):
            continue
        out.append({"type": "name", "value": name, "start": i, "end": i + len(name)})
    return out


def _find_last_boundary_cut(text, start, end):
    cut = start
    # 从 start 前一个字符开始找边界词：回溯可能正好停在“被告/原告/申请人”的最后一个字上
    wfrom = max(0, start - 1)
    prefix = text[wfrom:end]
    for boundary in RULE_PREFIX_BOUNDARIES:
        pos = prefix.rfind(boundary)
        if pos != -1:
            cut = max(cut, wfrom + pos + len(boundary))
    return min(cut, end)


def detect_companies(text):
    out = []
    for suffix in RULE_COMPANY_SUFFIXES:
        frm = 0
        while True:
            idx = text.find(suffix, frm)
            if idx == -1:
                break
            frm = idx + len(suffix)
            start = idx
            while (
                start > 0
                and idx - start < 28
                and COMPANY_CHAR_RE.match(text[start - 1])
                and text[start - 1] not in RULE_COMPANY_STOP_SET
            ):
                start -= 1
            start = _find_last_boundary_cut(text, start, idx)
            if idx - start < 2:
                continue
            value = text[start:idx + len(suffix)]
            if len(value) > 40:
                continue
            out.append({"type": "company", "value": value, "start": start, "end": idx + len(suffix)})
    return out


def detect_phones(text):
    return [{"type": "phone", "value": m.group(0), "start": m.start(), "end": m.end()} for m in PHONE_RE.finditer(text)]


def _valid_id_prefix(prefix):
    try:
        province = int(prefix[:2])
    except Exception:
        return False
    return 11 <= province <= 65


def _valid_birth_date(compact):
    if len(compact) not in (15, 18):
        return False
    birth = compact[6:14] if len(compact) == 18 else "19" + compact[6:12]
    try:
        year, month, day = int(birth[:4]), int(birth[4:6]), int(birth[6:8])
    except Exception:
        return False
    if year < 1900 or year > datetime.now().year:
        return False
    if month < 1 or month > 12 or day < 1 or day > 31:
        return False
    try:
        datetime(year, month, day)
        return True
    except ValueError:
        return False


def _build_id_scan_text(text):
    chars, mp = [], []
    for i, ch in enumerate(text):
        if ch in " \u3000-－\u00a0\t":
            continue
        if "\uff10" <= ch <= "\uff19":
            chars.append(chr(ord(ch) - 0xFEE0))
        else:
            chars.append(ch)
        mp.append(i)
    return "".join(chars), mp


def _near_id_keyword(text, start, end):
    window = text[max(0, start - 30):min(len(text), end + 30)]
    return any(k in window for k in ID_KEYWORDS)


def detect_ids(text):
    normalized, mp = _build_id_scan_text(text)
    out = []
    for m in ID_RE.finditer(normalized):
        compact = m.group(0)
        try:
            start = mp[m.start()]
            end = mp[m.end() - 1] + 1
        except Exception:
            continue
        value = text[start:end]
        digits = re.sub(r"[\s\u3000\-－\u00a0]", "", value)
        plausible = _valid_id_prefix(digits) and _valid_birth_date(digits)
        if not plausible and not _near_id_keyword(text, start, end):
            continue
        out.append({"type": "id", "value": value, "start": start, "end": end})
    return out


def detect_properties(text):
    out = []
    for m in PROPERTY_RE.finditer(text):
        prefix = m.group(1)
        core = m.group(0)[len(prefix):]
        start = m.start()
        # 前缀通常只有省份简称（如“陕(2023)…”）；若正则向前多吞了“涉案房屋”等上下文，收紧回 1~3 字
        if len(prefix) > 1:
            before = text[start - 1] if start > 0 else ""
            at_boundary = (start == 0) or bool(re.match(r"[，。；、,;:：\s]", before))
            if not at_boundary:
                start += len(prefix) - 1
                prefix = prefix[-1]
            elif len(prefix) > 3:
                start += len(prefix) - 3
                prefix = prefix[-3:]
        value = prefix + core
        out.append({"type": "property", "value": value, "start": start, "end": start + len(value)})
    return drop_contained(out)


def _address_lead_offset(text, match_index):
    for word in ADDRESS_LEAD_WORDS:
        frm = max(0, match_index - len(word))
        window = text[frm:match_index + len(word)]
        pos = window.find(word)
        if pos == -1:
            continue
        word_end = frm + pos + len(word)
        if word_end > match_index:
            return word_end - match_index
    return 0


def _strip_addr_lead_prefix(value, masked):
    """去掉被边界字吞进地址开头的单字（如“住北京市朝阳区…”开头的“住”）。"""
    lead = "住在为系于的是址地"
    k = 0
    while k < len(value) and k < len(masked) and value[k] in lead and masked[k] == value[k]:
        k += 1
    if k and k < len(value):
        return value[k:], masked[k:], k
    return value, masked, 0


def detect_addresses(text):
    out = []
    sent = "\n" + text  # 哨兵换行：让行首也满足边界（Python 的 re 不支持带 ^ 的变长 lookbehind）
    for m in ADDRESS_FULL_RE.finditer(sent):
        if not ADDRESS_MARKER_RE.search(m.group(4)):
            continue
        mi = m.start() - 1
        full = m.group(0)
        offset = _address_lead_offset(text, mi)
        if offset >= len(full):
            continue
        g1, g2, g3 = m.group(1), m.group(2), m.group(3)
        value = full[offset:]
        masked = "%s%s%s****" % (g1[min(offset, len(g1)):], g2, g3)
        value, masked, cut = _strip_addr_lead_prefix(value, masked)
        out.append({
            "type": "address",
            "value": value,
            "start": mi + offset + cut,
            "end": mi + len(full),
            "masked": masked,
        })
    for m in ADDRESS_CITY_RE.finditer(sent):
        if not ADDRESS_MARKER_RE.search(m.group(3)):
            continue
        mi = m.start() - 1
        full = m.group(0)
        offset = _address_lead_offset(text, mi)
        if offset >= len(full):
            continue
        g1, g2 = m.group(1), m.group(2)
        value = full[offset:]
        masked = "%s%s****" % (g1[min(offset, len(g1)):], g2)
        value, masked, cut = _strip_addr_lead_prefix(value, masked)
        out.append({
            "type": "address",
            "value": value,
            "start": mi + offset + cut,
            "end": mi + len(full),
            "masked": masked,
        })
    return out


def drop_contained(items):
    """去掉被其它候选区间包含的项（O(n log n) 扫描线，避免大文档下 O(n²)）。"""
    if len(items) <= 1:
        return list(items)
    arr = sorted(items, key=lambda x: (x["start"], -x["end"]))
    # 记录已处理区间里 end 的最大值，以及取得该最大值的区间的最小 start
    max_end = None
    max_start = 0
    kept = []
    for x in arr:
        s, e = x["start"], x["end"]
        if max_end is not None and e <= max_end:
            # 之前有区间在它之后结束：end 更大 => 严格包含；end 相同但 start 更早 => 严格包含
            if max_end > e or max_start < s:
                continue
        kept.append(x)
        if max_end is None or e > max_end:
            max_end, max_start = e, s
        elif e == max_end and s < max_start:
            max_start = s
    kept.sort(key=lambda x: (-(x["end"] - x["start"]), x["start"]))
    return kept


def make_cover_index(intervals):
    """区间覆盖查询索引：按 start 排序 + 前缀最大 end。"""
    arr = sorted((c["start"], c["end"]) for c in intervals)
    starts = [a for a, _ in arr]
    pref = []
    m = None
    for _, e in arr:
        if m is None or e > m:
            m = e
        pref.append(m)
    return starts, pref


def covered_by_index(s, e, index):
    """是否存在区间 [a,b] 满足 a <= s 且 e <= b。"""
    starts, pref = index
    if not starts:
        return False
    i = bisect_right(starts, s) - 1
    return i >= 0 and pref[i] >= e


def expand_known_names(text, names, companies):
    """规则人名全文补扫：在角色关键词附近出现 ≥2 次的人名视为确定人名，全文同名一并识别。"""
    freq = Counter(n["value"] for n in names)
    known = [v for v, c in freq.items() if c >= 2]
    known.sort(key=len, reverse=True)
    if not known:
        return names
    comp_idx = make_cover_index(companies)
    merged = list(names)
    for name in known:
        frm = 0
        L = len(name)
        while True:
            idx = text.find(name, frm)
            if idx == -1:
                break
            if not covered_by_index(idx, idx + L, comp_idx):
                merged.append({"type": "name", "value": name, "start": idx, "end": idx + L})
            frm = idx + L
    return drop_contained(merged)


def detect_rule_candidates(text):
    """离线规则识别（不依赖模型）：人名 / 公司 / 住址 / 手机 / 身份证 / 产权证。"""
    companies = drop_contained(detect_companies(text))
    addresses = drop_contained(detect_addresses(text))
    comp_idx = make_cover_index(companies)
    raw_names = [
        n for n in detect_names(text)
        if not covered_by_index(n["start"], n["end"], comp_idx)
    ]
    names = expand_known_names(text, drop_contained(raw_names), companies)
    allitems = names + companies + detect_phones(text) + detect_ids(text) + detect_properties(text) + addresses
    seen = set()
    unique = []
    for it in sorted(allitems, key=lambda x: (x["start"], -len(x["value"]))):
        key = (it["type"], it["value"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(it)
    return unique


# ----------------------------------------------------------------------------- 掩码与化名
def mask_phone(value):
    return "%s****%s" % (value[:3], value[7:])


def mask_id(value):
    compact = re.sub(r"[\s\u3000\-－\u00a0]", "", value)
    return "%s%s%s" % (compact[:6], "*" * max(0, len(compact) - 10), compact[-4:])


def mask_property(value):
    m = PROPERTY_EXACT_RE.match(value)
    if not m:
        return None
    return "%s(****)%s不动产权第****号" % (m.group(1), m.group(2))


def mask_generic(value):
    """兜底掩码（对应安卓版 maskGeneric）：手机/身份证/产权证按各自规则，其余数字串部分打星。"""
    value = value.strip()
    if re.fullmatch(r"1[3-9]\d{9}", value):
        return mask_phone(value)
    compact = re.sub(r"[\s\u3000\-－\u00a0]", "", value)
    if re.fullmatch(r"(?:\d{17}[\dXx]|\d{15})", compact) and _valid_id_prefix(compact[:6]):
        return mask_id(value)
    prop = mask_property(value)
    if prop:
        return prop

    def _rep(m):
        run = m.group(0)
        if len(run) <= 2:
            return run
        if len(run) <= 4:
            return run[0] + "*" * (len(run) - 2) + run[-1]
        return run[:2] + "*" * (len(run) - 4) + run[-2:]

    masked = re.sub(r"\d+", _rep, value)
    return masked if masked != value else "*" * len(value)


def mask_for_type(typ, value, candidate=None):
    if typ == "phone":
        return mask_phone(value)
    if typ == "id":
        return mask_id(value)
    if typ == "property":
        return mask_property(value) or mask_generic(value)
    if typ == "address":
        if candidate and candidate.get("masked"):
            return candidate["masked"]
        hits = detect_addresses(value)
        for h in hits:
            if h["value"] == value and h.get("masked"):
                return h["masked"]
        return value + "****"
    if typ == "number":
        return mask_generic(value)
    return mask_generic(value)


# ----------------------------------------------------------------------------- 拼音首字母缩写
# GB2312 一级汉字按拼音排序，用各声母的起始码位即可推出首字母（无需外部数据；pypinyin 不可用时的兜底）
_PINYIN_BOUNDS = (
    0xB0A1, 0xB0C5, 0xB2C1, 0xB4EE, 0xB6EA, 0xB7A2, 0xB8C1, 0xB9FE,
    0xBBF7, 0xBFA6, 0xC0AC, 0xC2E8, 0xC4C3, 0xC5B6, 0xC5BE, 0xC6DA,
    0xC8BB, 0xC8F6, 0xCBFA, 0xCDDA, 0xCEF4, 0xD1B9, 0xD4D1, 0xD7FA,
)
_PINYIN_LETTERS = "abcdefghjklmnopqrstwxyz"
_PINYIN_EXCEPT = {
    "辟": "p", "泊": "p", "长": "z", "匙": "s", "脯": "p", "蛤": "h", "槛": "k",
    "咯": "g", "傀": "g", "茄": "j", "炔": "g", "伺": "c", "厦": "s", "畜": "c",
    "吁": "x", "曾": "c", "轧": "y", "辗": "n", "椎": "c",
}


def _gb2312_initial(ch):
    if ch in _PINYIN_EXCEPT:
        return _PINYIN_EXCEPT[ch]
    try:
        b = ch.encode("gb2312")
    except Exception:
        return ""
    if len(b) != 2:
        return ""
    code = (b[0] << 8) | b[1]
    if not (0xB0A1 <= code <= 0xD7F9):
        return ""
    i = bisect_right(_PINYIN_BOUNDS, code) - 1
    return _PINYIN_LETTERS[i] if 0 <= i < len(_PINYIN_LETTERS) else ""


def pinyin_initials(value, max_len=8):
    """汉字串 -> 拼音首字母缩写（王明->wm、西安市新城区->xasxcq）。非字母数字一律丢弃。"""
    value = str(value or "")
    out = ""
    if lazy_pinyin is not None:
        try:
            out = "".join(lazy_pinyin(value, style=_PinyinStyle.FIRST_LETTER)).lower()
        except Exception:
            out = ""
    if not re.sub(r"[^a-z0-9]", "", out):
        out = "".join(
            _gb2312_initial(ch) if "\u4e00" <= ch <= "\u9fa5" else ch.lower() for ch in value
        )
    out = re.sub(r"[^a-z0-9]", "", out.lower())
    return out[:max_len]


def allocate_alias(base, used, full_text=""):
    """分配不冲突的化名：base 已占用或已在正文中出现时，依次试 base1、base2、base3…"""
    base = base or "x"
    n = 0
    while True:
        cand = base if n == 0 else "%s%d" % (base, n)
        n += 1
        if cand in used or (full_text and cand in full_text):
            continue
        used.add(cand)
        return cand


def alias_for_type(typ, orig, avoid_text="", avoid_aliases=None):
    """为单个候选生成默认化名/掩码（App 手动添加时调用）。"""
    orig = normalize_term(orig)
    used = set(x for x in (avoid_aliases or ()) if x)
    if typ in ("name", "place", "company"):
        return allocate_alias(pinyin_initials(orig), used, avoid_text)
    return mask_for_type(typ, orig)


def make_alias_rows(candidates, full_text, fixed=None):
    """candidates: [{type, value, count, source?, masked?}] → 映射行（按类型、出现次数降序）。
    人名/地名/公司：拼音首字母缩写，缩写相同/冲突时追加数字（wm、wm1、wm2…）；
    手机/身份证/产权证/住址：固定掩码规则。fixed 是长期表的 {原名: 替换名}，其化名视为已占用。"""
    fixed = fixed or {}
    assigned = set(fixed.values())
    rows = []

    def first_pos(t):
        p = full_text.find(t)
        return p if p >= 0 else 10 ** 9

    def push(c, repl):
        rows.append({
            "启用": "1",
            "类型": TYPE_LABELS.get(c["type"], c["type"]),
            "原文": c["value"],
            "替换为": repl,
            "出现次数": c["count"],
            "来源": c.get("source", ""),
        })

    for typ in ("name", "place", "company"):
        group = [c for c in candidates if c["type"] == typ and c["value"] not in fixed]
        # 按正文首次出现顺序分配：同一缩写「再出现」时依次加数字（wm、wm1、wm2…）
        group.sort(key=lambda c: (first_pos(c["value"]), -c["count"], c["value"]))
        for c in group:
            push(c, allocate_alias(pinyin_initials(c["value"]), assigned, full_text))

    for typ in ("address", "phone", "id", "property", "number"):
        group = [c for c in candidates if c["type"] == typ and c["value"] not in fixed]
        group.sort(key=lambda c: (first_pos(c["value"]), c["value"]))
        for c in group:
            repl = mask_for_type(typ, c["value"], c)
            assigned.add(repl)
            push(c, repl)

    for c in candidates:
        if c["type"] not in TYPE_ORDER and c["value"] not in fixed:
            repl = mask_generic(c["value"])
            assigned.add(repl)
            push(c, repl)
    return rows


CAND_SUFFIX = "_候选.json"


def candidates_json_path(mapping_path):
    p = Path(mapping_path)
    name = p.name
    if name.endswith("_映射.md"):
        name = name[:-len("_映射.md")]
    else:
        name = p.stem
    return p.with_name(name + CAND_SUFFIX)


def write_candidates_json(rows, mapping_path):
    data = []
    for r in rows:
        orig = (r.get("原文") or "").strip()
        repl = (r.get("替换为") or "").strip()
        if not orig or not repl:
            continue
        cnt = re.sub(r"\D", "", str(r.get("出现次数", "") or ""))
        data.append({
            "enabled": str(r.get("启用", "1")).strip().lower() in ("1", "true", "yes", "y", "是", "✓", "√"),
            "type": r.get("类型", "") or "",
            "orig": orig,
            "repl": repl,
            "count": int(cnt) if cnt else 0,
            "source": r.get("来源", "") or "",
        })
    path = candidates_json_path(mapping_path)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


# ----------------------------------------------------------------------------- 文档读写
def para_owned_text_nodes(p):
    """属于该段落自己的 w:t 节点（排除文本框里嵌套的子段落，避免重复处理）"""
    out = []
    for tnode in p.iter(W + "t"):
        own = True
        for anc in tnode.iterancestors():
            if anc.tag == W + "p":
                own = anc is p
                break
        if own:
            out.append(tnode)
    return out


def extract_docx_paragraphs(path):
    """返回段落文本列表。只取正文 document.xml 做识别与分析。"""
    paras = []
    with zipfile.ZipFile(path) as z:
        for name in sorted(z.namelist()):
            if name != "word/document.xml":
                continue
            root = etree.fromstring(z.read(name))
            for p in root.xpath("//w:p", namespaces=NSMAP):
                nodes = para_owned_text_nodes(p)
                if not nodes:
                    continue
                txt = "".join(n.text or "" for n in nodes)
                if txt.strip():
                    paras.append(txt)
    return paras


def extract_text(path):
    p = Path(path)
    if p.suffix.lower() == ".docx":
        return "\n".join(extract_docx_paragraphs(p))
    return p.read_text(encoding="utf-8", errors="ignore")


def replace_in_tree(root, pattern, mapping):
    """在同一段落内跨 run 的整体替换；返回 Counter(原文->次数)。"""
    counts = Counter()
    for p in root.xpath("//w:p", namespaces=NSMAP):
        nodes = para_owned_text_nodes(p)
        if not nodes:
            continue
        concat = "".join(n.text or "" for n in nodes)
        if not concat:
            continue
        matches = list(pattern.finditer(concat))
        if not matches:
            continue
        edits = []
        for m in matches:
            orig = m.group(0)
            counts[orig] += 1
            edits.append((m.start(), m.end(), mapping[orig]))
        spans = []
        pos = 0
        for n in nodes:
            L = len(n.text or "")
            spans.append((pos, pos + L))
            pos += L
        ne = len(edits)
        ei = 0
        for n, (s, e) in zip(nodes, spans):
            parts = []
            cur = s
            while ei < ne and edits[ei][1] <= s:
                ei += 1
            j = ei
            while j < ne and edits[j][0] < e:
                es, ee, repl = edits[j]
                if es >= cur:
                    parts.append(concat[cur:min(es, e)])
                if s <= es < e:
                    parts.append(repl)
                cur = max(cur, min(ee, e))
                j += 1
            parts.append(concat[cur:e])
            new = "".join(parts)
            old = n.text or ""
            if new != old:
                n.text = new
                if new != new.strip():
                    n.set(XML_SPACE, "preserve")
    return counts


def build_pattern(mapping):
    # 长词优先，保证“王丹丹”不会被“王丹”抢先匹配
    keys = sorted(mapping.keys(), key=len, reverse=True)
    return re.compile("|".join(re.escape(k) for k in keys))


def count_terms(text, terms):
    """按“长词优先、不重叠”口径统计各原词在全文的命中次数（与替换口径一致）"""
    terms = [t for t in dict.fromkeys(terms) if t]
    if not terms:
        return Counter()
    pat = build_pattern({t: t for t in terms})
    return Counter(m.group(0) for m in pat.finditer(text))


def replace_text_plain(text, mapping):
    pattern = build_pattern(mapping)
    counts = Counter()

    def sub(m):
        orig = m.group(0)
        counts[orig] += 1
        return mapping[orig]

    return pattern.sub(sub, text), counts


METADATA_CLEAR_TAGS = {
    "creator", "lastModifiedBy", "title", "subject", "description", "keywords",
    "lastPrintedBy", "Company", "Manager",
}


def clear_docx_metadata(data):
    """清空 docProps/core.xml、app.xml 中的作者/最后修改者/公司等元数据；返回 (新字节, 清空项数)。"""
    try:
        root = etree.fromstring(data)
    except Exception:
        return data, 0
    changed = 0
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        tag = etree.QName(el).localname
        if tag in METADATA_CLEAR_TAGS and (el.text or "").strip():
            el.text = ""
            changed += 1
    if not changed:
        return data, 0
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True), changed


def replace_docx_file(in_path, out_path, mapping, clear_metadata=True):
    """逐条目处理 zip：只把文本 XML 读进内存解析，图片/字体/嵌入对象等大条目直接流式拷贝，
    避免整份文档（含媒体）都驻留内存。"""
    pattern = build_pattern(mapping)
    total = Counter()
    cleaned = 0
    tmp_path = str(out_path) + ".tmp"
    meta_targets = ("docProps/core.xml", "docProps/app.xml")
    with zipfile.ZipFile(in_path) as zin, zipfile.ZipFile(tmp_path, "w") as zout:
        for item in zin.infolist():
            name = item.filename
            is_text = bool(DOCX_TEXT_PART_RE.match(name))
            is_meta = clear_metadata and name in meta_targets
            if not is_text and not is_meta:
                # 原样流式拷贝（不整块读入内存）
                with zin.open(item) as srcf, zout.open(item, "w") as dstf:
                    shutil.copyfileobj(srcf, dstf, 1024 * 1024)
                continue
            data = zin.read(item)
            if is_text:
                try:
                    root = etree.fromstring(data)
                    c = replace_in_tree(root, pattern, mapping)
                    if c:
                        total.update(c)
                        data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
                except Exception as e:
                    eprint(f"[警告] 处理 {name} 出错，保持原样：{e!r}")
            elif is_meta:
                try:
                    data, n = clear_docx_metadata(data)
                    cleaned += n
                except Exception as e:
                    eprint(f"[警告] 清理元数据 {name} 出错，保持原样：{e!r}")
            zout.writestr(item, data)
    os.replace(tmp_path, out_path)
    return total, cleaned


# ----------------------------------------------------------------------------- 映射表（Markdown 为主，兼容旧 CSV）
def alpha_label(i: int) -> str:
    """0->a, 25->z, 26->aa, 27->ab ..."""
    s = ""
    i += 1
    while i > 0:
        i, r = divmod(i - 1, 26)
        s = chr(ord("a") + r) + s
    return s


def write_mapping_md(rows, path, header=None, note=None):
    has_type = any((r.get("类型") or "").strip() for r in rows)
    lines = [header if header is not None else MD_HEADER]
    lines.append(note if note is not None else (MD_NOTE if has_type else None))
    lines = [x for x in lines if x]
    if has_type:
        order = [TYPE_LABELS[t] for t in TYPE_ORDER]
        labels = [lbl for lbl in order if any((r.get("类型") or "") == lbl for r in rows)]
        for r in rows:
            lbl = (r.get("类型") or "").strip()
            if lbl and lbl not in labels:
                labels.append(lbl)
        if any(not (r.get("类型") or "").strip() for r in rows):
            labels.append("")  # 没有类型的行放到「其它」，避免被分节输出丢掉
        for lbl in labels:
            lines.append(f"# --- {lbl or '其它'} ---")
            for r in rows:
                if (r.get("类型") or "").strip() != lbl:
                    continue
                line = _row_to_line(r)
                if line:
                    lines.append(line)
    else:
        for r in rows:
            line = _row_to_line(r)
            if line:
                lines.append(line)
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_longterm_md(rows, path=None):
    p = Path(path) if path else LONGTERM_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    write_mapping_md(rows, p, header=LONGTERM_HEADER, note=LONGTERM_NOTE)
    return p


def _row_to_line(r):
    orig = (r.get("原文") or "").strip()
    repl = (r.get("替换为") or "").strip()
    if not orig or not repl:
        return None
    cnt = re.sub(r"\D", "", str(r.get("出现次数", "") or ""))
    line = f"{orig}-{repl}" + (f"-{cnt}" if cnt else "")
    if str(r.get("启用", "1")).strip().lower() in ("0", "false", "no", "n", "否"):
        line = "# " + line
    return line


def parse_mapping_text(text):
    """解析 Markdown 映射表文本：每行 原名-改后名字-出现次数。"""
    rows = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        line = line.replace("—", "-").replace("–", "-").replace("－", "-").replace("→", "-")
        line = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line)  # 兼容 markdown 列表符号
        if "-" not in line:
            continue
        cnt = ""
        # 1) 取尾部次数：…-13 或 …--13（也兼容“13次”）
        m = re.match(r"^(.*?)\s*-+\s*(\d+)\s*次?\s*$", line)
        if m:
            line, cnt = m.group(1), m.group(2)
        # 2) 拆原名与化名：化名不含 "-"，原名可含 "-"（如 阿卜杜拉-买买提-阿f）
        hm = re.match(r"^(.*?)\s*-+\s*([^\-\s]+)\s*$", line)
        if not hm:
            continue
        orig, repl = hm.group(1).strip().strip("-").strip(), hm.group(2).strip()
        orig = orig.strip("\"'“”")
        repl = repl.strip("\"'“”")
        if not orig or not repl:
            continue
        rows.append({"启用": "1", "类型": "", "原文": orig, "替换为": repl, "出现次数": cnt})
    return rows


def load_mapping_md(path):
    return parse_mapping_text(Path(path).read_text(encoding="utf-8-sig"))


def load_mapping_rows(path):
    """旧 CSV 格式兼容读取"""
    rows = []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for r in reader:
            def pick(*names):
                for n in names:
                    if n in r and r[n] is not None:
                        return r[n]
                return ""

            enable = str(pick("启用", "enable", "使用")).strip().lower()
            orig = normalize_term(pick("原文", "原词", "original"))
            repl = str(pick("替换为", "替换", "替换词", "replacement")).strip()
            kind = str(pick("类型", "type")).strip() or "人名"
            cnt = re.sub(r"\D", "", str(pick("出现次数", "次数", "count")))
            rows.append({"启用": enable, "类型": kind, "原文": orig, "替换为": repl, "出现次数": cnt})
    return rows


def load_rows(path):
    p = Path(path)
    if p.suffix.lower() == ".csv":
        return load_mapping_rows(p)
    return load_mapping_md(p)


def enabled_mapping(rows):
    mapping = {}
    warnings = []
    for r in rows:
        en = str(r.get("启用", "1")).strip().lower() in ("1", "true", "yes", "y", "是", "✓", "√")
        orig, repl = r["原文"], r["替换为"]
        if not en:
            continue
        if not orig:
            continue
        if not repl or repl == orig:
            warnings.append(f"已忽略：原文“{orig}”的替换词为空或与原文相同")
            continue
        if orig in mapping and mapping[orig] != repl:
            warnings.append(f"冲突：原文“{orig}”出现多行不同替换词，采用第一行“{mapping[orig]}”")
            continue
        mapping[orig] = repl
    return mapping, warnings


def safe_out_path(src, suffix="_替换后"):
    src = Path(src)
    out = src.with_name(f"{src.stem}{suffix}{src.suffix}")
    if out.exists():
        out = src.with_name(f"{src.stem}{suffix}_{datetime.now().strftime('%H%M%S')}{src.suffix}")
    return out


def restore_out_path(src, out_arg=""):
    if out_arg:
        return Path(out_arg)
    src = Path(src)
    stem = src.stem
    for suf in ("_替换后", "_已还原", "_还原"):
        if stem.endswith(suf):
            stem = stem[: -len(suf)]
            break
    out = src.with_name(f"{stem}_还原{src.suffix}")
    if out.exists() and out.resolve() != src.resolve():
        out = src.with_name(f"{stem}_还原_{datetime.now().strftime('%H%M%S')}{src.suffix}")
    return out


# ----------------------------------------------------------------------------- 长期表
def guess_term_type(t):
    """给长期表条目推断一个用于分节显示的类型（不影响替换结果）。"""
    t = (t or "").strip()
    if PHONE_RE.fullmatch(t):
        return "手机"
    compact = re.sub(r"[\s\u3000\-－\u00a0]", "", t)
    if re.fullmatch(r"(?:\d{17}[\dXx]|\d{15})", compact):
        return "身份证"
    if PROPERTY_EXACT_RE.match(t):
        return "产权证"
    if ADDRESS_MARKER_RE.search(t) and len(t) >= 4:
        return "住址"
    if any(s in t for s in RULE_COMPANY_SUFFIXES):
        return "公司"
    if re.fullmatch(r"[\u4e00-\u9fa5]{2,4}", t):
        return "人名"
    if re.fullmatch(r"[\u4e00-\u9fa5A-Za-z0-9（）()·]{2,12}", t):
        return "地名"
    return ""


def longterm_file(path=""):
    return Path(path) if path else LONGTERM_FILE


def load_longterm(path=""):
    """返回 (rows, {原名: 替换名})：长期表只固定对应关系，出现次数按当次文档重算。"""
    p = longterm_file(path)
    if not p.exists():
        return [], {}
    try:
        raw = load_rows(p)
    except Exception as e:
        eprint(f"[警告] 读取长期表失败：{e!r}")
        return [], {}
    rows = []
    for r in raw:
        orig = (r.get("原文") or "").strip()
        repl = (r.get("替换为") or "").strip()
        if not orig or not repl or orig == repl:
            continue
        rows.append({
            "启用": "1",
            "类型": (r.get("类型") or "").strip() or guess_term_type(orig),
            "原文": orig,
            "替换为": repl,
            "出现次数": "",
            "来源": LONGTERM_SOURCE,
        })
    mp, warns = enabled_mapping(rows)
    for w in warns:
        eprint(f"[注意] 长期表：{w}")
    return rows, mp


def save_longterm(rows=None, path="", remove=()):
    """合并写入长期表：同名更新替换名；rows 为 [(原名, 替换名)]/dict/行字典列表。"""
    p = longterm_file(path)
    _, mp = load_longterm(str(p))
    merged = dict(mp)
    if isinstance(rows, dict):
        incoming = list(rows.items())
    elif rows and isinstance(rows[0], dict):
        incoming = [(r.get("原文", ""), r.get("替换为", "")) for r in rows]
    else:
        incoming = list(rows or [])
    for orig, repl in incoming:
        orig, repl = str(orig).strip(), str(repl).strip()
        if orig and repl and orig != repl:
            merged[orig] = repl
    for o in remove:  # 移除优先于本次导入，避免同时给 --add-from 与 --remove 时又被加回来
        merged.pop(str(o).strip(), None)
    out = [{"启用": "1", "类型": guess_term_type(o), "原文": o, "替换为": v,
            "出现次数": "", "来源": LONGTERM_SOURCE} for o, v in merged.items()]
    write_longterm_md(out, p)
    return p, len(out)


def cmd_longterm(args):
    p = longterm_file(args.file)
    if args.path:
        print(f"长期表路径：{p}")
        return
    if not p.exists():
        write_longterm_md([], p)
        print(f"已创建长期表：{p}")
    additions = []
    if args.add_from:
        src = Path(args.add_from)
        if not src.exists():
            eprint(f"找不到映射表：{src}")
            sys.exit(1)
        additions += [(r["原文"], r["替换为"]) for r in load_rows(src)
                      if r.get("原文") and r.get("替换为")]
    if args.add:
        additions += [(r["原文"], r["替换为"]) for r in parse_mapping_text("\n".join(args.add))
                      if r.get("原文") and r.get("替换为")]
    if additions or args.remove:
        p, n = save_longterm(additions, str(p), remove=args.remove)
        print(f"长期表已更新：{n} 项（新增/更新 {len(additions)}，移除 {len(args.remove)}）")
    if args.edit:
        try:
            subprocess.Popen(["open", "-t", str(p)])
            print("已用默认文本编辑器打开长期表。")
        except Exception as e:
            eprint(f"[提示] 打开编辑器失败：{e!r}")
    _, mp = load_longterm(str(p))
    print(f"长期表：{p}")
    print(f"共 {len(mp)} 项（每次识别自动沿用，不用重新识别）：")
    for orig, repl in mp.items():
        print(f"  {orig}-{repl}")
    if not mp:
        print("  （空。可用 --add '王明-wm' 或 --add-from 文档_映射.md 添加；也可在 App 的「长期表」里编辑）")
    return p


# ----------------------------------------------------------------------------- 历史记录
def load_history():
    if not HISTORY_FILE.exists():
        return []
    try:
        d = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def save_history(entries):
    APPDATA.mkdir(parents=True, exist_ok=True)
    tmp = HISTORY_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, HISTORY_FILE)


def add_history(entry):
    hist = load_history()
    hist.append(entry)
    save_history(hist)


def find_replace_entry(src: Path, hist):
    """为 restore 找替换记录：优先匹配“替换后文件”，其次匹配原文件；取最新。"""
    target = str(src.resolve())
    out_match, src_match = None, None
    for e in hist:
        if e.get("type", "replace") != "replace":
            continue
        if str(Path(e.get("output", "")).resolve()) == target:
            out_match = e
        elif str(Path(e.get("source", "")).resolve()) == target:
            src_match = e
    return out_match or src_match


def find_map_path(src: Path, entry, explicit: str = ""):
    """定位还原用的映射表：--map 指定 > 历史记录里的映射表 > 同目录按文件名推断的 _映射.md。"""
    cands = []
    if explicit:
        cands.append(Path(explicit))
    if entry and entry.get("map"):
        cands.append(Path(entry["map"]))
    stem = src.stem
    for suf in ("_还原", "_已还原"):
        if stem.endswith(suf):
            stem = stem[: -len(suf)]
            break
    base = re.sub(r"_替换后(_\d{6})?$", "", stem)
    for b in dict.fromkeys([base, stem]):
        cands.append(src.parent / f"{b}_映射.md")
        cands.append(src.parent / f"{b}_映射表.md")
    cands.append(LONGTERM_FILE)  # 最后兜底：只保留长期表也能按固定映射还原
    for c in cands:
        try:
            if c.exists():
                return c
        except Exception:
            continue
    return None


# ----------------------------------------------------------------------------- scan
def sample_chunks(text, n=5, size=1800):
    L = len(text)
    if L == 0:
        return []
    if L <= size:
        return [text]
    n = max(1, min(n, max(1, L // max(1, size // 2))))
    step = (L - size) / max(1, n - 1)
    out = []
    for i in range(n):
        st = int(i * step)
        nl = text.find("\n", st, min(L, st + 220))
        if nl != -1 and nl < L - size:
            st = nl + 1
        chunk = text[st:st + size]
        if chunk.strip():
            out.append(chunk)
    return out


def _llm_term_ok(t, typ, items):
    """模型候选的准确性校验：长度/字符集合法、不与规则结果冲突。"""
    if not is_valid_term(t):
        return False
    if typ == "name":
        if not (2 <= len(t) <= 4):
            return False
        if not all(CHINESE_RE.match(ch) for ch in t):
            return False
    else:
        if not (2 <= len(t) <= 12):
            return False
    for (k, v) in items.keys():
        if v == t and k != typ:
            return False
    return True


def cmd_scan(args):
    src = Path(args.file)
    if not src.exists():
        eprint(f"找不到文件：{src}")
        sys.exit(1)
    if src.suffix.lower() not in (".docx", ".txt", ".md"):
        eprint("目前支持 .docx 与 .txt/.md；老式 .doc 请先用 Word/WPS 另存为 .docx。")
        sys.exit(1)
    if args.only_longterm and args.no_longterm:
        eprint("--only-longterm 与 --no-longterm 不能同时用。")
        sys.exit(1)
    lt_rows, lt_map = ([], {}) if args.no_longterm else load_longterm(args.longterm)

    print(f"[1/4] 读取文档：{src.name}")
    text = extract_text(src)
    n_chars = len(text)
    print(f"      正文约 {n_chars:,} 字符（≈ {n_chars * 0.7:,.0f} tokens 量级）")
    if lt_map:
        print(f"      长期表：沿用 {len(lt_map)} 项固定替换（这些项无需重新识别）")

    if args.only_longterm:
        print("[2/4] 仅用长期表：跳过规则识别（固定项无需重新识别）")
    else:
        print("[2/4] 规则识别（人名 / 公司 / 住址 / 手机 / 身份证 / 产权证）")
    rule_raw = [] if args.only_longterm else [
        c for c in detect_rule_candidates(text) if c["value"] not in lt_map
    ]
    rule_vals = [c["value"] for c in rule_raw]
    hits = count_terms(text, rule_vals) if rule_vals else Counter()
    items = {}
    for c in rule_raw:
        cnt = hits.get(c["value"], 0)
        if cnt <= 0:
            continue
        key = (c["type"], c["value"])
        if key in items:
            continue
        entry = {"type": c["type"], "value": c["value"], "count": cnt, "source": "规则"}
        if c.get("masked"):
            entry["masked"] = c["masked"]
        items[key] = entry
    rule_count = len(items)
    if args.only_longterm:
        pass
    elif rule_count:
        by_type = Counter(TYPE_LABELS[e["type"]] for e in items.values())
        print("      规则命中：" + "、".join(f"{k} {v}" for k, v in by_type.items()) + f"（共 {rule_count} 项）")
    else:
        print("      规则未命中固定格式或角色词附近的人名/公司/住址")

    llm_added = 0
    llm_upgraded = 0
    llm_used = False
    if args.only_longterm:
        print("[3/4] 仅用长期表：跳过本地模型查漏补缺")
    elif args.no_llm:
        print("[3/4] 跳过本地模型（--no-llm）：仅使用规则识别结果")
    else:
        llm = LocalLLM(url=args.url, model=args.model)
        if not llm.check():
            eprint(f"[提示] 本地模型 {args.url} 当前无响应：本次仅用规则识别结果；模型恢复后可重新 scan 查漏补缺。")
        else:
            llm_used = True
            chunks = sample_chunks(text, n=args.samples, size=args.sample_size)
            print(f"[3/4] 本地模型查漏补缺：{args.model} 抽样 {len(chunks)} 段（每段≤{args.sample_size} 字），补充规则未覆盖的人名/地名")
            raw_persons, raw_places = [], []
            t0 = time.time()
            for i, ch in enumerate(chunks, 1):
                ts = time.time()
                try:
                    out = llm.chat(EXTRACT_SYSTEM, EXTRACT_USER_TMPL.format(chunk=ch))
                    ps, pls = parse_entity_json(out)
                except Exception as e:
                    eprint(f"      样本 {i}/{len(chunks)} 调用失败：{e!r}")
                    ps, pls = [], []
                raw_persons.extend(ps)
                raw_places.extend(pls)
                print(f"      样本 {i}/{len(chunks)} 完成（{time.time()-ts:.1f}s）人名{len(ps)} 地名{len(pls)}")
            print(f"      模型识别总耗时 {time.time()-t0:.1f}s；开始全文核验（原文必须真实出现）")

            llm_terms = []
            seen_llm = set()
            for kind_label, raw in (("人名", raw_persons), ("地名", raw_places)):
                typ = "name" if kind_label == "人名" else "place"
                for p in raw:
                    t = normalize_term(p)
                    if not t or (typ, t) in seen_llm:
                        continue
                    seen_llm.add((typ, t))
                    if not _llm_term_ok(t, typ, items) or t in lt_map:
                        continue
                    if any(v == t for (k, v) in items.keys() if k != typ):
                        continue
                    llm_terms.append((typ, t))

            all_vals = list(rule_vals) + [t for _, t in llm_terms]
            hits2 = count_terms(text, all_vals) if all_vals else Counter()
            for typ, t in llm_terms:
                cnt = hits2.get(t, 0)
                if cnt <= 0:
                    continue  # 模型幻觉/原文并未出现：丢弃
                key = (typ, t)
                if key in items:
                    items[key]["source"] = "规则+模型"
                    llm_upgraded += 1
                    continue
                if any(v == t for (k, v) in items.keys() if k != typ):
                    continue  # 已被规则识别为其它类型，以规则为准
                items[key] = {"type": typ, "value": t, "count": cnt, "source": "模型"}
                llm_added += 1

    # 统一用“长词优先、不重叠”口径重算所有候选（含长期表固定项）的出现次数，与替换时的命中口径一致
    cands = [e for e in items.values() if e["value"] not in lt_map]
    rows = make_alias_rows(cands, text, fixed=lt_map) if cands else []
    all_terms = list(lt_map.keys()) + [r["原文"] for r in rows]
    final_hits = count_terms(text, all_terms) if all_terms else Counter()

    print("[4/4] 生成映射表")
    lt_rows_final = []
    for r in lt_rows:
        o = r["原文"]
        if o in lt_map:
            lt_rows_final.append({**r, "替换为": lt_map[o], "出现次数": str(final_hits.get(o, 0))})
    for r in rows:
        r["出现次数"] = str(final_hits.get(r["原文"], 0))
    rows = lt_rows_final + rows
    out_dir = Path(args.out_dir) if args.out_dir else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    mapping_path = out_dir / f"{src.stem}{MAP_SUFFIX}"
    write_mapping_md(rows, mapping_path)
    json_path = write_candidates_json(rows, mapping_path)

    print(f"      规则识别 {rule_count} 项、长期表沿用 {len(lt_rows_final)} 项" + (
        f"；模型补充 {llm_added} 项、与规则一致 {llm_upgraded} 项（均已在全文核验存在）" if llm_used else "（未使用模型）"
    ) + f"；共生成 {len(rows)} 行映射：")
    for r in rows:
        print(f"        [{r['类型'] or '—'}] {r['原文']} -> {r['替换为']}（出现 {r['出现次数']} 次｜{r.get('来源', '')}）")
    terms = [r["原文"] for r in rows]
    overlaps = []
    for x in terms:
        for y in terms:
            if x != y and x in y:
                overlaps.append((x, y))
    if overlaps:
        print("      提示：以下候选存在包含关系（替换时长词优先）：")
        for x, y in overlaps[:8]:
            print(f"        “{x}” 包含于 “{y}” —— 不要其中一个的话，删掉对应行即可")
    if llm_used and rows:
        print(f"      提示：模型按 {args.samples} 段抽样查漏；长文档可提高抽样段数，漏掉的词可在 md 末尾手动加一行")
    print(f"\n映射表已保存：{mapping_path}")
    print(f"候选清单（供 App 勾选）：{json_path}")
    print("每行格式：原名-改后名字-出现次数（例：王明-wm-13、王铭-wm1-12、13812345678-138****5678-3）")
    print("  · 改中间的化名即可自定义；删掉某行（或行首加 #）表示不替换这一项。")
    print(f'\n下一步： batch-replace apply "{src}" "{mapping_path}"')
    return mapping_path


# ----------------------------------------------------------------------------- apply
def cmd_apply(args):
    src = Path(args.file)
    mp = Path(args.mapping)
    if not src.exists():
        eprint(f"找不到文件：{src}")
        sys.exit(1)
    if not mp.exists():
        eprint(f"找不到映射表：{mp}")
        sys.exit(1)
    rows = load_rows(mp)
    mapping, warns = enabled_mapping(rows)
    for w in warns:
        eprint(f"[注意] {w}")
    if not mapping:
        eprint("映射表里没有有效的替换项。请检查每行是否为：原名-改后名字-出现次数")
        sys.exit(1)
    print(f"将执行 {len(mapping)} 项同时替换（长词优先，替换结果不会被二次替换）：")
    for k, v in sorted(mapping.items(), key=lambda kv: -len(kv[0])):
        print(f"  {k} -> {v}")

    text_before = extract_text(src)
    for k, v in mapping.items():
        if v in text_before:
            eprint(f"[注意] 替换词“{v}”在原文中已存在（{text_before.count(v)} 次），请留意是否冲突。")

    if args.dry_run:
        hits = count_terms(text_before, list(mapping.keys()))
        print("\n[dry-run] 仅统计，不改文件：")
        for k in sorted(mapping, key=len, reverse=True):
            print(f"  {k}: 原文出现 {hits.get(k, 0)} 次 -> {mapping[k]}")
        return

    out = Path(args.out) if args.out else safe_out_path(src)
    in_place = out.resolve() == src.resolve()
    if in_place:
        bak = src.with_name(f"{src.stem}_原始备份_{datetime.now().strftime('%H%M%S')}{src.suffix}")
        shutil.copy2(src, bak)
        print(f"检测到将覆盖原文件，已先备份原文件到：{bak}")

    print(f"\n正在替换 -> {out.name} ...")
    t0 = time.time()
    cleaned_meta = 0
    if src.suffix.lower() == ".docx":
        counts, cleaned_meta = replace_docx_file(src, out, mapping, clear_metadata=True)
    else:
        txt = src.read_text(encoding="utf-8", errors="ignore")
        new_txt, counts = replace_text_plain(txt, mapping)
        out.write_text(new_txt, encoding="utf-8")
    print(f"替换完成（{time.time()-t0:.1f}s）。各项命中次数：")
    for k in sorted(mapping, key=lambda x: -counts.get(x, 0)):
        print(f"  {k} -> {mapping[k]} : {counts.get(k, 0)} 次")
    zero = [k for k in mapping if counts.get(k, 0) == 0]
    if zero:
        eprint("  [提示] 以下替换项命中 0 次（可能被更长候选词覆盖，或只出现在未抽样到的位置）：" + "、".join(zero))
    total = sum(counts.values())
    print(f"合计替换 {total} 处。")
    if src.suffix.lower() == ".docx":
        if cleaned_meta > 0:
            print(f"元数据已清空：作者/最后修改者/公司等共 {cleaned_meta} 项（docProps/core.xml、app.xml）。")
        else:
            print("元数据检查：文档中没有发现作者/公司等可清空的元数据。")

    # 校验
    try:
        after = extract_text(out)
        leftover = {k: after.count(k) for k in mapping if after.count(k) > 0}
        if leftover:
            eprint("[校验警告] 替换后仍发现原词（可能是跨段落/被拆到不同文本框）：" + json.dumps(leftover, ensure_ascii=False))
        else:
            print("校验通过：所有替换项的原词在输出中均已不存在。")
    except Exception as e:
        eprint(f"[校验跳过] {e!r}")

    # 把实际命中次数写回映射表与候选清单（保留勾选状态、类型、来源）
    if mp.suffix.lower() != ".csv":
        jp = candidates_json_path(mp)
        wrote_from_json = False
        if jp.exists():
            try:
                data = json.loads(jp.read_text(encoding="utf-8"))
                rebuilt = []
                for x in data:
                    orig = x.get("orig", "")
                    cnt = int(counts.get(orig, x.get("count", 0))) if orig in mapping else int(x.get("count", 0))
                    if orig in mapping:
                        x["count"] = cnt
                    rebuilt.append({
                        "启用": "1" if x.get("enabled", True) else "0",
                        "类型": x.get("type", ""),
                        "原文": orig,
                        "替换为": x.get("repl", ""),
                        "出现次数": str(cnt),
                        "来源": x.get("source", ""),
                    })
                write_mapping_md(rebuilt, mp)
                jp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                wrote_from_json = True
            except Exception as e:
                eprint(f"[提示] 更新候选清单失败（不影响替换结果）：{e!r}")
        if not wrote_from_json:
            for r in rows:
                if r["原文"] in mapping:
                    r["出现次数"] = str(counts.get(r["原文"], 0))
            write_mapping_md(rows, mp)
        print(f"映射表已更新出现次数：{mp}")

    # 记录替换历史（还原时据此找到映射表；不保存原文副本）
    try:
        add_history({
            "type": "replace",
            "id": uuid.uuid4().hex[:12],
            "source": str(src.resolve()),
            "output": str(out.resolve()),
            "map": str(mp.resolve()),
            "created": now_iso(),
            "hits": total,
            "terms": len(mapping),
            "meta_cleared": cleaned_meta,
        })
        print("已记录替换历史（还原时按映射表把化名换回原名，可放心继续编辑替换后的文件）。")
    except Exception as e:
        eprint(f"[提示] 记录替换历史失败（不影响替换结果）：{e!r}")

    print(f"输出文件：{out}")
    return out


# ----------------------------------------------------------------------------- restore
def reverse_mapping(rows):
    """把映射表翻成 化名 -> 原名；同一化名对应多个原名时取第一条并给出提示。"""
    rev = {}
    conflicts = []
    for r in rows:
        en = str(r.get("启用", "1")).strip().lower() in ("1", "true", "yes", "y", "是", "✓", "√")
        if not en:
            continue
        orig = (r.get("原文") or "").strip()
        repl = (r.get("替换为") or "").strip()
        if not orig or not repl or orig == repl:
            continue
        if repl in rev and rev[repl] != orig:
            conflicts.append((repl, rev[repl], orig))
            continue
        rev[repl] = orig
    return rev, conflicts


def cmd_restore(args):
    """按映射表反向还原：化名 -> 原名。保留用户对替换后文档所做的任何修改。"""
    src = Path(args.file)
    if not src.exists():
        eprint(f"找不到文件：{src}")
        sys.exit(1)
    hist = load_history()
    entry = find_replace_entry(src, hist)
    out = restore_out_path(src, args.out)
    if out.resolve() == src.resolve():
        eprint("还原输出不能与输入文件相同，请用 --out 指定其它路径。")
        sys.exit(1)

    map_path = find_map_path(src, entry, args.map or "")
    if map_path is None:
        eprint("找不到映射表，无法还原。")
        eprint("请用 --map 指定当时生成的 _映射.md，例如： batch-replace restore \"文档_替换后.docx\" --map \"文档_映射.md\"")
        sys.exit(1)

    rows = load_rows(map_path)
    rev, conflicts = reverse_mapping(rows)
    for repl, kept, dropped in conflicts:
        eprint(f"[注意] 化名“{repl}”同时对应“{kept}”和“{dropped}”，按映射表顺序采用“{kept}”")
    if not rev:
        eprint(f"映射表里没有可用于反向替换的条目：{map_path}")
        sys.exit(1)

    if map_path.resolve() == LONGTERM_FILE.resolve():
        print(f"[提示] 未找到本次的 _映射.md，改用长期表还原：{LONGTERM_FILE}")
    print(f"按映射表反向还原（化名 -> 原名，共 {len(rev)} 项）：{map_path}")
    for k, v in sorted(rev.items(), key=lambda kv: -len(kv[0])):
        print(f"  {k} -> {v}")

    t0 = time.time()
    if src.suffix.lower() == ".docx":
        counts, _ = replace_docx_file(src, out, rev, clear_metadata=False)
    else:
        txt = src.read_text(encoding="utf-8", errors="ignore")
        new_txt, counts = replace_text_plain(txt, rev)
        out.write_text(new_txt, encoding="utf-8")
    total = sum(counts.values())
    print(f"\n反向还原完成（{time.time()-t0:.1f}s），共替换回 {total} 处。各项命中次数：")
    for k in sorted(rev, key=lambda x: -counts.get(x, 0)):
        print(f"  {k} -> {rev[k]} : {counts.get(k, 0)} 次")
    zero = [k for k in rev if counts.get(k, 0) == 0]
    if zero:
        print("  [提示] 这些化名在当前文档里没出现（可能你已手动改过）：" + "、".join(zero))
    print("替换后文件里的其他修改都会原样保留，只把映射表里的化名换回原名。")

    try:
        after = extract_text(out)
        left = {k: after.count(k) for k in rev if after.count(k) > 0}
        if left:
            eprint("[校验提示] 还原后仍发现这些化名（可能化名同时是普通文字）：" + json.dumps(left, ensure_ascii=False))
        else:
            print("校验通过：映射表里的化名已全部还原为原名。")
    except Exception as e:
        eprint(f"[校验跳过] {e!r}")

    try:
        add_history({
            "type": "restore", "id": entry.get("id", "") if entry else "",
            "source": str(src.resolve()), "output": str(out.resolve()),
            "map": str(map_path.resolve()), "created": now_iso(), "mode": "reverse",
            "hits": total,
        })
    except Exception as e:
        eprint(f"[警告] 记录还原历史失败：{e!r}")

    print(f"还原文件：{out}")
    return out


def cmd_alias(args):
    """App 手动添加候选时调用：按类型生成默认化名/掩码，并统计原文在文档中的出现次数。"""
    typ = LABEL_TYPES.get(args.type, args.type)
    orig = normalize_term(args.orig)
    if not orig:
        eprint("原名为空")
        sys.exit(1)
    avoid_set = {x.strip() for x in (args.avoid or "").split(",") if x.strip()}
    full = ""
    cnt = 0
    if args.doc:
        p = Path(args.doc)
        if p.exists():
            try:
                full = extract_text(p)
                cnt = count_terms(full, [orig]).get(orig, 0)
            except Exception as e:
                eprint(f"[警告] 读取文档失败：{e!r}")
    repl = alias_for_type(typ, orig, full, avoid_set)
    print(json.dumps({"repl": repl, "count": cnt}, ensure_ascii=False))


def cmd_run(args):
    print("=" * 60)
    print("一站式批量替换：识别 -> 生成映射表 -> 确认 -> 替换")
    print("=" * 60)
    mapping_path = cmd_scan(args)
    if args.yes:
        proceed = True
    else:
        try:
            ans = input("\n请检查/修改映射表后，按回车开始替换（输入 q 退出）: ").strip().lower()
        except EOFError:
            ans = ""
        proceed = ans not in ("q", "quit", "n", "no")
    if not proceed:
        print(f"已退出，未修改文档。映射表保留在：{mapping_path}")
        return
    args.mapping = str(mapping_path)
    args.dry_run = False
    cmd_apply(args)


def main():
    ap = argparse.ArgumentParser(description="本地文件助手引擎（规则识别 + 本地模型查漏补缺；映射表为 Markdown）")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("file", help="待处理文档：.docx / .txt / .md")
        p.add_argument("--url", default=DEFAULT_URL, help=f"本地模型 OpenAI 接口地址（默认 {DEFAULT_URL}）")
        p.add_argument("--model", default=DEFAULT_MODEL, help=f"模型名（默认 {DEFAULT_MODEL}）")
        p.add_argument("--longterm", default="", help="指定长期表路径（默认 ~/Library/Application Support/文件助手/长期表.md）")
        p.add_argument("--no-longterm", action="store_true", help="本次忽略长期表")
        p.add_argument("--only-longterm", action="store_true", help="只用长期表：跳过规则识别与本地模型，直接生成映射表")

    ps = sub.add_parser("scan", help="规则识别 + 本地模型查漏补缺，生成 映射.md 与 候选.json")
    common(ps)
    ps.add_argument("--samples", type=int, default=8, help="从全文均匀抽取多少段样本（默认 8，长文档建议 10~12）")
    ps.add_argument("--sample-size", type=int, default=1800, help="每段样本字符数（默认 1800）")
    ps.add_argument("--no-llm", action="store_true", help="不调用本地模型，只生成空白映射模板")
    ps.add_argument("--out-dir", default="", help="映射表输出目录（默认与文档同目录）")

    pa = sub.add_parser("apply", help="按映射表替换并生成新文档（原文件不改动，可随时按映射表还原）")
    pa.add_argument("file", help="待替换文档")
    pa.add_argument("mapping", help="映射表 .md（scan 生成；也兼容旧 .csv）")
    pa.add_argument("--out", default="", help="输出文件路径（默认 原文件名_替换后.docx）")
    pa.add_argument("--dry-run", action="store_true", help="只统计每项出现次数，不写文件")

    prs = sub.add_parser("restore", help="还原：按映射表把化名反向替换回原名（保留你对替换后文档的修改）")
    prs.add_argument("file", help="替换后的文档（也可是原文件）")
    prs.add_argument("--out", default="", help="还原输出路径（默认 原文件名_还原.docx）")
    prs.add_argument("--map", default="", help="映射表 .md（默认自动用替换时记录的映射表，或同目录的 _映射.md）")

    pal = sub.add_parser("alias", help="为手动添加的候选生成默认化名/掩码（供 App 调用）")
    pal.add_argument("--type", required=True, help="类型：人名/地名/公司/住址/手机/身份证/产权证/编号")
    pal.add_argument("--orig", required=True, help="原文")
    pal.add_argument("--avoid", default="", help="已占用的化名（逗号分隔）")
    pal.add_argument("--doc", default="", help="文档路径（用于避免化名与正文冲突，并统计出现次数）")

    plt = sub.add_parser("longterm", help="查看/编辑长期表：每次识别自动沿用的固定替换项，不用重新识别")
    plt.add_argument("--file", default="", help="自定义长期表路径")
    plt.add_argument("--path", action="store_true", help="只打印长期表路径")
    plt.add_argument("--add", action="append", default=[], help="添加或更新一项，如 '王明-wm'（可重复）")
    plt.add_argument("--add-from", default="", help="从已有 _映射.md 批量导入启用项")
    plt.add_argument("--remove", action="append", default=[], help="按原名移除一项（可重复）")
    plt.add_argument("--edit", action="store_true", help="用默认文本编辑器打开长期表")

    pr = sub.add_parser("run", help="一站式：scan -> 确认 -> apply")
    common(pr)
    pr.add_argument("--samples", type=int, default=8)
    pr.add_argument("--sample-size", type=int, default=1800)
    pr.add_argument("--no-llm", action="store_true")
    pr.add_argument("--out-dir", default="")
    pr.add_argument("--out", default="")
    pr.add_argument("--yes", action="store_true", help="不询问，识别完直接替换")

    args = ap.parse_args()
    if args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "apply":
        cmd_apply(args)
    elif args.cmd == "restore":
        cmd_restore(args)
    elif args.cmd == "alias":
        cmd_alias(args)
    elif args.cmd == "longterm":
        cmd_longterm(args)
    elif args.cmd == "run":
        cmd_run(args)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
