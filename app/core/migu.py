"""咪咕视频 (Migu Video) VIP 直播源引擎：支持「部分采用」精准筛选、实时鉴权取流、防风控缓存及 migu_video 容器联动."""

import json
import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

from app.core.normalizer import ChannelNormalizer, _compact_key
from app.core.parser import make_url_hash, parse_playlist

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

# 咪咕官方直播分类导航入口 vomsID
_MIGU_ENTRY_VOMS_IDS = (
    "e7716fea6aa1483c80cfc10b7795f887",
    "a5f78af9d160418eb679a6dd0429c920",
)

# 内置保底核心央视/卫视咪咕节目 pID 表（当分类导航接口波动时兜底，同时与实时接口自动合并）
BUILTIN_MIGU_CHANNELS: List[Dict[str, str]] = [
    {"name": "CCTV-1综合", "pID": "608807420", "group": "央视"},
    {"name": "CCTV-2财经", "pID": "608807423", "group": "央视"},
    {"name": "CCTV-3综艺", "pID": "624878271", "group": "央视"},
    {"name": "CCTV-4中文国际", "pID": "608807416", "group": "央视"},
    {"name": "CCTV-5体育", "pID": "641886683", "group": "央视"},
    {"name": "CCTV-5+体育赛事", "pID": "641886773", "group": "央视"},
    {"name": "CCTV-6电影", "pID": "624878396", "group": "央视"},
    {"name": "CCTV-7国防军事", "pID": "673168120", "group": "央视"},
    {"name": "CCTV-8电视剧", "pID": "624878356", "group": "央视"},
    {"name": "CCTV-9纪录", "pID": "673168141", "group": "央视"},
    {"name": "CCTV-10科教", "pID": "624878405", "group": "央视"},
    {"name": "CCTV-11戏曲", "pID": "667966638", "group": "央视"},
    {"name": "CCTV-12社会与法", "pID": "673168156", "group": "央视"},
    {"name": "CCTV-13新闻", "pID": "608807427", "group": "央视"},
    {"name": "CCTV-14少儿", "pID": "624878440", "group": "央视"},
    {"name": "CCTV-15音乐", "pID": "673168223", "group": "央视"},
    {"name": "CCTV-16奥林匹克", "pID": "698940119", "group": "央视"},
    {"name": "CCTV-17农业农村", "pID": "673168277", "group": "央视"},
    {"name": "CCTV-4K超高清", "pID": "651632648", "group": "央视"},
    {"name": "CGTN", "pID": "609017205", "group": "央视"},
    {"name": "湖南卫视", "pID": "631780532", "group": "卫视"},
    {"name": "浙江卫视", "pID": "624900737", "group": "卫视"},
    {"name": "江苏卫视", "pID": "623899368", "group": "卫视"},
    {"name": "东方卫视", "pID": "651632639", "group": "卫视"},
    {"name": "北京卫视", "pID": "623899564", "group": "卫视"},
    {"name": "广东卫视", "pID": "608831231", "group": "卫视"},
    {"name": "深圳卫视", "pID": "608917615", "group": "卫视"},
    {"name": "山东卫视", "pID": "624900805", "group": "卫视"},
    {"name": "四川卫视", "pID": "624900786", "group": "卫视"},
    {"name": "湖北卫视", "pID": "624900765", "group": "卫视"},
    {"name": "安徽卫视", "pID": "624900668", "group": "卫视"},
    {"name": "河南卫视", "pID": "624900795", "group": "卫视"},
    {"name": "天津卫视", "pID": "624900816", "group": "卫视"},
    {"name": "重庆卫视", "pID": "624900776", "group": "卫视"},
    {"name": "辽宁卫视", "pID": "624900682", "group": "卫视"},
    {"name": "黑龙江卫视", "pID": "624900718", "group": "卫视"},
    {"name": "东南卫视", "pID": "624900746", "group": "卫视"},
    {"name": "江西卫视", "pID": "624900756", "group": "卫视"},
    {"name": "广西卫视", "pID": "624900838", "group": "卫视"},
]

CCTV_CORE_STD_NAMES: Set[str] = {
    "CCTV-1 综合",
    "CCTV-2 财经",
    "CCTV-3 综艺",
    "CCTV-4 中文国际",
    "CCTV-5 体育",
    "CCTV-5+ 体育赛事",
    "CCTV-6 电影",
    "CCTV-8 电视剧",
    "CCTV-9 纪录",
    "CCTV-13 新闻",
    "CCTV-14 少儿",
    "CCTV-16 奥林匹克",
    "CCTV-4K 超高清",
    "CCTV-8K 超高清",
}

SAT_TOP_STD_NAMES: Set[str] = {
    "湖南卫视",
    "浙江卫视",
    "江苏卫视",
    "东方卫视",
    "北京卫视",
    "广东卫视",
    "深圳卫视",
    "山东卫视",
    "四川卫视",
    "湖北卫视",
    "安徽卫视",
    "河南卫视",
    "辽宁卫视",
}

SPORTS_STD_NAMES: Set[str] = {
    "CCTV-5 体育",
    "CCTV-5+ 体育赛事",
    "CCTV-16 奥林匹克",
    "五星体育",
    "广东体育",
    "劲爆体育",
    "风云足球",
    "央视台球",
    "高尔夫·网球",
}

MOVIES_DOC_STD_NAMES: Set[str] = {
    "CCTV-6 电影",
    "CCTV-8 电视剧",
    "CCTV-9 纪录",
    "CGTN 纪录",
    "CHC 高清电影",
    "CHC 动作电影",
    "CHC 家庭影院",
    "风云剧场",
    "第一剧场",
    "怀旧剧场",
    "欢笑剧场",
    "都市剧场",
    "全纪实",
    "求索纪录",
    "金鹰纪实",
}

RATE_META: Dict[str, Tuple[str, int, int]] = {
    "9": ("4K (3840x2160)", 3840, 2160),
    "7": ("1080P 原画50帧", 1920, 1080),
    "4": ("1080P 蓝光VIP", 1920, 1080),
    "3": ("720P 高清", 1280, 720),
    "2": ("576P 标清", 1024, 576),
}

MIGU_SOURCE_NAME = "咪咕视频 VIP 会员源"
MIGU_INTERNAL_PREFIX = "migu://"


def parse_userinfo_cookie(raw_cookie_or_str: str) -> Tuple[str, str]:
    """支持一键解析完整 Cookie 字符串或 UserInfo 字段 (userId|userToken)."""
    s = (raw_cookie_or_str or "").strip()
    if not s:
        return "", ""
    # 若粘贴了整段 Cookie: a=b; UserInfo=12345|abcdef; c=d
    m = re.search(r"UserInfo=([^;\s]+)", s, re.IGNORECASE)
    if m:
        s = urllib.parse.unquote(m.group(1))
    else:
        s = urllib.parse.unquote(s)
    if "|" in s:
        uid, tk = s.split("|", 1)
        return uid.strip(), tk.strip()
    return "", ""


def compute_dd_calcu(raw_url: str, user_id: str = "") -> str:
    """根据咪咕播放地址中的 puData / timestamp / ProgramID / Channel_ID 计算 ddCalcu 防盗链参数."""
    if not raw_url or "ddCalcu=" in raw_url:
        return raw_url
    parsed = urllib.parse.urlparse(raw_url)
    params = dict(urllib.parse.parse_qsl(parsed.query))
    pu_data = params.get("puData", "")
    if not pu_data:
        return raw_url

    uid = params.get("userid") or user_id or "eeeeeeeee"
    ts = params.get("timestamp") or "tttttttttttttt"
    prog_id = params.get("ProgramID") or "ccccccccc"
    chan_id = params.get("Channel_ID") or "nnnnnnnnnnnnnnnn"

    c1 = uid[2] if len(uid) > 2 else "e"
    c2 = ts[6] if len(ts) > 6 else "t"
    c3 = prog_id[2] if len(prog_id) > 2 else "c"
    c4 = chan_id[-4] if len(chan_id) >= 4 else "n"

    out: List[str] = []
    n = len(pu_data)
    for idx in range(n // 2):
        out.append(pu_data[n - idx - 1])
        out.append(pu_data[idx])
        if idx == 1:
            out.append(c1)
        elif idx == 2:
            out.append(c2)
        elif idx == 3:
            out.append(c3)
        elif idx == 4:
            out.append(c4)
    if n % 2 == 1:
        out.append(pu_data[n // 2])

    dd_val = "".join(out)
    sep = "&" if parsed.query else "?"
    return f"{raw_url}{sep}ddCalcu={dd_val}&sv=10004&ct=www"


def should_adopt_migu_channel(
    std_name: str,
    category: str,
    raw_name: str,
    raw_group: str,
    scopes_csv: str,
    whitelist_raw: str = "",
    blacklist_raw: str = "",
) -> bool:
    """根据用户的「部分采用」配置判断某个咪咕频道是否应纳入聚合池."""
    ck_std = _compact_key(std_name)
    ck_raw = _compact_key(raw_name)

    black_keys = {_compact_key(x) for x in re.split(r"[,，\n]+", blacklist_raw or "") if x.strip()}
    if black_keys and (ck_std in black_keys or ck_raw in black_keys):
        return False

    white_keys = {_compact_key(x) for x in re.split(r"[,，\n]+", whitelist_raw or "") if x.strip()}
    if white_keys:
        for wk in white_keys:
            if wk and (wk == ck_std or wk == ck_raw or wk in ck_std):
                return True

    scopes = {s.strip().lower() for s in (scopes_csv or "").split(",") if s.strip()}
    if "whitelist_only" in scopes:
        return False

    if "cctv_all" in scopes and category == "央视频道":
        return True
    if "cctv_core" in scopes and std_name in CCTV_CORE_STD_NAMES:
        return True
    if "sat_all" in scopes and category == "卫视频道":
        return True
    if "sat_top" in scopes and std_name in SAT_TOP_STD_NAMES:
        return True
    if "sports" in scopes:
        sports_kw = ("体育", "赛事", "足球", "篮球", "英超", "西甲", "意甲", "德甲", "法甲", "欧冠", "中超", "cba", "nba", "网球", "斯诺克", "f1", "ufc", "奥运")
        hay = f"{std_name} {raw_name} {raw_group} {category}".lower()
        if std_name in SPORTS_STD_NAMES or category == "体育赛事" or any(k in hay for k in sports_kw):
            return True
    if "movies_doc" in scopes:
        hay = f"{std_name} {raw_name} {raw_group}".lower()
        if std_name in MOVIES_DOC_STD_NAMES or any(k in hay for k in ("电影", "影视", "剧场", "纪实", "纪录")):
            return True

    return False


class MiguService:
    """管理咪咕频道发现、VIP 实时流解析、防风控节流与短期签名缓存."""

    def __init__(self) -> None:
        self._cache_lock = threading.RLock()
        self._rate_lock = threading.Lock()
        self._last_api_ts: float = 0.0
        # key: (pid, target_rate, user_id) -> {"url": str, "rate_type": str, "desc": str, "exp": float}
        self._playurl_cache: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

    def _http_get_json(self, url: str, headers: Dict[str, str], timeout: float = 8.0) -> Dict[str, Any]:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw)

    def fetch_live_catalog(self, timeout: float = 8.0) -> List[Dict[str, str]]:
        """从咪咕直播分类 API 动态发现频道列表，并与内置核心台保底表去重合并."""
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            "Referer": "https://www.miguvideo.com/",
        }
        discovered: Dict[str, Dict[str, str]] = {}

        # 先尝试拉取分类导航与各分类频道列表
        voms_queue: List[Tuple[str, str]] = []
        for entry_id in _MIGU_ENTRY_VOMS_IDS:
            try:
                data = self._http_get_json(
                    f"https://program-sc.miguvideo.com/live/v2/tv-data/{entry_id}",
                    headers=headers,
                    timeout=timeout,
                )
                body = data.get("body") or {}
                for nav in body.get("liveList") or []:
                    vid = str(nav.get("vomsID") or "").strip()
                    vname = str(nav.get("name") or "电视").strip()
                    if vid and (vid, vname) not in voms_queue:
                        voms_queue.append((vid, vname))
                for ch in body.get("dataList") or []:
                    pid = str(ch.get("pID") or "").strip()
                    cname = str(ch.get("name") or "").strip()
                    logo = str((ch.get("pics") or {}).get("highResolutionH") or "")
                    if pid and cname:
                        discovered[pid] = {"name": cname, "pID": pid, "group": "央视", "logo": logo}
                if voms_queue:
                    break
            except Exception:
                continue

        for vid, vname in voms_queue[:10]:
            try:
                sub = self._http_get_json(
                    f"https://program-sc.miguvideo.com/live/v2/tv-data/{vid}",
                    headers=headers,
                    timeout=timeout,
                )
                for ch in (sub.get("body") or {}).get("dataList") or []:
                    pid = str(ch.get("pID") or "").strip()
                    cname = str(ch.get("name") or "").strip()
                    logo = str((ch.get("pics") or {}).get("highResolutionH") or "")
                    if pid and cname and pid not in discovered:
                        discovered[pid] = {"name": cname, "pID": pid, "group": vname, "logo": logo}
            except Exception:
                continue

        # 合并内置核心央视/卫视 pID 保底表
        for item in BUILTIN_MIGU_CHANNELS:
            pid = item["pID"]
            if pid not in discovered:
                discovered[pid] = {
                    "name": item["name"],
                    "pID": pid,
                    "group": item["group"],
                    "logo": "",
                }

        return list(discovered.values())

    def _build_rate_chain(self, preferred_rate: str, has_vip: bool) -> List[str]:
        pref = str(preferred_rate or "4").strip()
        order = ["9", "7", "4", "3", "2"] if has_vip else ["3", "2"]
        if pref in order:
            idx = order.index(pref)
            return order[idx:]
        return ["4", "3", "2"] if has_vip else ["3", "2"]

    def resolve_play_url(
        self,
        pid: str,
        user_id: str = "",
        user_token: str = "",
        preferred_rate: str = "7",
        bypass_cache: bool = False,
    ) -> Dict[str, Any]:
        """按需实时请求咪咕播放地址并补全 ddCalcu 签名（内置 180 秒缓存与防风控请求间隔保护）."""
        uid = (user_id or "").strip()
        utk = (user_token or "").strip()
        cache_key = (pid, preferred_rate, uid)
        now = time.time()

        if not bypass_cache:
            with self._cache_lock:
                cached = self._playurl_cache.get(cache_key)
                if cached and cached["exp"] > now:
                    return {"ok": True, **cached, "cached": True}

        # 防风控节流锁：两次上游鉴权请求间隔至少 0.35 秒，杜绝并发刷号
        with self._rate_lock:
            elapsed = time.time() - self._last_api_ts
            if elapsed < 0.35:
                time.sleep(0.35 - elapsed)
            self._last_api_ts = time.time()

        has_vip = bool(uid and utk)
        rate_chain = self._build_rate_chain(preferred_rate, has_vip)

        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": "https://www.miguvideo.com/",
            "Origin": "https://www.miguvideo.com",
            "appId": "miguvideo",
            "terminalId": "www",
            "X-UP-CLIENT-CHANNEL-ID": "0132_10010001005",
        }
        if has_vip:
            headers["userId"] = uid
            headers["userToken"] = utk
            headers["UserId"] = uid
            headers["UserToken"] = utk
            headers["Cookie"] = f"UserInfo={uid}|{utk}"

        last_msg = ""
        for rt in rate_chain:
            endpoints = [
                f"https://webapi.miguvideo.com/gateway/playurl/v3/play/playurl?contId={pid}&rateType={rt}&xh265=true&chip=mgwww&startPlay=true",
                f"https://play.miguvideo.com/playurl/v1/play/playurl?contId={pid}&rateType={rt}&xh265=true&startPlay=true",
            ]
            for ep in endpoints:
                try:
                    resp = self._http_get_json(ep, headers=headers, timeout=7.5)
                    body = resp.get("body") or {}
                    url_info = body.get("urlInfo") or {}
                    raw_play_url = str(url_info.get("url") or "").strip()
                    actual_rt = str(url_info.get("rateType") or rt)
                    rate_desc = str(url_info.get("rateDesc") or RATE_META.get(actual_rt, ("高清", 1920, 1080))[0])

                    if not raw_play_url:
                        # 检查 urlInfos 备选列表
                        infos = body.get("urlInfos") or []
                        for inf in reversed(infos):
                            u_cand = str(inf.get("url") or "").strip()
                            if u_cand:
                                raw_play_url = u_cand
                                actual_rt = str(inf.get("rateType") or rt)
                                rate_desc = str(inf.get("rateDesc") or rate_desc)
                                break

                    if raw_play_url:
                        signed_url = compute_dd_calcu(raw_play_url, user_id=uid)
                        entry = {
                            "url": signed_url,
                            "rate_type": actual_rt,
                            "desc": rate_desc,
                            "exp": time.time() + 180.0,
                        }
                        with self._cache_lock:
                            self._playurl_cache[cache_key] = entry
                        return {"ok": True, **entry, "cached": False}

                    msg = str(resp.get("message") or body.get("resultReason") or "")
                    if msg:
                        last_msg = msg
                except Exception as exc:
                    last_msg = str(exc)
                    continue

        return {
            "ok": False,
            "error": last_msg or "未能从咪咕接口获取到有效播放流（请确认处于中国大陆网络且会员 Token 未过期）",
        }

    def verify_vip_credentials(
        self, user_id: str, user_token: str, preferred_rate: str = "7"
    ) -> Dict[str, Any]:
        """使用 CCTV-1 与 CCTV-5 测试用户填写的咪咕永久会员凭证及实际可解锁的最高画质."""
        test_pids = [("CCTV-1 综合", "608807420"), ("CCTV-5 体育", "641886683")]
        for ch_title, pid in test_pids:
            res = self.resolve_play_url(
                pid=pid,
                user_id=user_id,
                user_token=user_token,
                preferred_rate=preferred_rate,
                bypass_cache=True,
            )
            if res.get("ok"):
                return {
                    "ok": True,
                    "channel": ch_title,
                    "rate_type": res["rate_type"],
                    "rate_desc": res["desc"],
                    "sample_url": res["url"][:96] + "...",
                }
        return {
            "ok": False,
            "error": res.get("error", "验证失败"),
        }

    def build_adopted_stream_rows(self, settings: Dict[str, str], source_id: int) -> List[tuple]:
        """根据「部分采用」配置生成待写入 SQLite streams 表的咪咕优选流记录."""
        mode = settings.get("migu_mode", "builtin")
        scopes = settings.get("migu_scopes", "cctv_core,sat_top,sports")
        whitelist = settings.get("migu_channel_whitelist", "")
        blacklist = settings.get("migu_channel_blacklist", "")
        pref_rate = settings.get("migu_rate_type", "7")
        has_vip = bool(settings.get("migu_user_id", "").strip() and settings.get("migu_user_token", "").strip())

        eff_rate = pref_rate if has_vip else "3"
        res_label, width, height = RATE_META.get(eff_rate, ("1080P 蓝光VIP", 1920, 1080))
        codec = "HEVC" if eff_rate in ("9", "7") else "H.264"

        normalizer = ChannelNormalizer(
            logo_template=settings.get("logo_template", ""),
            custom_aliases_raw=settings.get("custom_aliases", ""),
            blacklist_raw=settings.get("blacklist_keywords", ""),
        )

        now = int(time.time())
        rows: List[tuple] = []
        seen_hashes: Set[str] = set()

        if mode == "sidecar":
            sidecar_base = (settings.get("migu_sidecar_url") or "http://127.0.0.1:1234").rstrip("/")
            raw_text = ""
            for path_cand in ("/m3u", "/interface.txt", "/"):
                try:
                    req = urllib.request.Request(
                        f"{sidecar_base}{path_cand}",
                        headers={"User-Agent": "IPTV-Hub/1.0"},
                    )
                    with urllib.request.urlopen(req, timeout=10.0, context=_SSL_CTX) as r:
                        txt = r.read().decode("utf-8", errors="ignore")
                        if "#EXTM3U" in txt or ",http" in txt:
                            raw_text = txt
                            break
                except Exception:
                    continue

            for item in parse_playlist(raw_text):
                std_name, cat, tvg_n, logo_u, rank, _ = normalizer.normalize(
                    raw_name=item["raw_name"],
                    raw_group=item["raw_group"],
                    raw_tvg_name=item["tvg_name"],
                    raw_logo=item["logo_url"],
                )
                if "体育" in item["raw_group"] and rank >= 9000:
                    cat = "体育赛事"
                if not should_adopt_migu_channel(
                    std_name, cat, item["raw_name"], item["raw_group"], scopes, whitelist, blacklist
                ):
                    continue
                uh = item["url_hash"]
                if uh in seen_hashes:
                    continue
                seen_hashes.add(uh)
                rows.append(
                    (
                        source_id,
                        item["raw_name"],
                        item["raw_group"] or "咪咕VIP",
                        std_name,
                        cat,
                        tvg_n,
                        tvg_n,
                        logo_u,
                        item["url"],
                        uh,
                        "ipv4",
                        "hls",
                        "online",
                        25,
                        2600.0,
                        width,
                        height,
                        res_label,
                        codec,
                        "migu-sidecar",
                        135.0,
                        rank,
                        now,
                        now,
                    )
                )
            return rows

        # Builtin 原生引擎：拉取目录并生成动态本地代理流 migu://<pID>
        catalog = self.fetch_live_catalog()
        for ch in catalog:
            raw_name = ch["name"]
            raw_group = ch.get("group", "咪咕")
            pid = ch["pID"]
            std_name, cat, tvg_n, logo_u, rank, _ = normalizer.normalize(
                raw_name=raw_name,
                raw_group=raw_group,
                raw_tvg_name="",
                raw_logo=ch.get("logo", ""),
            )
            if "体育" in raw_group and rank >= 9000:
                cat = "体育赛事"
                rank = 180

            if not should_adopt_migu_channel(
                std_name, cat, raw_name, raw_group, scopes, whitelist, blacklist
            ):
                continue

            internal_url = f"{MIGU_INTERNAL_PREFIX}{pid}"
            uh = make_url_hash(internal_url)
            if uh in seen_hashes:
                continue
            seen_hashes.add(uh)

            rows.append(
                (
                    source_id,
                    f"{raw_name} [咪咕VIP]",
                    raw_group,
                    std_name,
                    cat,
                    tvg_n,
                    tvg_n,
                    logo_u,
                    internal_url,
                    uh,
                    "ipv4",
                    "migu-vip",
                    "online",
                    22,
                    3200.0,
                    width,
                    height,
                    res_label,
                    codec,
                    "migu-vip-lazy",
                    140.0 if has_vip else 105.0,
                    rank,
                    now,
                    now,
                )
            )
        return rows


migu_service = MiguService()
