"""XMLTV EPG 电子节目单下载、解析、标准频道自动对齐与当前节目查询引擎."""

import datetime
import gzip
import io
import re
import ssl
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

from app.config import EPG_CACHE_PATH, OUTPUT_DIR


def _norm_epg_key(name: str) -> str:
    s = (name or "").upper().strip()
    s = re.sub(r"[\s\-_·•()（）\[\]]+", "", s)
    s = re.sub(r"(超高清|高清|标清|HD|FHD|综合|频道)$", "", s)
    return s


def _parse_xmltv_time(ts_str: str) -> Optional[int]:
    """解析 XMLTV 时间格式 如 '20261202080000 +0800' 为 Unix 时间戳."""
    if not ts_str:
        return None
    s = ts_str.strip()
    m = re.match(r"^(\d{14})(?:\s*([+-]\d{4}))?", s)
    if not m:
        return None
    dt_part, tz_part = m.group(1), m.group(2) or "+0800"
    try:
        dt = datetime.datetime.strptime(dt_part, "%Y%m%d%H%M%S")
        sign = 1 if tz_part[0] == "+" else -1
        tz_hours = int(tz_part[1:3])
        tz_mins = int(tz_part[3:5])
        tz = datetime.timezone(datetime.timedelta(minutes=sign * (tz_hours * 60 + tz_mins)))
        return int(dt.replace(tzinfo=tz).timestamp())
    except Exception:
        return None


class EPGManager:
    """管理本地 EPG 缓存与实时「正在播出 / 即将播出」节目检索."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # norm_key -> channel_id
        self._name_to_cid: Dict[str, str] = {}
        # channel_id -> [(start_ts, stop_ts, title, desc)]
        self._programmes: Dict[str, List[Tuple[int, int, str, str]]] = {}
        self.last_updated_at: int = 0
        self.channel_count: int = 0
        self.programme_count: int = 0

        if EPG_CACHE_PATH.exists():
            try:
                self._load_xml_bytes(EPG_CACHE_PATH.read_bytes())
                self.last_updated_at = int(EPG_CACHE_PATH.stat().st_mtime)
            except Exception:
                pass

    def sync_from_urls(self, urls_csv: str, timeout: float = 20.0) -> Dict[str, Any]:
        urls = [u.strip() for u in (urls_csv or "").split(",") if u.strip()]
        if not urls:
            return {"ok": False, "error": "未配置 EPG 地址"}

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        last_err = ""
        for url in urls:
            try:
                req = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (IPTV-Hub/1.0; +https://github.com)",
                        "Accept-Encoding": "gzip, identity",
                    },
                )
                with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                    raw = resp.read()
                    encoding = (resp.headers.get("Content-Encoding") or "").lower()
                    if encoding == "gzip" or url.lower().endswith(".gz") or raw[:2] == b"\x1f\x8b":
                        raw = gzip.decompress(raw)

                if b"<tv" not in raw[:2048]:
                    last_err = f"{url}: 响应不是有效的 XMLTV 格式"
                    continue

                self._load_xml_bytes(raw)
                EPG_CACHE_PATH.write_bytes(raw)
                (OUTPUT_DIR / "epg.xml").write_bytes(raw)
                with gzip.open(OUTPUT_DIR / "epg.xml.gz", "wb") as gz_out:
                    gz_out.write(raw)

                self.last_updated_at = int(time.time())
                return {
                    "ok": True,
                    "source": url,
                    "channels": self.channel_count,
                    "programmes": self.programme_count,
                }
            except Exception as exc:
                last_err = f"{url}: {exc}"

        return {"ok": False, "error": last_err or "EPG 同步失败"}

    def _load_xml_bytes(self, xml_bytes: bytes) -> None:
        name_map: Dict[str, str] = {}
        prog_map: Dict[str, List[Tuple[int, int, str, str]]] = {}
        now_ts = int(time.time())
        # 仅索引前后 36 小时内的节目单，控制内存占用极低
        min_ts = now_ts - 12 * 3600
        max_ts = now_ts + 36 * 3600

        stream = io.BytesIO(xml_bytes)
        ch_cnt = 0
        pr_cnt = 0

        for event, elem in ET.iterparse(stream, events=("end",)):
            tag = elem.tag
            if tag == "channel":
                cid = elem.attrib.get("id", "").strip()
                if cid:
                    ch_cnt += 1
                    name_map[_norm_epg_key(cid)] = cid
                    for dn in elem.findall("display-name"):
                        if dn.text:
                            name_map[_norm_epg_key(dn.text)] = cid
                elem.clear()
            elif tag == "programme":
                cid = elem.attrib.get("channel", "").strip()
                start_ts = _parse_xmltv_time(elem.attrib.get("start", ""))
                stop_ts = _parse_xmltv_time(elem.attrib.get("stop", ""))
                if cid and start_ts and stop_ts and stop_ts >= min_ts and start_ts <= max_ts:
                    title_el = elem.find("title")
                    desc_el = elem.find("desc")
                    title = (title_el.text or "").strip() if title_el is not None else ""
                    desc = (desc_el.text or "").strip() if desc_el is not None else ""
                    if title:
                        prog_map.setdefault(cid, []).append((start_ts, stop_ts, title, desc))
                        pr_cnt += 1
                elem.clear()

        for cid_list in prog_map.values():
            cid_list.sort(key=lambda x: x[0])

        with self._lock:
            self._name_to_cid = name_map
            self._programmes = prog_map
            self.channel_count = ch_cnt
            self.programme_count = pr_cnt

    def get_now_next(self, tvg_name: str, std_name: str = "") -> Dict[str, Any]:
        """查询指定频道正在播出与即将播出的节目信息."""
        now_ts = int(time.time())
        with self._lock:
            if not self._programmes:
                return {}
            cid = None
            for candidate in (tvg_name, std_name, std_name.split(" ")[0] if std_name else ""):
                if not candidate:
                    continue
                nk = _norm_epg_key(candidate)
                if nk in self._name_to_cid:
                    cid = self._name_to_cid[nk]
                    break
            if not cid or cid not in self._programmes:
                return {}

            items = self._programmes[cid]
            now_prog = None
            next_prog = None
            for idx, (st, ed, title, desc) in enumerate(items):
                if st <= now_ts < ed:
                    duration = max(1, ed - st)
                    progress = min(100, max(0, int((now_ts - st) * 100 / duration)))
                    now_prog = {
                        "title": title,
                        "desc": desc,
                        "start": datetime.datetime.fromtimestamp(st).strftime("%H:%M"),
                        "stop": datetime.datetime.fromtimestamp(ed).strftime("%H:%M"),
                        "progress": progress,
                    }
                    if idx + 1 < len(items):
                        nst, ned, ntitle, _ = items[idx + 1]
                        next_prog = {
                            "title": ntitle,
                            "start": datetime.datetime.fromtimestamp(nst).strftime("%H:%M"),
                            "stop": datetime.datetime.fromtimestamp(ned).strftime("%H:%M"),
                        }
                    break
                elif st > now_ts and now_prog is None:
                    next_prog = {
                        "title": title,
                        "start": datetime.datetime.fromtimestamp(st).strftime("%H:%M"),
                        "stop": datetime.datetime.fromtimestamp(ed).strftime("%H:%M"),
                    }
                    break

            res: Dict[str, Any] = {}
            if now_prog:
                res["now"] = now_prog
            if next_prog:
                res["next"] = next_prog
            return res

    def get_schedule(self, tvg_name: str, std_name: str = "") -> List[Dict[str, Any]]:
        """获取某频道当日完整节目时间表."""
        now_ts = int(time.time())
        with self._lock:
            cid = None
            for candidate in (tvg_name, std_name, std_name.split(" ")[0] if std_name else ""):
                if not candidate:
                    continue
                nk = _norm_epg_key(candidate)
                if nk in self._name_to_cid:
                    cid = self._name_to_cid[nk]
                    break
            if not cid or cid not in self._programmes:
                return []
            out = []
            for st, ed, title, desc in self._programmes[cid]:
                if ed < now_ts - 3 * 3600:
                    continue
                out.append(
                    {
                        "title": title,
                        "desc": desc,
                        "start": datetime.datetime.fromtimestamp(st).strftime("%H:%M"),
                        "stop": datetime.datetime.fromtimestamp(ed).strftime("%H:%M"),
                        "is_live": st <= now_ts < ed,
                    }
                )
            return out[:24]


epg_manager = EPGManager()
