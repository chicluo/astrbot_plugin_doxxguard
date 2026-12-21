# -*- coding: utf-8 -*-
"""开盒（doxxing）类内容的文本识别规则。

设计原则
--------
1. **误杀比漏判更贵**。act 模式下误判 = 撤回正常消息 + 禁言无辜用户。
   所以只有**无歧义**的证据才给 high；需要语境的证据一律 medium，
   默认不触发处置（`medium_counts=false`）。
2. **强特征要真校验**。18 位身份证必须过 GB11643 校验位，
   否则「订单号 123456202401151234」这种会被当成身份证。
3. **不要在压平空白后的串上匹配号码**。跨行拼接会把
   「138001\\n38000」拼成合法手机号。号码只在保留换行的文本上匹配。
4. **抵抗绕过**：全角、零宽、空格拆字。但这些归一化只作用于词表匹配。
5. **构造号不是隐私**。测试号、连号批次、全同尾数这类号码不指向任何
   真人，判 high 只会把「正在测自己系统的人」禁言。它们降 medium 留证，
   但真正的号码照旧 high —— 见 `_is_synthetic_phone`。

所有规则都是纯函数，不依赖 AstrBot，便于单测。
"""

from __future__ import annotations

import re
import unicodedata

# ---------------------------------------------------------------- 归一化

_INVISIBLE = dict.fromkeys(
    map(ord, "\u200b\u200c\u200d\u200e\u200f\u2060\ufeff\u00ad"), None
)

# AstrBot 把 @ 渲染成 `<@openid>`（或旧格式 `[At:openid]`）。openid 是 32 位
# 十六进制字母数字，会带来两种误判：
#   1. `@[A-Za-z0-9_]{4,}` 直接命中「引流号」规则 —— 只要 @ 任何人、后面
#      24 字内有「查询」，就判成黑产引流广告（真实误杀过正常群友）。
#   2. openid 里可能凑出 11 位手机号片段，被号码规则抓到。
# 所以这里把 @ 标记整体剥掉。用户手打的纯文本 `@某人` 不受影响——它本来就
# 是内容的一部分，而渲染出来的 at 只是平台标记。
_AT_MARKUP = re.compile(r"<@!?[^>\s]*>|\[At:[^\]]*\]")


def normalize(text: str) -> str:
    """规范化：NFKC（全角转半角）、去零宽、剥 @ 标记、压缩空白但**保留换行**。

    保留换行是为了让号码匹配不会跨行拼接。
    """
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    t = t.translate(_INVISIBLE)
    t = _AT_MARKUP.sub(" ", t)
    # 行内连续空白压成一个空格，但换行保留
    t = re.sub(r"[^\S\n]+", " ", t)
    return t.strip()


def _squash(text: str) -> str:
    """去掉**所有**空白（含换行），只给中文词表匹配用。

    绝不能用于号码匹配——会把跨行的数字拼起来。
    """
    return re.sub(r"\s+", "", text)


# ---------------------------------------------------------------- 强特征（号码）

# 18 位身份证：先粗匹配，再用校验位精筛
_ID18 = re.compile(
    r"(?<![0-9])"
    r"[1-9]\d{5}"
    r"(?:18|19|20)\d{2}"
    r"(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])"
    r"\d{3}"
    r"[\dXx]"
    r"(?![0-9Xx])"
)

_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK = "10X98765432"


def _id18_valid(s: str) -> bool:
    """GB11643-1999 校验位校验。

    不做这一步，「订单号 123456202401151234」这类 18 位数字串
    只要年月日凑巧合法就会被判成身份证。
    """
    if len(s) != 18:
        return False
    body, check = s[:17], s[17].upper()
    if not body.isdigit():
        return False
    total = sum(int(c) * w for c, w in zip(body, _ID_WEIGHTS))
    return _ID_CHECK[total % 11] == check


# 15 位老身份证：日常已极少，且和「报名号/订单号」无法区分。
# 因此只在**与身份证名词共现**时才认定（见 check_text）。
_ID15 = re.compile(
    r"(?<![0-9])[1-9]\d{5}\d{2}(?:0[1-9]|1[0-2])"
    r"(?:0[1-9]|[12]\d|3[01])\d{3}(?![0-9])"
)

# 中国大陆手机号
_PHONE = re.compile(r"(?<![0-9])1[3-9]\d{9}(?![0-9])")


# ---------------------------------------------------------------- 测试号 / 构造号

# 中国大陆**不存在**「四家运营商各有一个测试号」这回事，别按传言写白名单：
#   - 中国广电**确实**公布过内部测试号段：19210701 段，2021 年 5G 友好用户
#     放号测试，实放 19210701001~19210701100 共 100 个。
#   - 中国移动 / 联通 / 电信**从未公布**任何内部测试号段。
#   - 常被当成「移动测试号」的 13800138000 其实是**充值热线**（2025-02-28
#     起停用），不是测试号；148/197 等也只是普通网号，不是测试专用。
#
# 所以判定不靠运营商名单（查不全也维护不动），也不看**任何文字措辞**——
# 「这是测试号」谁都能写，按语境放行等于给真开盒留一道后门。
# 只认号码本身的**结构证据**：
#   1. 后 8 位全相同（13800000000 / 13888888888）
#   2. 同一批里前缀相同、尾号连续递增（…000/…001/…002）
#   3. 同一批里 (前 3 位, 后 3 位) 成组重复 ≥3 个 —— 批量生成常固定首尾
#   4. 公开的短信中心号码（见 `_is_smsc`）
# 外加一个官方公布过的测试号段（广电）。命中即降 medium：留证、计数，不处置。
#
# 注意 13800138000 **不在**名单里：它是中国移动真实分配的充值热线
# （2025-02-28 停用），属于真实号码而非测试号。业内拿它做联调，是因为
# 它不指向个人，不是因为它被官方定义成「测试号」。

#: 官方公布过的测试号段前缀（前 8 位）。
KNOWN_TEST_PREFIXES = (
    "19210701",  # 中国广电 2021 年 5G 内部友好用户放号测试段
)

# 短信中心号码（SMSC）：公开的运营商服务设备号，不指向任何个人，
# 拿它做联调是正当用法。它去掉 +86 后也是 11 位、落在普通手机号正则里，
# 不单独识别就会被判成泄露隐私：
#   中国移动 +8613800XYZ500，XYZ 是区号（不足三位后面补零）
#     北京 010 -> 100 -> 13800100500，深圳 0755 -> 755 -> 13800755500
#   中国联通 +8613010SSS500，SSS 是省分公司序列号
#     北京 13010112500，上海 13010314500
# 中国电信 CDMA 的短信中心号内置不可改、中国广电未公开格式，都不收。
_SMSC_MOBILE = re.compile(r"^13800\d{3}500$")
_SMSC_UNICOM = re.compile(r"^13010\d{3}500$")


def _is_smsc(num: str) -> bool:
    """判断是否为公开的短信中心号码（运营商服务设备，非个人号）。

    Args:
        num: 11 位纯数字手机号。

    Returns:
        True 表示这是移动/联通的短信中心号码。
    """
    return bool(_SMSC_MOBILE.match(num) or _SMSC_UNICOM.match(num))


def _is_synthetic_phone(num: str) -> bool:
    """判断号码是否明显由人工构造，而不是某个真人的号码。

    只认结构证据，不认运营商名单（四大运营商里只有中国广电公布过测试号段）。

    Args:
        num: 11 位纯数字手机号。

    Returns:
        True 表示该号码不可能指向真实用户。
    """
    if num[:8] in KNOWN_TEST_PREFIXES:
        return True
    # 后 8 位全相同：13800000000 / 13888888888
    if len(set(num[3:])) == 1:
        return True
    return False


def _phone_batch_synthetic(nums: list[str]) -> bool:
    """同一条消息里出现一批人工构造的号码。

    真开盒是一次泄露一两个具体的人，不会一口气贴六个同号段连号，
    也不会贴三个「前三位和后三位都一样、只有中间不同」的号码。
    这两种形状只有批量生成才会出现。

    判据（都要 ≥3 个，压住偶然）：
      - 同 8 位前缀 + 尾号连续递增
      - 同 (前 3 位, 后 3 位) 组合重复

    Args:
        nums: 本条消息命中的全部手机号。

    Returns:
        True 表示这一批是构造出来的。
    """
    if len(nums) < 3:
        return False

    by_prefix: dict[str, list[int]] = {}
    for n in nums:
        by_prefix.setdefault(n[:8], []).append(int(n[8:]))
    for tails in by_prefix.values():
        uniq = sorted(set(tails))
        # 至少 3 个不同尾号，且跨度不超过数量的 3 倍（排除碰巧同前缀）
        if len(uniq) >= 3 and uniq[-1] - uniq[0] <= max(3, len(uniq) * 3):
            return True

    # 批量生成常把首尾固定住，只改中间几位
    slots: dict[tuple[str, str], int] = {}
    for n in nums:
        key = (n[:3], n[-3:])
        slots[key] = slots.get(key, 0) + 1
    if any(c >= 3 for c in slots.values()):
        return True

    return False

# 银行卡 16-19 位（误报高，默认关）
_BANK = re.compile(r"(?<![0-9])\d{16,19}(?![0-9])")

# 快递单号：字母前缀 + 10~16 位数字
_EXPRESS = re.compile(
    r"(?<![0-9A-Za-z])(?:SF|YT|ZT|JD|JT|EMS|DBL)[0-9]{10,16}(?![0-9A-Za-z])",
    re.I,
)


# ---------------------------------------------------------------- 词表

# 「这是隐私信息」类名词。单独出现**不违规**（「我今天去办身份证了」）。
PRIVACY_NOUNS = (
    "身份证", "身份证号", "身份证正反面", "户口本", "户口簿", "户籍",
    "护照号", "驾驶证", "行驶证", "社保号", "学籍",
    "家庭住址", "住址", "现住址", "户籍地", "籍贯",
    "手机号", "电话号码", "联系方式", "手机号码",
    "银行卡号", "开户行",
    "快递单", "快递地址", "收货地址",
    "手持身份证",
)

# 明确黑产动作。**不含**泛词（查资料/查信息/个人信息/隐私信息/定位）——
# 那些在「保护个人信息」「我身份证丢了要去查资料」里是正常话。
DOXXING_VERBS = (
    "开盒", "人肉", "查户籍", "查户口", "出户籍", "出身份证",
    "社工库", "撞库", "查全户", "全家户籍", "户籍照",
    "查开房", "查通话", "查流水",
)

# 明确的黑产交易话术。这些是固定搭配，无正常用法。
BLACK_MARKET = (
    "接单查人", "收费开盒", "付费开盒", "有偿查",
    "开盒服务", "户籍服务", "信息查询服务", "查人服务",
    "先查后付", "验货付款",
)

# 社工库广告的强特征词。仅收**无正常语境**的：
# 「社工库」「人肉搜索」「永久防丢链接」不可能出现在正常聊天里。
# 「开户」「人工查询」有歧义（银行开户、客服人工查询），走下面的模式表。
SOCIAL_DB_TERMS = (
    "社工库", "社会工程库", "人肉搜索", "人肉查询", "人肉开盒",
    "查户籍", "查全户", "查全家", "全家户籍", "户籍照",
    "户籍查询", "开房记录", "机主查询", "机主信息",
    "永久防丢", "防丢链接", "定位找人", "代人查人",
    "机器人查询", "快递地址查询", "收货地址查询",
)

# 有歧义但组合后无歧义的写法。
SOCIAL_DB_PATTERNS = (
    # 「开户8888」——数字后缀是黑产暗号；「开户」单用是银行业务
    (re.compile(r"开户\s*[：:]?\s*\d{2,}"), "开户+数字"),
    # 「人工查询」+ 明确隐私对象
    (re.compile(r"人工查询.{0,10}(?:户籍|身份证|住址|开房|通话|机主)"),
     "人工查询+隐私对象"),
    # @某个账号 + 查询类描述（引流）
    (re.compile(r"@[A-Za-z0-9_]{4,}.{0,24}(?:查询|查人|开盒|社工)"),
     "引流号+查询"),
)

# 传播他人的意图
SPREAD_INTENT = (
    "他的身份证", "她的身份证", "他身份证", "她身份证",
    "他家住", "她家住", "他家庭住址", "她家庭住址",
    "曝光他的", "曝光她的", "挂他的", "挂她的",
)

# 「开盒」这类词在否定/疑问/举报语境里是正常讨论。
# 命中这些词就把「开盒」降级。
BENIGN_CONTEXT = (
    "别", "不要", "禁止", "严禁", "违法", "犯法", "举报", "警惕",
    "科普", "是什么", "什么意思", "怎么回事", "为什么",
    "反开盒", "防开盒", "抵制", "注意保护", "小心",
)


# ---------------------------------------------------------------- 判定

class Hit:
    """一次命中的说明。severity: high 才触发处置。"""

    __slots__ = ("kind", "detail", "severity")

    def __init__(self, kind: str, detail: str, severity: str = "high"):
        self.kind = kind
        self.detail = detail
        self.severity = severity

    def __repr__(self) -> str:
        return f"Hit({self.kind}, {self.detail}, {self.severity})"

    def as_dict(self) -> dict:
        return {"kind": self.kind, "detail": self.detail, "severity": self.severity}


def _mask(s: str) -> str:
    """脱敏：保留首尾 3 位，中间打星。日志和告警都不出现完整号码。"""
    s = s.strip()
    if len(s) <= 4:
        return "*" * len(s)
    if len(s) <= 8:
        return s[0] + "*" * (len(s) - 2) + s[-1]
    return s[:3] + "*" * (len(s) - 6) + s[-3:]


def _benign(text_squashed: str) -> bool:
    return any(w in text_squashed for w in BENIGN_CONTEXT)


def redact(text: str) -> str:
    """把文本里的身份证号、手机号、长数字串打码。

    留证（`events.jsonl`）和私聊告警都不该出现完整号码：告警会推到 QQ 私聊，
    留证可能被用户复制出去做反馈。命中项的 `detail` 早就用 `_mask` 处理过，
    但**消息正文和 OCR 原文之前是原样落盘的**——那才是号码真正泄露的地方。

    只处理号码，姓名、地址这类纯文字没法可靠识别，不做猜测性打码。

    Args:
        text: 原文。

    Returns:
        打码后的文本，结构保持不变。
    """
    if not text:
        return ""

    def _id(m: re.Match) -> str:
        s = m.group()
        return _mask(s) if _id18_valid(s) else s

    out = _ID18.sub(_id, text)
    out = _PHONE.sub(lambda m: _mask(m.group()), out)
    out = _BANK.sub(lambda m: _mask(m.group()), out)
    return out


def check_text(
    text: str,
    *,
    id_card: bool = True,
    phone: bool = True,
    bank_card: bool = False,
    express: bool = False,
) -> list[Hit]:
    """检查一段文本，返回命中列表（空列表表示通过）。

    号码类命中 severity=high（有严格结构/校验）；
    词表类命中按语义分档：无歧义黑话 high，需语境的中 medium。
    """
    hits: list[Hit] = []
    if not text:
        return hits

    # 重要：号码匹配用 normalize（保留换行），不用 squash。
    norm = normalize(text)
    # 词表匹配用 squash（去所有空白，抵抗拆字）
    squashed = _squash(norm)

    # ---------- 号码（逐行匹配，防止跨行拼接） ----------
    if id_card:
        for m in _ID18.finditer(norm):
            cand = m.group()
            if _id18_valid(cand):
                hits.append(Hit("id_card", _mask(cand)))
        # 15 位：只有和身份证名词共现才算（否则报名号/订单号全中）
        if any(n in squashed for n in ("身份证", "户籍", "户口")):
            for m in _ID15.finditer(norm):
                hits.append(Hit("id_card_15", _mask(m.group()), "medium"))

    if phone:
        nums = [m.group() for m in _PHONE.finditer(norm)]
        # 整条消息里的一批号码先整体判一次：连号/同首尾批次说明是构造的
        batch_synthetic = _phone_batch_synthetic(nums)
        for num in nums:
            if _is_smsc(num):
                # 公开的运营商短信中心号，不指向个人
                hits.append(Hit("phone_smsc", _mask(num), "medium"))
            elif _is_synthetic_phone(num) or batch_synthetic:
                # 结构上就是构造号，不可能是谁的隐私；留 medium 便于排查
                hits.append(Hit("phone_synthetic", _mask(num), "medium"))
            else:
                # 注意：这里**不读任何文字措辞**。「这是测试号」谁都能写，
                # 按语境放行等于给真开盒留后门。只有号码结构能作为证据。
                hits.append(Hit("phone", _mask(num)))

    if bank_card:
        for m in _BANK.finditer(norm):
            cand = m.group()
            if _id18_valid(cand):
                continue  # 已按身份证计
            hits.append(Hit("bank_card", _mask(cand), "medium"))

    if express:
        for m in _EXPRESS.finditer(norm):
            hits.append(Hit("express", _mask(m.group()), "medium"))

    # ---------- 词表 ----------
    has_social_db = next((w for w in SOCIAL_DB_TERMS if w in squashed), None)
    if has_social_db:
        hits.append(Hit("social_db", has_social_db))  # 无歧义，high

    social_pattern = None
    for pat, label in SOCIAL_DB_PATTERNS:
        if pat.search(squashed):
            social_pattern = label
            break
    if social_pattern:
        hits.append(Hit("social_db_pattern", social_pattern))

    has_market = next((w for w in BLACK_MARKET if w in squashed), None)
    if has_market:
        hits.append(Hit("black_market", has_market))  # 固定搭配，high

    # 「开盒」两个字单独出现**永远不该告警**。
    # 群里聊「某某被开盒了」「这就是开盒」「他网暴开盒别人」全是正常讨论，
    # 甚至是在谴责；判 high 等于把讨论和谴责一起打成违规。
    # 真要抓的是号码、住址、社工库广告——那些命中了自己会 high；「开盒」
    # 和隐私名词共现时也会走下面的 noun+verb 路径。
    # 这里只记一条 medium，默认不触发处置，也不会进监听/告警。
    if "开盒" in squashed and not has_social_db:
        hits.append(Hit("doxxing_word", "开盒（仅记录）", "medium"))

    # 名词 + 黑产动作：需要语境，一律 medium
    has_noun = next((w for w in PRIVACY_NOUNS if w in squashed), None)
    has_verb = next((w for w in DOXXING_VERBS if w in squashed and w != "开盒"), None)
    if has_noun and has_verb:
        hits.append(Hit("noun+verb", f"{has_noun}+{has_verb}", "medium"))

    # 名词 + 传播意图：这个组合恶意明确，但仍给 medium，
    # 因为「他的身份证在我这，我帮他还给他」也可能出现。
    has_spread = next((w for w in SPREAD_INTENT if w in squashed), None)
    if has_noun and has_spread:
        hits.append(Hit("noun+spread", f"{has_noun}+{has_spread}", "medium"))

    return hits


def is_violation(hits: list[Hit], *, allow_medium_only: bool = False) -> bool:
    """判断是否算违规。

    **只有 high 才默认触发处置。** medium 是「可疑但不确凿」，
    默认只记录不处置，避免误杀。
    """
    if not hits:
        return False
    if any(h.severity == "high" for h in hits):
        return True
    return allow_medium_only and bool(hits)
