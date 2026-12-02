"""频道别名归一化、繁简清洗、分类判定与高清台标对齐引擎."""

import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from app.core.channel_dict import HK_TW_INTL_KEYWORDS, PROVINCE_CITY_KEYWORDS, STANDARD_CHANNELS

# 常见电视频道繁简字符快速映射表
_TRAD_TO_SIMP = str.maketrans(
    "電視衛鳳凰資訊體育財經綜藝劇頻廣東門灣無綫紀實農奧國際電影音樂戲曲兒聞聯華亞歐環視臺粵語書畫數碼導購娛",
    "电视卫凤凰资讯体育财经综艺剧频广东门湾无线纪实农奥国际电影音乐戏曲儿闻联华亚欧环视台粤语书画数码导购娱",
)

# 清洗频道名称中常见的画质/编码/线路噪声词
_NOISE_PATTERNS = [
    re.compile(r"\[[^\]]*\]"),
    re.compile(r"\([^\)]*\)"),
    re.compile(r"（[^）]*）"),
    re.compile(r"【[^】]*】"),
    re.compile(
        r"(?i)(?<![a-z])(fhd|uhd|hd|sd|hevc|h\.?265|h\.?264|avc|50fps|60fps|25fps|1080p|1080i|720p|576p|2160p|ipv6|ipv4|m3u8)(?![a-z0-9])"
    ),
    re.compile(r"(超高清|超清|高清|标清|蓝光|高码|极速|流畅|备用|备线|专线|电信|联通|移动|组播|单播|测试|直连|信号\d*)"),
]

# 精确提取 CCTV 频道号（优先识别 4K/8K/5+，避免 CCTV-1 误配 CCTV-10 或 CCTV4K 误配 CCTV4）
_CCTV_REGEX = re.compile(
    r"(?i)^cctv[-\s_]*(4k|8k|5\+|5plus|1[0-7]|[1-9])(?![0-9kK+])(.*)$"
)
_CETV_REGEX = re.compile(r"(?i)^(?:cetv|中国教育)[-\s_]*([1-4])(?:[^\d]|$)")


def _compact_key(text: str) -> str:
    s = text.translate(_TRAD_TO_SIMP).lower().strip()
    for pat in _NOISE_PATTERNS:
        s = pat.sub("", s)
    s = re.sub(r"[\s\-_·•|/:：,，.]+", "", s)
    return s


class ChannelNormalizer:
    """结合内置词典与用户自定义别名，完成频道标准化、分组与台标绑定."""

    def __init__(
        self,
        logo_template: str = "https://live.fanmingming.cn/tv/{name}.png",
        custom_aliases_raw: str = "",
        blacklist_raw: str = "",
    ) -> None:
        self.logo_template = logo_template.strip() or "https://live.fanmingming.cn/tv/{name}.png"
        self.blacklist: List[str] = [
            w.strip().lower() for w in re.split(r"[,，\n]+", blacklist_raw or "") if w.strip()
        ]

        # 构建索引: compact_alias -> channel_entry
        self._alias_map: Dict[str, Dict] = {}
        self._std_map: Dict[str, Dict] = {}

        for item in STANDARD_CHANNELS:
            self._std_map[item["std_name"]] = item
            keys = {
                _compact_key(item["std_name"]),
                _compact_key(item["tvg_name"]),
            }
            for a in item.get("aliases", []):
                keys.add(_compact_key(a))
            for k in keys:
                if k:
                    self._alias_map[k] = item

        # 加载用户自定义别名: 标准频道名=别名1,别名2
        if custom_aliases_raw:
            for line in custom_aliases_raw.splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                std_target, rhs = line.split("=", 1)
                std_target = std_target.strip()
                target_entry = self._std_map.get(std_target)
                if not target_entry:
                    # 允许用户新增自定义标准频道
                    target_entry = {
                        "std_name": std_target,
                        "tvg_name": re.sub(r"\s+", "", std_target),
                        "category": self._guess_category(std_target, ""),
                        "sort_rank": 500,
                    }
                    self._std_map[std_target] = target_entry
                    self._alias_map[_compact_key(std_target)] = target_entry
                for alias in re.split(r"[,，]+", rhs):
                    ak = _compact_key(alias)
                    if ak:
                        self._alias_map[ak] = target_entry

    def is_blacklisted(self, raw_name: str, raw_group: str = "", url: str = "") -> bool:
        haystack = f"{raw_name} {raw_group} {url}".translate(_TRAD_TO_SIMP).lower()
        return any(kw in haystack for kw in self.blacklist)

    def build_logo_url(self, tvg_name: str, fallback_logo: str = "") -> str:
        if not tvg_name:
            return fallback_logo
        if "{name}" in self.logo_template:
            encoded = quote(tvg_name, safe="+-_")
            return self.logo_template.replace("{name}", encoded)
        return fallback_logo

    def _guess_category(self, clean_name: str, raw_group: str) -> str:
        combined = f"{clean_name} {raw_group}".translate(_TRAD_TO_SIMP).lower()
        if "cctv" in combined or "央视" in combined or "中央" in combined or "cgtn" in combined or "cetv" in combined:
            return "央视频道"
        if "卫视" in clean_name or "卫视" in raw_group:
            if any(k in combined for k in ("凤凰", "星空", "澳亚", "莲花")):
                return "港澳台与国际"
            return "卫视频道"
        if any(k in combined for k in HK_TW_INTL_KEYWORDS) or any(
            g in raw_group for g in ("港澳", "香港", "台湾", "澳门", "国际", "海外")
        ):
            return "港澳台与国际"
        if any(p in clean_name or p in raw_group for p in PROVINCE_CITY_KEYWORDS) or any(
            k in clean_name for k in ("新闻综合", "民生", "公共", "经视", "都市", "科教")
        ):
            return "地方频道"
        if any(k in combined for k in ("剧场", "电影", "纪实", "数字", "chc", "求索", "newtv", "ihot", "咪咕", "轮播")):
            return "数字频道"
        return "其他频道"

    def normalize(
        self,
        raw_name: str,
        raw_group: str = "",
        raw_tvg_name: str = "",
        raw_logo: str = "",
    ) -> Tuple[str, str, str, str, int, bool]:
        """返回 (std_name, category, tvg_name, logo_url, sort_rank, is_standard)."""
        simp_name = (raw_name or "").translate(_TRAD_TO_SIMP).strip()
        simp_tvg = (raw_tvg_name or "").translate(_TRAD_TO_SIMP).strip()

        # 1. 优先处理 CCTV 4K / 8K 特殊标识（防止被画质清洗误删或误判为 CCTV-4/8）
        upper_raw = simp_name.upper()
        if "CCTV" in upper_raw and "4K" in upper_raw and not re.search(r"CCTV[-\s_]*(1[0-7]|[1-9])(?![0-9K])", upper_raw):
            entry = self._std_map["CCTV-4K 超高清"]
            return (
                entry["std_name"],
                entry["category"],
                entry["tvg_name"],
                self.build_logo_url(entry["tvg_name"], raw_logo),
                entry["sort_rank"],
                True,
            )
        if "CCTV" in upper_raw and "8K" in upper_raw and not re.search(r"CCTV[-\s_]*(1[0-7]|[1-9])(?![0-9K])", upper_raw):
            entry = self._std_map["CCTV-8K 超高清"]
            return (
                entry["std_name"],
                entry["category"],
                entry["tvg_name"],
                self.build_logo_url(entry["tvg_name"], raw_logo),
                entry["sort_rank"],
                True,
            )

        # 2. 正则精确识别 CCTV-1 ~ CCTV-17 / CCTV-5+
        for candidate in (simp_tvg, simp_name):
            if not candidate:
                continue
            m = _CCTV_REGEX.match(candidate.strip())
            if m:
                num = m.group(1).upper().replace("PLUS", "+")
                tail = m.group(2) or ""
                if num == "4" and "欧" in tail:
                    target_key = "cctv4欧洲"
                elif num == "4" and "美" in tail:
                    target_key = "cctv4美洲"
                else:
                    target_key = _compact_key(f"cctv{num}")
                entry = self._alias_map.get(target_key)
                if entry:
                    return (
                        entry["std_name"],
                        entry["category"],
                        entry["tvg_name"],
                        self.build_logo_url(entry["tvg_name"], raw_logo),
                        entry["sort_rank"],
                        True,
                    )

            m_cetv = _CETV_REGEX.match(candidate.strip())
            if m_cetv:
                entry = self._alias_map.get(f"cetv{m_cetv.group(1)}")
                if entry:
                    return (
                        entry["std_name"],
                        entry["category"],
                        entry["tvg_name"],
                        self.build_logo_url(entry["tvg_name"], raw_logo),
                        entry["sort_rank"],
                        True,
                    )

        # 3. 紧凑键精确查表
        for candidate in (simp_tvg, simp_name):
            if not candidate:
                continue
            ck = _compact_key(candidate)
            if ck in self._alias_map:
                entry = self._alias_map[ck]
                return (
                    entry["std_name"],
                    entry["category"],
                    entry["tvg_name"],
                    self.build_logo_url(entry["tvg_name"], raw_logo),
                    entry["sort_rank"],
                    True,
                )

        # 4. 子串前缀匹配（例如「湖南卫视高清台」->「湖南卫视」）
        cleaned = simp_name
        for pat in _NOISE_PATTERNS:
            cleaned = pat.sub("", cleaned)
        cleaned = re.sub(r"[\s\-_]+$", "", cleaned).strip()
        ck_clean = _compact_key(cleaned)

        for alias_key, entry in self._alias_map.items():
            if len(alias_key) >= 4 and not alias_key.startswith("cctv"):
                if ck_clean == alias_key or ck_clean.startswith(alias_key):
                    return (
                        entry["std_name"],
                        entry["category"],
                        entry["tvg_name"],
                        self.build_logo_url(entry["tvg_name"], raw_logo),
                        entry["sort_rank"],
                        True,
                    )

        # 5. 非字典频道：清洗展示名称 + 智能归类 + 尝试拼接台标或保留原台标
        display_name = cleaned or simp_name or "未知频道"
        tvg_name = re.sub(r"\s+", "", display_name)
        category = self._guess_category(display_name, raw_group)
        logo = raw_logo or self.build_logo_url(tvg_name, "")
        return (display_name, category, tvg_name, logo, 9000, False)
