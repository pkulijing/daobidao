"""Context-aware Chinese Inverse Text Normalization (ITN).

Pure Python, zero external dependencies. Converts spoken Chinese numerals
(``一二三``, ``一百二十三``, ``二零二六年五月八号``, ``百分之五十``,
``三点一四``, ``下午三点半``, ``五十万``, etc.) into Arabic digits while
protecting idioms, fixed phrases, adverbial ``一点``, weekdays, and
approximate small-number pairs (``三五天``, ``两三个``).
"""

from __future__ import annotations

import re

# Digit mappings
_DIGIT_MAP: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "幺": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

# Pure digit-by-digit characters (excludes ``两``)
_SERIAL_DIGIT_CHARS = "零〇一二三四五六七八九幺"
_SERIAL_DIGIT_MAP = {c: str(_DIGIT_MAP[c]) for c in _SERIAL_DIGIT_CHARS}

_CN_NUM_CHARS = "零〇一二两三四五六七八九十百千万亿"
_CN_NUM_RE = rf"[{_CN_NUM_CHARS}]+"
_CN_SMALL_RE = r"[零〇一二两三四五六七八九十百千]+"
_CN_INT_24_RE = r"(?:二十[一二三四]|二十|十[一二三四五六七八九]|十|[零〇一二两三四五六七八九])"
_CN_MONTH_RE = r"(?:十[一二]|十|[一二三四五六七八九])"
_CN_DAY_RE = (
    r"(?:三十一|三十|二十[一二三四五六七八九]|二十|"
    r"十[一二三四五六七八九]|十|[一二三四五六七八九])"
)

# Protected idioms, fixed phrases, and non-numeric expressions.
# Sorted longest-first when building the regex.
_PROTECTED_PHRASES: tuple[str, ...] = (
    # Idioms & set phrases
    "天下三分",
    "一个比一个",
    "一个人",
    "一下子",
    "一瞬间",
    "一开始",
    "一上来",
    "一口气",
    "一辈子",
    "一不小心",
    "一心一意",
    "一举两得",
    "一模一样",
    "一目了然",
    "一帆风顺",
    "一如既往",
    "一气呵成",
    "一针见血",
    "一五一十",
    "一知半解",
    "一厢情愿",
    "一视同仁",
    "一落千丈",
    "一蹴而就",
    "一箭双雕",
    "一劳永逸",
    "一成不变",
    "一概而论",
    "一举一动",
    "一朝一夕",
    "一刀切",
    "一清二楚",
    "一塌糊涂",
    "一言难尽",
    "一年一度",
    "一分为二",
    "一知",
    "一方面",
    "一会儿",
    "一会",
    "一步步",
    "一个个",
    "一天天",
    "一下",
    "一直",
    "一起",
    "一般",
    "一样",
    "一定",
    "一些",
    "一切",
    "一共",
    "一边",
    "一面",
    "一旦",
    "统一",
    "唯一",
    "单一",
    "同一",
    "不一",
    "天下第一",
    "二话不说",
    "独一无二",
    "二手",
    "二次元",
    "二维码",
    "二氧化碳",
    "接二连三",
    "举一反三",
    "两全其美",
    "两败俱伤",
    "两口子",
    "两边",
    "两侧",
    "两旁",
    "两端",
    "两头",
    "两者",
    "两难",
    "两极",
    "两个",
    "三角形",
    "三明治",
    "三心二意",
    "三言两语",
    "三番五次",
    "三头六臂",
    "三生有幸",
    "三顾茅庐",
    "三足鼎立",
    "三长两短",
    "三天两头",
    "三更半夜",
    "三五成群",
    "不三不四",
    "朝三暮四",
    "推三阻四",
    "颠三倒四",
    "丢三落四",
    "说三道四",
    "挑三拣四",
    "三角",
    "三思",
    "三观",
    "再三",
    "四合院",
    "四通八达",
    "四平八稳",
    "四分五裂",
    "四面楚歌",
    "四舍五入",
    "四不像",
    "四面八方",
    "四周",
    "四处",
    "四面",
    "四方",
    "四季",
    "四肢",
    "四海",
    "五颜六色",
    "五花八门",
    "五光十色",
    "五湖四海",
    "五彩缤纷",
    "五体投地",
    "五味杂陈",
    "五音不全",
    "五谷丰登",
    "五福临门",
    "五险一金",
    "五官",
    "五脏",
    "五谷",
    "五指",
    "五金",
    "六神无主",
    "六亲不认",
    "六边形",
    "六合",
    "六腑",
    "六根",
    "六角",
    "七上八下",
    "七零八落",
    "七嘴八舌",
    "七手八脚",
    "七拼八凑",
    "七窍生烟",
    "七情六欲",
    "七扭八歪",
    "七七八八",
    "乱七八糟",
    "八面玲珑",
    "八仙过海",
    "八竿子",
    "八宝粥",
    "八爪鱼",
    "八进制",
    "八辈子",
    "胡说八道",
    "半斤八两",
    "八九不离十",
    "八卦",
    "八成",
    "八方",
    "八字",
    "八股",
    "八哥",
    "九牛一毛",
    "九死一生",
    "九曲回肠",
    "九牛二虎",
    "九五之尊",
    "九九归一",
    "九州",
    "九霄",
    "九泉",
    "十有八九",
    "十字路口",
    "十字架",
    "十全十美",
    "十拿九稳",
    "十万火急",
    "十恶不赦",
    "十面埋伏",
    "十足",
    "十字",
    "十指",
    "十全",
    "十成",
    "百分百",
    "百折不挠",
    "百发百中",
    "百花齐放",
    "百战百胜",
    "百依百顺",
    "百科",
    "百货",
    "百合",
    "百姓",
    "百般",
    "百倍",
    "千方百计",
    "千辛万苦",
    "千篇一律",
    "千钧一发",
    "千载难逢",
    "千变万化",
    "千差万别",
    "千丝万缕",
    "千头万绪",
    "千家万户",
    "千山万水",
    "千军万马",
    "千古",
    "千里",
    "千年",
    "千秋",
    "万不得已",
    "万无一失",
    "万众一心",
    "万事大吉",
    "万水千山",
    "万紫千红",
    "万象更新",
    "万古长青",
    "万分",
    "万能",
    "万物",
    "万岁",
    "万幸",
    "万丈",
    "万千",
    "万万",
    "亿万",
    # Weekdays
    "星期一",
    "星期二",
    "星期三",
    "星期四",
    "星期五",
    "星期六",
    "星期日",
    "星期天",
    "礼拜一",
    "礼拜二",
    "礼拜三",
    "礼拜四",
    "礼拜五",
    "礼拜六",
    "礼拜日",
    "礼拜天",
    "周一",
    "周二",
    "周三",
    "周四",
    "周五",
    "周六",
    "周日",
    # Dialect / non-numeric 幺
    "幺蛾子",
    "幺妹",
    "老幺",
    # Safe common adverbial / idiom phrases with single digits
    "一点都没",
    "一点也不",
    "一点都不",
    "一点没",
    "一点用",
    "一点意思",
    "一点小事",
    "一点儿",
    "一点点",
    "差一点",
)

# Clean up any accidental duplicates / placeholders and sort longest first
_PROTECTED_SORTED = sorted(set(_PROTECTED_PHRASES), key=len, reverse=True)
_PROTECTED_EXTRA_PATTERNS = (
    r"(?<!分)之一",
    r"(?<![一二两三四五六七八九十零])十分(?![钟之一])",
    r"(?<![一二两三四五六七八九十百零])千万",
)
_PROTECTED_RE = re.compile(
    "|".join(
        [
            *(re.escape(p) for p in _PROTECTED_SORTED),
            *_PROTECTED_EXTRA_PATTERNS,
        ]
    )
)

# Adverbial 一点 patterns: e.g. 慢一点, 有一点, 这一点, 一点儿
_ADV_YIDIAN_RE = re.compile(
    r"(?:快|慢|早|晚|多|少|好|坏|大|小|高|低|长|短|远|近|轻|重|亮|暗|"
    r"冷|热|暖|凉|紧|松|深|浅|宽|窄|厚|薄|粗|细|贵|便宜|简单|复杂|"
    r"清楚|明白|认真|小心|安静|差|有|这|那|每)一点"
    r"|一点(?:儿|点|都不|也没|也没用|意思|小事)"
)

# Approximate small-number pairs before classifiers (三五天, 两三个, 七八个)
_APPROX_CLASSIFIERS = (
    "个天年月日次遍岁人本张台件家条句步秒分位套份批组棵颗块只头匹辆架栋层排"
)
_APPROX_PAIR_RE = re.compile(
    rf"([一二两三四五六七八])([二三四五六七八九])(?=[{_APPROX_CLASSIFIERS}])"
)

# Strong units that trigger single-digit conversion
_STRONG_UNITS = (
    "块钱|摄氏度|华氏度|小时|分钟|毫秒|微秒|千克|公斤|千米|厘米|毫米|"
    "微米|纳米|英寸|平方|立方|毫升|千瓦|赫兹|字节|线程|端口|号楼|号线|"
    "美元|欧元|日元|元|块|毛|角|克|斤|吨|公里|米|升|度|瓦|伏|安|"
    "像素|帧|倍|折|档|核|室|层|楼|秒|周|岁|页|行|列|章|节|题|"
    "KB|MB|GB|TB|PB|B|M|K"
)

# Precompiled conversion regexes
_PERCENT_RE = re.compile(
    rf"(百分|千分)之({_CN_NUM_RE}(?:点[{_SERIAL_DIGIT_CHARS}]+)?)"
)
_FRACTION_RE = re.compile(rf"({_CN_NUM_RE})分之({_CN_NUM_RE})")
_YEAR_RE = re.compile(rf"([{_SERIAL_DIGIT_CHARS}]{{4}})年")
_DATE_FULL_RE = re.compile(rf"({_CN_MONTH_RE})月({_CN_DAY_RE})(号|日)")
_DATE_MONTH_RE = re.compile(rf"(?<![个几每多少两])({_CN_MONTH_RE})月")
_DATE_DAY_RE = re.compile(rf"({_CN_DAY_RE})(号|日)")
_TIME_HALF_RE = re.compile(rf"({_CN_INT_24_RE})点(半|整|钟|一刻|三刻)")
_TIME_MIN_RE = re.compile(
    rf"({_CN_INT_24_RE})点(零[{_SERIAL_DIGIT_CHARS}]|十[一二三四五六七八九]?|"
    rf"[二三四五]十[一二三四五六七八九]?|[一二三四五六七八九])分"
)
_TIME_NO_FEN_HOUR_RE = (
    r"(?:二(?:十[一二三四]?)?|十[一二三四五六七八九]?|[一二三四五六七八九])"
)
_TIME_NO_FEN_RE = re.compile(
    rf"({_TIME_NO_FEN_HOUR_RE})点([二三四五]十[一二三四五六七八九]?|"
    rf"十[一二三四五六七八九]?|零[{_SERIAL_DIGIT_CHARS}])"
)
_TIME_PREFIX_RE = re.compile(
    rf"(上午|下午|早上|晚上|凌晨|中午|傍晚|明天|今天|昨天)({_CN_INT_24_RE})点"
)
_VERSION_RE = re.compile(
    rf"({_CN_SMALL_RE})点([{_SERIAL_DIGIT_CHARS}]+)"
    rf"点([{_SERIAL_DIGIT_CHARS}]+)(?:点([{_SERIAL_DIGIT_CHARS}]+))?"
)
_DECIMAL_RE = re.compile(rf"(负)?({_CN_NUM_RE})点([{_SERIAL_DIGIT_CHARS}]+)")
_RATIO_RE = re.compile(
    rf"(?<![个名次天年])({_CN_SMALL_RE})比({_CN_SMALL_RE})(?!一个|更|较)"
)
_CN_NO_LARGE_RE = r"[零〇一二两三四五六七八九十百千]+"
_YI_WAN_RE = re.compile(
    rf"(?P<yi>{_CN_NO_LARGE_RE})亿"
    rf"(?:零)?(?P<wan>[一二两三四五六七八九十百千]+)万"
)
_TAIL_CLASSIFIER_GUARD = r"[个年月日号天周岁次遍元块台套件份批组张家位名条项章节目页行列步倍折核帧栋]"
_LARGE_UNIT_RE = re.compile(
    rf"(?P<num>{_CN_NO_LARGE_RE})(?P<unit>[万亿])"
    rf"(?P<tail>[零〇一二两三四五六七八九十百千]{{2,}}|"
    rf"[零〇一二两三四五六七八九十百千](?!{_TAIL_CLASSIFIER_GUARD}))?"
)
_COMPOUND_RE = re.compile(
    r"[零〇一二两三四五六七八九十百千]*[十百千]"
    r"[零〇一二两三四五六七八九十百千]*"
)
_BARE_TEN_RE = re.compile(
    r"(?:第)十|"
    r"十(?=[个天年月日周岁元块毛角秒分时次遍位名条项章节目页行列步件家张台套份批组层楼室折倍核帧])"
)
_SERIAL_RE = re.compile(rf"[{_SERIAL_DIGIT_CHARS}]{{2,}}")
_NEG_SINGLE_RE = re.compile(
    r"(负|零下)([一二两三四五六七八九])(?![十百千万亿])"
)
_LATIN_PREFIX_SAFE_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9_.\-]*|版本)([零〇一二三四五六七八九])"
    r"(?![零〇一二三四五六七八九十百千万亿])"
)
_RANGE_RE = re.compile(
    rf"([一二两三四五六七八九]|\d+)到([一二两三四五六七八九]|\d+)"
    rf"(?=[{_APPROX_CLASSIFIERS}元块秒分小时天周月年岁页行列章节目倍折核帧GBMK])"
)
_MATH_RE = re.compile(
    r"([零〇一二两三四五六七八九]|\d+)"
    r"(加|减|乘以?|除以?)"
    r"([零〇一二两三四五六七八九]|\d+)"
    r"(?:等于([零〇一二两三四五六七八九]|\d+))?"
)
_STRONG_UNIT_SINGLE_RE = re.compile(
    rf"([一二两三四五六七八九])(?={_STRONG_UNITS})"
)
_PREFIX_UNIT_SINGLE_RE = re.compile(
    r"(满|共|约|大约|超过|不到|近)([一二两三四五六七八九])"
    r"(?=[个天年月日次遍岁元块秒分])"
)

# Pending numeral suffix pattern for streaming holdback
_PENDING_NUMERAL_RE = re.compile(
    r"(?:百分之|千分之|负|零下|第|[零〇一二两三四五六七八九十百千万亿点]+)$"
)


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------


def _parse_serial_digits(s: str) -> str:
    return "".join(_SERIAL_DIGIT_MAP[c] for c in s)


def _parse_section(s: str) -> int:
    """Parse a Chinese integer section < 10000 (handles 十/百/千 and colloquial
    trailing omissions like ``一百二`` -> 120, ``两百五`` -> 250, ``两千五`` -> 2500).
    """
    if not s:
        return 0
    if s.isdigit():
        return int(s)

    # Check if purely serial digits
    if all(c in _SERIAL_DIGIT_MAP for c in s):
        return int(_parse_serial_digits(s))

    total = 0
    cur = 0
    last_unit = 0
    saw_zero = False
    units = {"十": 10, "百": 100, "千": 1000}

    for ch in s:
        if ch in ("零", "〇"):
            saw_zero = True
            continue
        if ch in _DIGIT_MAP:
            cur = _DIGIT_MAP[ch]
        elif ch in units:
            unit = units[ch]
            if cur == 0 and unit == 10 and total == 0:
                cur = 1
            total += cur * unit
            cur = 0
            last_unit = unit
            saw_zero = False
        else:
            raise ValueError(f"unexpected char {ch!r} in {s!r}")

    if cur:
        # Colloquial omission: 一百二=120, 两百五=250, 两千五=2500
        if not saw_zero and last_unit >= 100:
            total += cur * (last_unit // 10)
        else:
            total += cur
    return total


def _parse_cn_number(s: str) -> int | float:
    """Parse a Chinese integer/decimal string into int or float."""
    if not s:
        return 0
    if "." in s:
        return float(s)
    if s.isdigit():
        return int(s)
    if "点" in s:
        int_part, frac_part = s.split("点", 1)
        int_val = _parse_cn_number(int_part) if int_part else 0
        frac_str = _parse_serial_digits(frac_part)
        return float(f"{int_val}.{frac_str}")

    if "亿" in s:
        hi, lo = s.split("亿", 1)
        hi_val = int(_parse_cn_number(hi)) if hi else 1
        lo_val = int(_parse_cn_number(lo)) if lo else 0
        return hi_val * 100_000_000 + lo_val

    if "万" in s:
        hi, lo = s.split("万", 1)
        hi_val = _parse_section(hi) if hi else 1
        if not lo:
            return hi_val * 10_000
        if len(lo) == 1 and lo in _DIGIT_MAP and lo not in ("零", "〇"):
            # Colloquial: 三万八 -> 38000
            return hi_val * 10_000 + _DIGIT_MAP[lo] * 1_000
        return hi_val * 10_000 + _parse_section(lo)

    return _parse_section(s)


def _format_num_token(s: str) -> str:
    """Format a parsed Chinese number string as a clean Arabic numeral string."""
    if "点" in s:
        int_part, frac_part = s.split("点", 1)
        int_val = _parse_cn_number(int_part) if int_part else 0
        frac_str = _parse_serial_digits(frac_part)
        return f"{int_val}.{frac_str}"
    if all(c in _SERIAL_DIGIT_MAP for c in s) and len(s) >= 2:
        return _parse_serial_digits(s)
    return str(_parse_cn_number(s))


def _format_large_unit(match: re.Match[str]) -> str:
    num_str = match.group("num")
    unit = match.group("unit")
    tail = match.group("tail")

    if tail:
        # Compound with trailing part: expand fully to integer
        full = f"{num_str}{unit}{tail}"
        return str(_parse_cn_number(full))

    if num_str.replace(".", "", 1).isdigit():
        return f"{num_str}{unit}"

    val = _parse_cn_number(num_str)
    # e.g. 一千万 -> 1000万, 五十万 -> 50万, 两亿 -> 2亿
    return f"{val}{unit}"


# --------------------------------------------------------------------------
# Protected-span masking
# --------------------------------------------------------------------------


_WANYI_SAFE_RE = re.compile(
    r"(?<![0-9零〇一二两三四五六七八九十百千万亿])万一(?![十百千])"
)


def _mask_protected(text: str) -> tuple[str, list[str]]:
    spans: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        idx = len(spans)
        spans.append(m.group(0))
        return f"\ue000{idx}\ue001"

    def _stash_approx(m: re.Match[str]) -> str:
        d1, d2 = m.group(1), m.group(2)
        if _DIGIT_MAP[d2] - _DIGIT_MAP[d1] in (1, 2):
            return _stash(m)
        return m.group(0)

    masked = _PROTECTED_RE.sub(_stash, text)
    masked = _WANYI_SAFE_RE.sub(_stash, masked)
    masked = _ADV_YIDIAN_RE.sub(_stash, masked)
    masked = _APPROX_PAIR_RE.sub(_stash_approx, masked)
    return masked, spans


def _restore_protected(text: str, spans: list[str]) -> str:
    for idx, original in enumerate(spans):
        text = text.replace(f"\ue000{idx}\ue001", original)
    return text


# --------------------------------------------------------------------------
# Conversion passes
# --------------------------------------------------------------------------


def _replace_percent(m: re.Match[str]) -> str:
    kind = m.group(1)
    num_str = m.group(2)
    symbol = "%" if kind == "百分" else "‰"
    if num_str == "百":
        return f"100{symbol}"
    return f"{_format_num_token(num_str)}{symbol}"


def _replace_fraction(m: re.Match[str]) -> str:
    denom = _parse_cn_number(m.group(1))
    numer = _parse_cn_number(m.group(2))
    return f"{numer}/{denom}"


def _replace_latin_prefix(m: re.Match[str]) -> str:
    prefix = m.group(1)
    digit = str(_DIGIT_MAP[m.group(2)])
    if prefix == "版本" or prefix.lower() == "v":
        return f"{prefix}{digit}"
    return f"{prefix} {digit}"


def _replace_single(s: str) -> str:
    return s if s.isdigit() else str(_DIGIT_MAP[s])


def normalize_chinese_numbers(text: str) -> str:
    """Convert spoken Chinese numbers in ``text`` to Arabic numerals.

    Preserves idioms, fixed phrases, adverbial ``一点``, weekdays, and
    approximate small-number pairs like ``三五天``.
    """
    if not text:
        return text
    # Fast path: skip regexes if no Chinese numeral characters exist
    if not any(ch in _CN_NUM_CHARS or ch == "幺" for ch in text):
        return text

    masked, spans = _mask_protected(text)

    # 1. Percentages & permille
    masked = _PERCENT_RE.sub(_replace_percent, masked)

    # 2. Fractions
    masked = _FRACTION_RE.sub(_replace_fraction, masked)

    # 3. Dates (4-digit year, M月D号/日, standalone M月, standalone D号/日)
    masked = _YEAR_RE.sub(
        lambda m: f"{_parse_serial_digits(m.group(1))}年", masked
    )
    masked = _DATE_FULL_RE.sub(
        lambda m: (
            f"{_parse_cn_number(m.group(1))}月"
            f"{_parse_cn_number(m.group(2))}{m.group(3)}"
        ),
        masked,
    )
    masked = _DATE_MONTH_RE.sub(
        lambda m: f"{_parse_cn_number(m.group(1))}月", masked
    )
    masked = _DATE_DAY_RE.sub(
        lambda m: f"{_parse_cn_number(m.group(1))}{m.group(2)}", masked
    )

    # 4. Times (before decimals so 三点四十 / 九点十五分 are times, not 3.40)
    masked = _TIME_HALF_RE.sub(
        lambda m: f"{_parse_cn_number(m.group(1))}点{m.group(2)}", masked
    )
    masked = _TIME_MIN_RE.sub(
        lambda m: (
            f"{_parse_cn_number(m.group(1))}点"
            + (
                _parse_serial_digits(m.group(2))
                if m.group(2).startswith("零")
                else str(_parse_cn_number(m.group(2)))
            )
            + "分"
        ),
        masked,
    )
    masked = _TIME_NO_FEN_RE.sub(
        lambda m: (
            f"{_parse_cn_number(m.group(1))}点"
            + (
                _parse_serial_digits(m.group(2))
                if m.group(2).startswith("零")
                else str(_parse_cn_number(m.group(2)))
            )
        ),
        masked,
    )
    masked = _TIME_PREFIX_RE.sub(
        lambda m: f"{m.group(1)}{_parse_cn_number(m.group(2))}点", masked
    )

    # 5. Multi-dot versions (三点一二点五 -> 3.12.5)
    def _replace_version(m: re.Match[str]) -> str:
        parts = [str(_parse_cn_number(m.group(1)))]
        parts.append(_parse_serial_digits(m.group(2)))
        parts.append(_parse_serial_digits(m.group(3)))
        if m.group(4):
            parts.append(_parse_serial_digits(m.group(4)))
        return ".".join(parts)

    masked = _VERSION_RE.sub(_replace_version, masked)

    # 6. Decimals & signed decimals (一点七B -> 1.7B, 负三点五 -> -3.5)
    masked = _DECIMAL_RE.sub(
        lambda m: (
            ("-" if m.group(1) else "")
            + f"{_parse_cn_number(m.group(2))}."
            + _parse_serial_digits(m.group(3))
        ),
        masked,
    )

    # 7. Ratios (十六比九 -> 16:9)
    masked = _RATIO_RE.sub(
        lambda m: (
            f"{_parse_cn_number(m.group(1))}:{_parse_cn_number(m.group(2))}"
        ),
        masked,
    )

    # 8. Large round 万 / 亿 numbers (keep clean suffix or expand compound)
    masked = _YI_WAN_RE.sub(
        lambda m: (
            f"{_parse_cn_number(m.group('yi'))}亿"
            f"{_parse_cn_number(m.group('wan'))}万"
        ),
        masked,
    )
    masked = _LARGE_UNIT_RE.sub(_format_large_unit, masked)

    # 9. Compound numbers with 十 / 百 / 千
    masked = _COMPOUND_RE.sub(
        lambda m: (
            m.group(0)
            if m.group(0) == "十"
            else str(_parse_cn_number(m.group(0)))
        ),
        masked,
    )
    masked = _BARE_TEN_RE.sub(
        lambda m: "第10" if m.group(0) == "第十" else "10", masked
    )

    # 10. Pure digit-by-digit sequences (length >= 2)
    masked = _SERIAL_RE.sub(lambda m: _parse_serial_digits(m.group(0)), masked)

    # 11. Single digits in unambiguous numeric contexts
    masked = _NEG_SINGLE_RE.sub(
        lambda m: (
            f"-{_DIGIT_MAP[m.group(2)]}"
            if m.group(1) == "负"
            else f"零下{_DIGIT_MAP[m.group(2)]}"
        ),
        masked,
    )
    masked = _LATIN_PREFIX_SAFE_RE.sub(_replace_latin_prefix, masked)
    masked = _RANGE_RE.sub(
        lambda m: (
            f"{_replace_single(m.group(1))}到{_replace_single(m.group(2))}"
        ),
        masked,
    )
    masked = _MATH_RE.sub(
        lambda m: (
            f"{_replace_single(m.group(1))}{m.group(2)}"
            f"{_replace_single(m.group(3))}"
            + (f"等于{_replace_single(m.group(4))}" if m.group(4) else "")
        ),
        masked,
    )
    masked = _PREFIX_UNIT_SINGLE_RE.sub(
        lambda m: f"{m.group(1)}{_DIGIT_MAP[m.group(2)]}", masked
    )
    masked = _STRONG_UNIT_SINGLE_RE.sub(
        lambda m: str(_DIGIT_MAP[m.group(1)]), masked
    )

    return _restore_protected(masked, spans)


def ends_with_pending_numeral(text: str) -> bool:
    """Return True if ``text`` ends with a possibly incomplete Chinese numeral.

    Used by streaming holdback so tokens like ``百分之`` or ``一二`` are not
    split across committed deltas before the rest of the number arrives.
    """
    if not text:
        return False
    return bool(_PENDING_NUMERAL_RE.search(text))
