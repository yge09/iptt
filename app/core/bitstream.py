"""视频码流头部校验与纯 Python 分辨率/编码解析器 (支持 MPEG-TS, H.264 SPS, H.265 SPS, MPEG-2, FLV, fMP4 及可选 FFprobe)."""

import json
import shutil
import struct
import subprocess
from typing import Dict, Optional, Tuple


class _BitReader:
    """Exp-Golomb 位流读取器，用于解析 H.264 / H.265 SPS."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.byte_len = len(data)
        self.bit_pos = 0

    def read_bit(self) -> int:
        byte_idx = self.bit_pos >> 3
        if byte_idx >= self.byte_len:
            raise EOFError("bitstream exhausted")
        bit_idx = 7 - (self.bit_pos & 7)
        self.bit_pos += 1
        return (self.data[byte_idx] >> bit_idx) & 1

    def read_bits(self, n: int) -> int:
        val = 0
        for _ in range(n):
            val = (val << 1) | self.read_bit()
        return val

    def skip_bits(self, n: int) -> None:
        self.bit_pos += n
        if (self.bit_pos >> 3) > self.byte_len:
            raise EOFError("bitstream exhausted")

    def read_ue(self) -> int:
        zeros = 0
        while self.read_bit() == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("invalid exp-golomb")
        if zeros == 0:
            return 0
        return (1 << zeros) - 1 + self.read_bits(zeros)

    def read_se(self) -> int:
        ue = self.read_ue()
        return ((ue + 1) >> 1) if (ue & 1) else -(ue >> 1)


def _unescape_rbsp(nal_bytes: bytes) -> bytes:
    """移除 H.264/H.265 防竞争字节 (0x00 0x00 0x03 -> 0x00 0x00)."""
    out = bytearray()
    n = len(nal_bytes)
    i = 0
    while i < n:
        if i + 2 < n and nal_bytes[i] == 0 and nal_bytes[i + 1] == 0 and nal_bytes[i + 2] == 3:
            out.append(0)
            out.append(0)
            i += 3
        else:
            out.append(nal_bytes[i])
            i += 1
    return bytes(out)


def parse_h264_sps(rbsp: bytes) -> Optional[Tuple[int, int]]:
    """解析 H.264 (AVC) SPS RBSP (不含首字节 nal_header)，返回 (width, height)."""
    try:
        br = _BitReader(rbsp)
        profile_idc = br.read_bits(8)
        br.skip_bits(16)  # constraint flags + level_idc
        br.read_ue()  # seq_parameter_set_id

        chroma_format_idc = 1
        separate_colour_plane_flag = 0
        if profile_idc in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma_format_idc = br.read_ue()
            if chroma_format_idc == 3:
                separate_colour_plane_flag = br.read_bit()
            br.read_ue()  # bit_depth_luma_minus8
            br.read_ue()  # bit_depth_chroma_minus8
            br.skip_bits(1)  # qpprime_y_zero_transform_bypass_flag
            seq_scaling_matrix_present = br.read_bit()
            if seq_scaling_matrix_present:
                cnt = 12 if chroma_format_idc == 3 else 8
                for idx in range(cnt):
                    if br.read_bit():
                        size = 16 if idx < 6 else 64
                        last_scale = 8
                        next_scale = 8
                        for _ in range(size):
                            if next_scale != 0:
                                delta = br.read_se()
                                next_scale = (last_scale + delta + 256) % 256
                            last_scale = last_scale if next_scale == 0 else next_scale

        br.read_ue()  # log2_max_frame_num_minus4
        poc_type = br.read_ue()
        if poc_type == 0:
            br.read_ue()
        elif poc_type == 1:
            br.skip_bits(1)
            br.read_se()
            br.read_se()
            num_ref = br.read_ue()
            for _ in range(num_ref):
                br.read_se()

        br.read_ue()  # max_num_ref_frames
        br.skip_bits(1)  # gaps_in_frame_num_value_allowed_flag
        pic_width_mbs = br.read_ue() + 1
        pic_height_units = br.read_ue() + 1
        frame_mbs_only = br.read_bit()
        if not frame_mbs_only:
            br.skip_bits(1)
        br.skip_bits(1)  # direct_8x8_inference_flag

        crop_l = crop_r = crop_t = crop_b = 0
        if br.read_bit():
            crop_l = br.read_ue()
            crop_r = br.read_ue()
            crop_t = br.read_ue()
            crop_b = br.read_ue()

        chroma_array_type = 0 if separate_colour_plane_flag else chroma_format_idc
        if chroma_array_type == 0:
            crop_unit_x = 1
            crop_unit_y = 2 - frame_mbs_only
        else:
            sub_wc = 2 if chroma_format_idc in (1, 2) else 1
            sub_hc = 2 if chroma_format_idc == 1 else 1
            crop_unit_x = sub_wc
            crop_unit_y = sub_hc * (2 - frame_mbs_only)

        width = pic_width_mbs * 16 - crop_unit_x * (crop_l + crop_r)
        height = (2 - frame_mbs_only) * pic_height_units * 16 - crop_unit_y * (crop_t + crop_b)
        if 120 <= width <= 8192 and 90 <= height <= 4608:
            return (width, height)
    except Exception:
        return None
    return None


def parse_h265_sps(rbsp: bytes) -> Optional[Tuple[int, int]]:
    """解析 H.265 (HEVC) SPS RBSP (不含前 2 字节 nal_header)，返回 (width, height)."""
    try:
        br = _BitReader(rbsp)
        br.skip_bits(4)  # sps_video_parameter_set_id
        max_sub_layers_minus1 = br.read_bits(3)
        br.skip_bits(1)  # sps_temporal_id_nesting_flag

        # profile_tier_level(1, max_sub_layers_minus1)
        br.skip_bits(96)  # general profile/tier/flags/constraint/level (12 bytes)
        sub_prof_present = []
        sub_lvl_present = []
        for _ in range(max_sub_layers_minus1):
            sub_prof_present.append(br.read_bit())
            sub_lvl_present.append(br.read_bit())
        if max_sub_layers_minus1 > 0:
            for _ in range(max_sub_layers_minus1, 8):
                br.skip_bits(2)
        for i in range(max_sub_layers_minus1):
            if sub_prof_present[i]:
                br.skip_bits(88)
            if sub_lvl_present[i]:
                br.skip_bits(8)

        br.read_ue()  # sps_seq_parameter_set_id
        chroma_format_idc = br.read_ue()
        if chroma_format_idc == 3:
            br.skip_bits(1)
        width = br.read_ue()
        height = br.read_ue()
        if br.read_bit():  # conformance_window_flag
            c_left = br.read_ue()
            c_right = br.read_ue()
            c_top = br.read_ue()
            c_bottom = br.read_ue()
            sub_wc = 2 if chroma_format_idc in (1, 2) else 1
            sub_hc = 2 if chroma_format_idc == 1 else 1
            width -= sub_wc * (c_left + c_right)
            height -= sub_hc * (c_top + c_bottom)
        if 120 <= width <= 8192 and 90 <= height <= 4608:
            return (width, height)
    except Exception:
        return None
    return None


def _extract_es_from_mpegts(data: bytes) -> bytes:
    """从 MPEG-TS 188 字节包流中重组视频基本流 (Elementary Stream)."""
    # 寻找第一个同步点 0x47
    n = len(data)
    sync_offset = -1
    for i in range(min(n - 376, 564)):
        if data[i] == 0x47 and data[i + 188] == 0x47:
            sync_offset = i
            break
    if sync_offset < 0:
        return data

    pids: Dict[int, bytearray] = {}
    pos = sync_offset
    while pos + 188 <= n:
        if data[pos] != 0x47:
            # 尝试重新对齐同步字节
            nxt = data.find(b"\x47", pos + 1)
            if nxt < 0 or nxt + 188 > n:
                break
            pos = nxt
            continue

        b1 = data[pos + 1]
        b2 = data[pos + 2]
        b3 = data[pos + 3]
        pusi = (b1 >> 6) & 1
        pid = ((b1 & 0x1F) << 8) | b2
        afc = (b3 >> 4) & 0x03

        if pid not in (0, 1, 17, 0x1FFF) and (afc & 0x01):
            pay_start = pos + 4
            if afc == 3:
                adapt_len = data[pos + 4]
                pay_start = pos + 5 + adapt_len
            if pay_start < pos + 188:
                payload = data[pay_start : pos + 188]
                if pusi and len(payload) > 9 and payload[0:3] == b"\x00\x00\x01":
                    stream_id = payload[3]
                    # 仅收集视频 PES 流 (0xE0 ~ 0xEF)
                    if 0xE0 <= stream_id <= 0xEF:
                        pes_hdr_len = payload[8]
                        es_start = 9 + pes_hdr_len
                        if es_start < len(payload):
                            pids.setdefault(pid, bytearray()).extend(payload[es_start:])
                elif pid in pids:
                    pids[pid].extend(payload)
        pos += 188

    if not pids:
        return data
    # 取字节量最大的视频 PID
    best_es = max(pids.values(), key=len)
    return bytes(best_es)


def _scan_annexb_nals(es: bytes) -> Optional[Dict[str, object]]:
    """扫描 Annex-B 起始码提取 H.264 / H.265 / MPEG-2 分辨率与编码."""
    i = 0
    n = len(es)
    starts = []
    while i < n - 4:
        idx = es.find(b"\x00\x00\x01", i)
        if idx < 0:
            break
        starts.append(idx + 3)
        i = idx + 3
        if len(starts) > 400:
            break

    for k, st in enumerate(starts):
        ed = (starts[k + 1] - 3) if (k + 1 < len(starts)) else min(n, st + 256)
        if ed > st and es[ed - 1] == 0:
            ed -= 1
        nal = es[st:ed]
        if len(nal) < 4:
            continue

        b0 = nal[0]
        # MPEG-2 Sequence Header (0x00 0x00 0x01 0xB3)
        if b0 == 0xB3 and len(nal) >= 5:
            w = (nal[1] << 4) | (nal[2] >> 4)
            h = ((nal[2] & 0x0F) << 8) | nal[3]
            if 160 <= w <= 4096 and 120 <= h <= 2304:
                return {"width": w, "height": h, "codec": "MPEG2"}

        # H.264 SPS: forbidden_zero_bit == 0 and nal_unit_type == 7
        if (b0 & 0x80) == 0 and (b0 & 0x1F) == 7:
            rbsp = _unescape_rbsp(nal[1:160])
            dims = parse_h264_sps(rbsp)
            if dims:
                return {"width": dims[0], "height": dims[1], "codec": "H.264"}

        # H.265 SPS: forbidden_zero_bit == 0 and nal_unit_type == 33
        if (b0 & 0x80) == 0 and ((b0 >> 1) & 0x3F) == 33 and len(nal) > 15:
            rbsp = _unescape_rbsp(nal[2:180])
            dims = parse_h265_sps(rbsp)
            if dims:
                return {"width": dims[0], "height": dims[1], "codec": "HEVC"}

    return None


def _scan_mp4_boxes(data: bytes) -> Optional[Dict[str, object]]:
    """扫描 fMP4 / MP4 初始化分片中的 avcC / hvcC / tkhd 盒提取分辨率."""
    # 查找 avcC (H.264)
    idx = data.find(b"avcC")
    if 0 <= idx and idx + 16 < len(data):
        num_sps = data[idx + 9] & 0x1F
        if num_sps >= 1 and idx + 12 < len(data):
            sps_len = struct.unpack(">H", data[idx + 10 : idx + 12])[0]
            sps_nal = data[idx + 12 : idx + 12 + sps_len]
            if len(sps_nal) > 3:
                dims = parse_h264_sps(_unescape_rbsp(sps_nal[1:]))
                if dims:
                    return {"width": dims[0], "height": dims[1], "codec": "H.264"}

    # 查找 hvcC (HEVC)
    idx_h = data.find(b"hvcC")
    if 0 <= idx_h and idx_h + 28 < len(data):
        pos = idx_h + 26
        num_arrays = data[pos]
        pos += 1
        for _ in range(min(num_arrays, 6)):
            if pos + 3 > len(data):
                break
            nal_type = data[pos] & 0x3F
            num_nalus = struct.unpack(">H", data[pos + 1 : pos + 3])[0]
            pos += 3
            for _ in range(min(num_nalus, 4)):
                if pos + 2 > len(data):
                    break
                nlen = struct.unpack(">H", data[pos : pos + 2])[0]
                pos += 2
                nal_unit = data[pos : pos + nlen]
                pos += nlen
                if nal_type == 33 and len(nal_unit) > 15:
                    dims = parse_h265_sps(_unescape_rbsp(nal_unit[2:]))
                    if dims:
                        return {"width": dims[0], "height": dims[1], "codec": "HEVC"}
    return None


def inspect_media_bytes(data: bytes) -> Dict[str, object]:
    """校验二进制媒体块真伪（防 HTML/JSON 假源），并提取分辨率与编码."""
    if not data or len(data) < 64:
        return {"valid_media": False, "reason": "媒体分片数据为空或过短"}

    head_strip = data[:512].lstrip()
    if head_strip.startswith((b"<!DOCTYPE", b"<html", b"<HTML", b"{", b"<?xml")):
        return {"valid_media": False, "reason": "返回网页或错误 JSON（非视频流）"}

    # 检查是否为 MPEG-TS
    is_ts = False
    for i in range(min(len(data) - 188, 376)):
        if data[i] == 0x47 and data[i + 188] == 0x47:
            is_ts = True
            break

    is_flv = data[:3] == b"FLV"
    is_mp4 = any(tag in data[:128] for tag in (b"ftyp", b"styp", b"moof", b"moov"))
    is_aac_id3 = data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xF0) == 0xF0)

    if not (is_ts or is_flv or is_mp4 or is_aac_id3):
        # 再检查是否包含 Annex-B 起始码
        if b"\x00\x00\x01" not in data[:4096]:
            return {"valid_media": False, "reason": "未知或损坏的媒体数据头"}

    info: Dict[str, object] = {"valid_media": True, "width": 0, "height": 0, "codec": ""}

    if is_ts:
        es = _extract_es_from_mpegts(data)
        res = _scan_annexb_nals(es) or _scan_annexb_nals(data)
        if res:
            info.update(res)
    elif is_mp4:
        res = _scan_mp4_boxes(data)
        if res:
            info.update(res)
    else:
        res = _scan_annexb_nals(data)
        if res:
            info.update(res)

    return info


def ffprobe_stream(url: str, timeout: float = 5.0) -> Optional[Dict[str, object]]:
    """若宿主机/Docker 容器安装了 ffprobe，可作为增强回退检测帧率与特殊编码."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None
    try:
        cmd = [
            ffprobe_bin,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-select_streams",
            "v:0",
            "-rw_timeout",
            str(int(timeout * 1_000_000)),
            url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 1.5)
        if proc.returncode != 0 or not proc.stdout:
            return None
        parsed = json.loads(proc.stdout)
        streams = parsed.get("streams") or []
        if not streams:
            return None
        v0 = streams[0]
        w = int(v0.get("width") or 0)
        h = int(v0.get("height") or 0)
        codec = (v0.get("codec_name") or "").upper()
        if codec == "H264":
            codec = "H.264"
        fps = 0.0
        r_frame = v0.get("r_frame_rate") or ""
        if "/" in r_frame:
            num, den = r_frame.split("/", 1)
            if float(den) > 0:
                fps = round(float(num) / float(den), 2)
        return {"width": w, "height": h, "codec": codec, "fps": fps}
    except Exception:
        return None


def format_resolution_label(width: int, height: int) -> str:
    if height >= 2160 or width >= 3800:
        return f"4K ({width}x{height})" if width else "4K"
    if height >= 1080 or width >= 1900:
        return f"1080P ({width}x{height})" if width else "1080P"
    if height >= 720 or width >= 1260:
        return f"720P ({width}x{height})" if width else "720P"
    if height >= 540:
        return f"576P ({width}x{height})"
    if height > 0 and width > 0:
        return f"{width}x{height}"
    return ""
