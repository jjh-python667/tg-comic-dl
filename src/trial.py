from __future__ import annotations

import importlib.util
import io
import math
import os
import shutil
import struct
import subprocess
import tempfile
import time
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .jobs import ConfigStore, JobManager
from .library import ComicLibrary, ComicRecord
from .packager import ComicMetadata, organize_and_package
from .parser import parse_any_link, sanitize_filename
from .proxy_detect import normalize_proxy_url, test_proxy_connectivity
from .shortcut import DEFAULT_SHORTCUT_NAME, get_windows_desktop_dir
from .tdl_engine import TdlError, find_tdl_binary, tdl_login_state
from .telethon_engine import is_telethon_logged_in


TRIAL_TAG = "试用示例"
TRIAL_CHAT = "__trial__"
LIVE_TRIAL_TELEGRAPH_URL = (
    "https://telegra.ph/"
    "%E7%BA%B8%E9%A3%9E%E6%9C%BA%E5%AE%98%E6%96%B9%E7%94%BB%E9%9B%86%E6%BC%94%E7%A4%BA-%E7%AC%AC01%E8%AF%9D-12-18"
)

_TRIAL_COMIC_POST_ID = 900001
_TRIAL_WEBTOON_POST_ID = 900002
_TRIAL_ANIME_POST_ID = 900003
_TRIAL_NOVEL_POST_ID = 900004

_LIVE_TRIAL_HOST = "telegra.ph"
_LIVE_TRIAL_SLUG = urllib.parse.unquote(urllib.parse.urlparse(LIVE_TRIAL_TELEGRAPH_URL).path.strip("/")).lower()

_DIAG_PACKAGES: Tuple[Tuple[str, str, bool], ...] = (
    ("PIL", "Pillow (图像处理)", True),
    ("img2pdf", "img2pdf (无损PDF打包)", False),
    ("pikepdf", "pikepdf (PDF元数据优化)", False),
    ("telethon", "Telethon (直连兜底引擎)", False),
    ("cryptg", "cryptg (C加密下载加速)", False),
)


# ---------------------------------------------------------------------------
# Pure-Python Baseline H.264 (I_PCM) + ISO BMFF MP4 Generator
# ---------------------------------------------------------------------------


class _BitWriter:
    """Big-endian bitstream writer supporting H.264 Exp-Golomb and RBSP alignment."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self._cur = 0
        self._nbits = 0

    def write_bit(self, bit: int) -> None:
        self._cur = (self._cur << 1) | (1 if bit else 0)
        self._nbits += 1
        if self._nbits == 8:
            self.buf.append(self._cur)
            self._cur = 0
            self._nbits = 0

    def write_bits(self, value: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            self.write_bit((value >> shift) & 1)

    def write_ue(self, value: int) -> None:
        code = int(value) + 1
        length = code.bit_length()
        if length > 1:
            self.write_bits(0, length - 1)
        self.write_bits(code, length)

    def write_se(self, value: int) -> None:
        v = int(value)
        if v == 0:
            self.write_ue(0)
        elif v > 0:
            self.write_ue(2 * v - 1)
        else:
            self.write_ue(-2 * v)

    def align_zero(self) -> None:
        if self._nbits:
            self.buf.append(self._cur << (8 - self._nbits))
            self._cur = 0
            self._nbits = 0

    def write_rbsp_trailing_bits(self) -> None:
        self.write_bit(1)
        self.align_zero()


def _rbsp_to_ebsp(rbsp: bytes) -> bytes:
    """Insert H.264 emulation prevention bytes (0x03) for any 0x00 0x00 0x00..0x03 sequence."""
    if b"\x00\x00" not in rbsp:
        return rbsp
    out = bytearray()
    zeros = 0
    for b in rbsp:
        if zeros == 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        if b == 0:
            zeros += 1
        else:
            zeros = 0
    return bytes(out)


def _encode_h264_sps(mb_w: int, mb_h: int) -> bytes:
    """Build a valid Constrained Baseline Profile (profile_idc=66) SPS NAL unit."""
    total_mbs = mb_w * mb_h
    if total_mbs <= 1620:
        level_idc = 30  # Level 3.0
    elif total_mbs <= 3600:
        level_idc = 31  # Level 3.1
    else:
        level_idc = 40  # Level 4.0

    bw = _BitWriter()
    bw.write_bits(66, 8)          # profile_idc = 66 (0x42, Baseline)
    bw.write_bits(0xC0, 8)        # constraint_set0_flag=1, constraint_set1_flag=1 (Constrained Baseline)
    bw.write_bits(level_idc, 8)   # level_idc
    bw.write_ue(0)                # seq_parameter_set_id = 0
    bw.write_ue(0)                # log2_max_frame_num_minus4 = 0 (frame_num is 4 bits)
    bw.write_ue(0)                # pic_order_cnt_type = 0
    bw.write_ue(0)                # log2_max_pic_order_cnt_lsb_minus4 = 0 (poc_lsb is 4 bits)
    bw.write_ue(0)                # max_num_ref_frames = 0 (all-IDR intra stream)
    bw.write_bit(0)               # gaps_in_frame_num_value_allowed_flag = 0
    bw.write_ue(mb_w - 1)         # pic_width_in_mbs_minus1
    bw.write_ue(mb_h - 1)         # pic_height_in_map_units_minus1
    bw.write_bit(1)               # frame_mbs_only_flag = 1 (progressive)
    bw.write_bit(1)               # direct_8x8_inference_flag = 1 (required for Level >= 3.0)
    bw.write_bit(0)               # frame_cropping_flag = 0
    bw.write_bit(0)               # vui_parameters_present_flag = 0
    bw.write_rbsp_trailing_bits()
    return b"\x67" + _rbsp_to_ebsp(bytes(bw.buf))


def _encode_h264_pps() -> bytes:
    """Build a valid Baseline CAVLC PPS NAL unit."""
    bw = _BitWriter()
    bw.write_ue(0)        # pic_parameter_set_id = 0
    bw.write_ue(0)        # seq_parameter_set_id = 0
    bw.write_bit(0)       # entropy_coding_mode_flag = 0 (CAVLC)
    bw.write_bit(0)       # bottom_field_pic_order_in_frame_present_flag = 0
    bw.write_ue(0)        # num_slice_groups_minus1 = 0
    bw.write_ue(0)        # num_ref_idx_l0_default_active_minus1 = 0
    bw.write_ue(0)        # num_ref_idx_l1_default_active_minus1 = 0
    bw.write_bit(0)       # weighted_pred_flag = 0
    bw.write_bits(0, 2)   # weighted_bipred_idc = 0
    bw.write_se(0)        # pic_init_qp_minus26 = 0
    bw.write_se(0)        # pic_init_qs_minus26 = 0
    bw.write_se(0)        # chroma_qp_index_offset = 0
    bw.write_bit(0)       # deblocking_filter_control_present_flag = 0
    bw.write_bit(0)       # constrained_intra_pred_flag = 0
    bw.write_bit(0)       # redundant_pic_cnt_present_flag = 0
    bw.write_rbsp_trailing_bits()
    return b"\x68" + _rbsp_to_ebsp(bytes(bw.buf))


def _encode_h264_idr_ipcm(
    y_plane: bytes,
    u_plane: bytes,
    v_plane: bytes,
    width: int,
    height: int,
    frame_idx: int,
) -> bytes:
    """Encode one progressive YUV420 frame as an H.264 IDR slice using I_PCM macroblocks."""
    mb_w = width // 16
    mb_h = height // 16
    cw = width // 2

    bw = _BitWriter()
    # slice_header()
    bw.write_ue(0)                # first_mb_in_slice = 0
    bw.write_ue(7)                # slice_type = 7 (all-I picture)
    bw.write_ue(0)                # pic_parameter_set_id = 0
    bw.write_bits(0, 4)           # frame_num = 0 (must be 0 for IDR)
    bw.write_ue(frame_idx & 1)    # idr_pic_id alternates 0/1 across consecutive IDRs
    bw.write_bits(0, 4)           # pic_order_cnt_lsb = 0
    bw.write_bit(0)               # no_output_of_prior_pics_flag = 0
    bw.write_bit(0)               # long_term_reference_flag = 0
    bw.write_se(0)                # slice_qp_delta = 0

    # slice_data(): every macroblock uses mb_type = 25 (I_PCM)
    buf = bw.buf
    for my in range(mb_h):
        y_base = my * 16
        c_base = my * 8
        for mx in range(mb_w):
            bw.write_ue(25)       # I_PCM
            bw.align_zero()       # pcm_alignment_zero_bit
            x_base = mx * 16
            for dy in range(16):
                off = (y_base + dy) * width + x_base
                buf.extend(y_plane[off : off + 16])
            cx_base = mx * 8
            for dy in range(8):
                coff = (c_base + dy) * cw + cx_base
                buf.extend(u_plane[coff : coff + 8])
            for dy in range(8):
                coff = (c_base + dy) * cw + cx_base
                buf.extend(v_plane[coff : coff + 8])

    bw.write_rbsp_trailing_bits()
    return b"\x65" + _rbsp_to_ebsp(bytes(buf))


def _rgb_to_yuv_studio(r: float, g: float, b: float) -> Tuple[int, int, int]:
    """Convert 0..255 RGB to studio-range BT.601 Y [16..235], U/V [16..240]."""
    y = int(round(16.0 + 0.257 * r + 0.504 * g + 0.098 * b))
    u = int(round(128.0 - 0.148 * r - 0.291 * g + 0.439 * b))
    v = int(round(128.0 + 0.439 * r - 0.368 * g - 0.071 * b))
    return (
        16 if y < 16 else (235 if y > 235 else y),
        16 if u < 16 else (240 if u > 240 else u),
        16 if v < 16 else (240 if v > 240 else v),
    )


def _render_demo_yuv_frame(
    width: int,
    height: int,
    frame_idx: int,
    num_frames: int,
    seed: int = 0,
) -> Tuple[bytes, bytes, bytes]:
    """Render one colorful animated YUV420 frame using pure Python stdlib."""
    t = frame_idx / float(max(1, num_frames - 1))
    angle = t * 2.0 * math.pi
    cw = width // 2
    ch = height // 2

    # Two distinct vibrant anime-inspired palettes based on seed
    if seed % 2 == 0:
        # Episode 1: Sky Voyage (Azure -> Indigo twilight + warm golden sun)
        top_rgb = (22.0 + 26.0 * math.sin(angle), 96.0 + 38.0 * math.cos(angle * 0.5), 215.0)
        bot_rgb = (245.0, 128.0 + 32.0 * math.sin(angle), 96.0 + 40.0 * math.cos(angle))
        orb_rgb = (255.0, 232.0, 130.0)
        wave_rgb = (42.0, 212.0, 235.0)
        bar_rgb = (255.0, 180.0, 72.0)
    else:
        # Episode 2: Neon Aurora (Deep violet -> Emerald aurora + rose comet)
        top_rgb = (48.0 + 28.0 * math.cos(angle), 24.0 + 20.0 * math.sin(angle), 125.0 + 45.0 * math.sin(angle))
        bot_rgb = (20.0, 178.0 + 36.0 * math.sin(angle), 165.0 + 35.0 * math.cos(angle))
        orb_rgb = (255.0, 110.0, 196.0)
        wave_rgb = (130.0, 250.0, 175.0)
        bar_rgb = (96.0, 218.0, 255.0)

    # Precompute vertical gradient RGB per row
    y_plane = bytearray(width * height)
    u_plane = bytearray(cw * ch)
    v_plane = bytearray(cw * ch)

    orb_cx = width * (0.16 + 0.68 * t)
    orb_cy = height * (0.34 - 0.16 * math.sin(t * math.pi))
    orb_r = max(6.0, min(width, height) * 0.14)
    orb_r2 = orb_r * orb_r
    halo_r2 = (orb_r * 2.1) ** 2

    # Horizontal progress bar across bottom 6 pixels so playback/seeking is unmistakably visible
    prog_h = max(4, height // 16)
    prog_y0 = height - prog_h
    prog_fill_x = max(1, int(round(width * (frame_idx + 1) / float(max(1, num_frames)))))

    # Compute row-level sky colors + wave height profile
    row_bg_yuv: List[Tuple[int, int, int]] = []
    for y in range(height):
        vy = y / float(max(1, height - 1))
        r = top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * vy
        g = top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * vy
        b = top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * vy
        row_bg_yuv.append(_rgb_to_yuv_studio(r, g, b))

    orb_yuv = _rgb_to_yuv_studio(*orb_rgb)
    wave_yuv = _rgb_to_yuv_studio(*wave_rgb)
    bar_fill_yuv = _rgb_to_yuv_studio(*bar_rgb)
    bar_track_yuv = _rgb_to_yuv_studio(28.0, 34.0, 52.0)

    # Scrolling horizon waveform Y threshold per column
    wave_y = [
        int(
            height * 0.68
            + height * 0.08 * math.sin(x * 0.09 + angle * 2.0 + seed * 1.3)
            + height * 0.04 * math.cos(x * 0.17 - angle * 3.0)
        )
        for x in range(width)
    ]

    # Moving translucent ribbon band
    band_center = height * (0.48 + 0.12 * math.sin(angle + 0.7))

    # Fill luma plane row by row
    for y in range(height):
        row_off = y * width
        if y >= prog_y0:
            y_plane[row_off : row_off + prog_fill_x] = bytes([bar_fill_yuv[0]]) * prog_fill_x
            if prog_fill_x < width:
                y_plane[row_off + prog_fill_x : row_off + width] = bytes([bar_track_yuv[0]]) * (width - prog_fill_x)
            continue

        bg_y = row_bg_yuv[y][0]
        # Fast row fill with background luma
        y_plane[row_off : row_off + width] = bytes([bg_y]) * width

        dy = y - orb_cy
        dy2 = dy * dy
        in_band = abs(y - band_center) < 3.5

        for x in range(width):
            if y >= wave_y[x]:
                # Layered parallax shading inside wave silhouette
                shade = ((x + frame_idx * 4) // 12) % 2
                y_plane[row_off + x] = min(235, wave_yuv[0] + (10 if shade else -14))
            else:
                dx = x - orb_cx
                d2 = dx * dx + dy2
                if d2 <= orb_r2:
                    y_plane[row_off + x] = orb_yuv[0]
                elif d2 <= halo_r2:
                    blend = 1.0 - (d2 - orb_r2) / max(1.0, halo_r2 - orb_r2)
                    y_plane[row_off + x] = min(235, int(bg_y + (orb_yuv[0] - bg_y) * 0.45 * blend))
                elif in_band and ((x + frame_idx * 5) % 16) < 10:
                    y_plane[row_off + x] = min(235, bg_y + 28)

    # Fill chroma planes (4:2:0) at half resolution
    for cy in range(ch):
        sy = cy * 2
        coff = cy * cw
        if sy >= prog_y0:
            fill_cx = min(cw, (prog_fill_x + 1) // 2)
            u_plane[coff : coff + fill_cx] = bytes([bar_fill_yuv[1]]) * fill_cx
            v_plane[coff : coff + fill_cx] = bytes([bar_fill_yuv[2]]) * fill_cx
            if fill_cx < cw:
                u_plane[coff + fill_cx : coff + cw] = bytes([bar_track_yuv[1]]) * (cw - fill_cx)
                v_plane[coff + fill_cx : coff + cw] = bytes([bar_track_yuv[2]]) * (cw - fill_cx)
            continue

        bg_u, bg_v = row_bg_yuv[sy][1], row_bg_yuv[sy][2]
        u_plane[coff : coff + cw] = bytes([bg_u]) * cw
        v_plane[coff : coff + cw] = bytes([bg_v]) * cw

        dy = sy - orb_cy
        dy2 = dy * dy
        for cx in range(cw):
            sx = cx * 2
            if sy >= wave_y[sx]:
                u_plane[coff + cx] = wave_yuv[1]
                v_plane[coff + cx] = wave_yuv[2]
            else:
                dx = sx - orb_cx
                d2 = dx * dx + dy2
                if d2 <= orb_r2:
                    u_plane[coff + cx] = orb_yuv[1]
                    v_plane[coff + cx] = orb_yuv[2]
                elif d2 <= halo_r2:
                    blend = 1.0 - (d2 - orb_r2) / max(1.0, halo_r2 - orb_r2)
                    u_plane[coff + cx] = int(bg_u + (orb_yuv[1] - bg_u) * 0.45 * blend)
                    v_plane[coff + cx] = int(bg_v + (orb_yuv[2] - bg_v) * 0.45 * blend)

    return bytes(y_plane), bytes(u_plane), bytes(v_plane)


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def _mp4_fullbox(box_type: bytes, version: int, flags: int, payload: bytes) -> bytes:
    vf = ((version & 0xFF) << 24) | (flags & 0x00FFFFFF)
    return _mp4_box(box_type, struct.pack(">I", vf) + payload)


def _build_mp4_moov(
    *,
    width: int,
    height: int,
    timescale: int,
    sample_delta: int,
    sample_sizes: Sequence[int],
    sps_nal: bytes,
    pps_nal: bytes,
    chunk_offset: int,
) -> bytes:
    num_frames = len(sample_sizes)
    duration = num_frames * sample_delta
    unity_matrix = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)

    # mvhd (version 0)
    mvhd_payload = (
        struct.pack(">IIII", 0, 0, timescale, duration)
        + struct.pack(">IH", 0x00010000, 0x0100)
        + b"\x00" * 10
        + unity_matrix
        + b"\x00" * 24
        + struct.pack(">I", 2)  # next_track_ID
    )
    mvhd = _mp4_fullbox(b"mvhd", 0, 0, mvhd_payload)

    # tkhd (version 0, flags=3: track_enabled | track_in_movie)
    tkhd_payload = (
        struct.pack(">IIIII", 0, 0, 1, 0, duration)
        + b"\x00" * 8
        + struct.pack(">HHHH", 0, 0, 0, 0)
        + unity_matrix
        + struct.pack(">II", width << 16, height << 16)
    )
    tkhd = _mp4_fullbox(b"tkhd", 0, 3, tkhd_payload)

    # mdhd (version 0)
    mdhd_payload = struct.pack(">IIIIHH", 0, 0, timescale, duration, 0x55C4, 0)
    mdhd = _mp4_fullbox(b"mdhd", 0, 0, mdhd_payload)

    # hdlr (vide)
    hdlr_payload = struct.pack(">I4s", 0, b"vide") + b"\x00" * 12 + b"VideoHandler\x00"
    hdlr = _mp4_fullbox(b"hdlr", 0, 0, hdlr_payload)

    # vmhd (version 0, flags=1)
    vmhd = _mp4_fullbox(b"vmhd", 0, 1, struct.pack(">HHHH", 0, 0, 0, 0))

    # dinf -> dref -> url (self-contained)
    url_box = _mp4_fullbox(b"url ", 0, 1, b"")
    dref = _mp4_fullbox(b"dref", 0, 0, struct.pack(">I", 1) + url_box)
    dinf = _mp4_box(b"dinf", dref)

    # avcC (ISO/IEC 14496-15 AVCDecoderConfigurationRecord)
    avcc_payload = (
        bytes([1, sps_nal[1], sps_nal[2], sps_nal[3], 0xFF, 0xE1])
        + struct.pack(">H", len(sps_nal))
        + sps_nal
        + bytes([1])
        + struct.pack(">H", len(pps_nal))
        + pps_nal
    )
    avcc = _mp4_box(b"avcC", avcc_payload)

    # avc1 VisualSampleEntry (78-byte fixed body + avcC child)
    avc1_body = (
        b"\x00" * 6
        + struct.pack(">H", 1)                     # data_reference_index
        + struct.pack(">HH3I", 0, 0, 0, 0, 0)      # pre_defined, reserved, pre_defined[3]
        + struct.pack(">HH", width, height)
        + struct.pack(">II", 0x00480000, 0x00480000)  # 72 dpi
        + struct.pack(">I", 0)                     # reserved
        + struct.pack(">H", 1)                     # frame_count
        + b"\x00" * 32                             # compressorname
        + struct.pack(">Hh", 0x0018, -1)           # depth=24, pre_defined=-1
        + avcc
    )
    avc1 = _mp4_box(b"avc1", avc1_body)
    stsd = _mp4_fullbox(b"stsd", 0, 0, struct.pack(">I", 1) + avc1)

    # stts: constant frame duration
    stts = _mp4_fullbox(b"stts", 0, 0, struct.pack(">III", 1, num_frames, sample_delta))

    # stss: every frame is an IDR sync sample (instant seeking anywhere)
    stss_entries = b"".join(struct.pack(">I", i) for i in range(1, num_frames + 1))
    stss = _mp4_fullbox(b"stss", 0, 0, struct.pack(">I", num_frames) + stss_entries)

    # stsc: 1 chunk containing all frames
    stsc = _mp4_fullbox(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, num_frames, 1))

    # stsz: explicit size per sample
    stsz_entries = b"".join(struct.pack(">I", sz) for sz in sample_sizes)
    stsz = _mp4_fullbox(b"stsz", 0, 0, struct.pack(">II", 0, num_frames) + stsz_entries)

    # stco: offset to first sample inside mdat
    stco = _mp4_fullbox(b"stco", 0, 0, struct.pack(">II", 1, chunk_offset))

    stbl = _mp4_box(b"stbl", stsd + stts + stss + stsc + stsz + stco)
    minf = _mp4_box(b"minf", vmhd + dinf + stbl)
    mdia = _mp4_box(b"mdia", mdhd + hdlr + minf)
    trak = _mp4_box(b"trak", tkhd + mdia)
    return _mp4_box(b"moov", mvhd + trak)


def build_playable_demo_mp4(
    output_path: Path,
    *,
    width: int = 160,
    height: int = 96,
    fps: int = 10,
    duration_sec: float = 3.0,
    seed: int = 0,
) -> Path:
    """Generate a genuine browser-playable ISO BMFF MP4 using pure Python stdlib (Baseline H.264 I_PCM)."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    w = max(16, ((int(width) + 15) // 16) * 16)
    h = max(16, ((int(height) + 15) // 16) * 16)
    eff_fps = max(1, int(fps))
    num_frames = max(1, int(round(eff_fps * max(0.1, float(duration_sec)))))

    mb_w = w // 16
    mb_h = h // 16
    sps_nal = _encode_h264_sps(mb_w, mb_h)
    pps_nal = _encode_h264_pps()

    sample_chunks: List[bytes] = []
    sample_sizes: List[int] = []
    for idx in range(num_frames):
        y_plane, u_plane, v_plane = _render_demo_yuv_frame(w, h, idx, num_frames, seed=seed)
        idr_nal = _encode_h264_idr_ipcm(y_plane, u_plane, v_plane, w, h, idx)
        avcc_sample = struct.pack(">I", len(idr_nal)) + idr_nal
        sample_chunks.append(avcc_sample)
        sample_sizes.append(len(avcc_sample))

    mdat_payload = b"".join(sample_chunks)
    ftyp = _mp4_box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2avc1mp41")

    sample_delta = 1000
    timescale = eff_fps * sample_delta

    # Faststart layout (ftyp -> moov -> mdat): measure moov length first, then finalize exact stco offset
    moov_probe = _build_mp4_moov(
        width=w,
        height=h,
        timescale=timescale,
        sample_delta=sample_delta,
        sample_sizes=sample_sizes,
        sps_nal=sps_nal,
        pps_nal=pps_nal,
        chunk_offset=0,
    )
    first_sample_offset = len(ftyp) + len(moov_probe) + 8
    moov = _build_mp4_moov(
        width=w,
        height=h,
        timescale=timescale,
        sample_delta=sample_delta,
        sample_sizes=sample_sizes,
        sps_nal=sps_nal,
        pps_nal=pps_nal,
        chunk_offset=first_sample_offset,
    )
    mdat = _mp4_box(b"mdat", mdat_payload)

    tmp = out.with_suffix(".mp4.tmp")
    try:
        with tmp.open("wb") as f:
            f.write(ftyp)
            f.write(moov)
            f.write(mdat)
        os.replace(str(tmp), str(out))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return out


# ---------------------------------------------------------------------------
# Artwork & EPUB Helpers for Rich Interactive Trial Works
# ---------------------------------------------------------------------------


def _load_cjk_font(size: int, *, bold: bool = False) -> Any:
    """Load a crisp Windows CJK TrueType font when available, falling back cleanly."""
    from PIL import ImageFont

    windir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates = (
        [windir / "msyhbd.ttc", windir / "simhei.ttf", windir / "msyh.ttc", windir / "simsun.ttc"]
        if bold
        else [windir / "msyh.ttc", windir / "simhei.ttf", windir / "msyhbd.ttc", windir / "simsun.ttc"]
    )
    for font_path in candidates:
        if font_path.is_file():
            try:
                return ImageFont.truetype(str(font_path), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _make_vertical_gradient(
    size: Tuple[int, int],
    top_rgb: Tuple[int, int, int],
    bot_rgb: Tuple[int, int, int],
) -> Any:
    from PIL import Image

    w, h = size
    strip = Image.new("RGB", (1, h))
    px = strip.load()
    assert px is not None
    denom = float(max(1, h - 1))
    for y in range(h):
        t = y / denom
        px[0, y] = (
            int(round(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t)),
            int(round(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t)),
            int(round(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t)),
        )
    return strip.resize((w, h))


def _draw_speech_bubble(
    draw: Any,
    box: Tuple[int, int, int, int],
    text: str,
    font: Any,
    *,
    fill: Tuple[int, int, int] = (255, 255, 255),
    outline: Tuple[int, int, int] = (25, 32, 48),
    text_fill: Tuple[int, int, int] = (22, 28, 42),
    tail_left: bool = True,
) -> None:
    x0, y0, x1, y1 = box
    # Auto-shrink font so dialogue always fits inside the bubble without clipping
    max_w = (x1 - x0) - 36
    max_h = (y1 - y0) - 24
    size = int(getattr(font, "size", 0) or 0)
    if size:
        bold = "bd" in str(getattr(font, "path", "")).lower() or "hei" in str(getattr(font, "path", "")).lower()
        while size > 12:
            try:
                l, t, r, b = draw.multiline_textbbox((0, 0), text, font=font, spacing=6)
            except Exception:
                break
            if (r - l) <= max_w and (b - t) <= max_h:
                break
            size -= 1
            font = _load_cjk_font(size, bold=bold)
    draw.rounded_rectangle([x0, y0, x1, y1], radius=18, fill=fill, outline=outline, width=3)
    tx = x0 + 34 if tail_left else x1 - 34
    tip_x = x0 + 14 if tail_left else x1 - 14
    draw.polygon([(tx - 10, y1 - 2), (tx + 10, y1 - 2), (tip_x, y1 + 18)], fill=fill, outline=outline)
    draw.line([(tx - 8, y1 - 1), (tx + 8, y1 - 1)], fill=fill, width=4)
    draw.multiline_text((x0 + 18, y0 + 14), text, fill=text_fill, font=font, spacing=6)


def _draw_paper_plane(draw: Any, cx: int, cy: int, scale: float, color: Tuple[int, int, int] = (255, 255, 255)) -> None:
    pts = [
        (cx + int(56 * scale), cy - int(28 * scale)),
        (cx - int(54 * scale), cy + int(8 * scale)),
        (cx - int(14 * scale), cy + int(22 * scale)),
        (cx + int(34 * scale), cy + int(42 * scale)),
    ]
    draw.polygon(pts, fill=color, outline=(30, 58, 138))
    fold = [
        (cx + int(56 * scale), cy - int(28 * scale)),
        (cx - int(14 * scale), cy + int(22 * scale)),
        (cx - int(4 * scale), cy + int(44 * scale)),
        (cx + int(10 * scale), cy + int(28 * scale)),
    ]
    draw.polygon(fold, fill=(191, 219, 254), outline=(30, 58, 138))


def _render_doujin_cover(out_path: Path) -> None:
    from PIL import ImageDraw

    w, h = 720, 1020
    img = _make_vertical_gradient((w, h), (37, 99, 235), (251, 146, 60))
    draw = ImageDraw.Draw(img)

    # Sun & soft clouds
    draw.ellipse([440, 110, 620, 290], fill=(254, 240, 138))
    for cx, cy, r in [(140, 260, 58), (210, 250, 74), (290, 270, 56), (480, 420, 66), (560, 410, 80)]:
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255))

    # Decorative outer card frame
    draw.rounded_rectangle([28, 28, w - 28, h - 28], radius=26, outline=(255, 255, 255), width=5)

    # Stylized paper plane emblem
    _draw_paper_plane(draw, w // 2, 430, 2.3)

    # Top badge
    f_badge = _load_cjk_font(26, bold=True)
    draw.rounded_rectangle([54, 58, 330, 110], radius=24, fill=(15, 23, 42))
    draw.text((80, 70), "试用示例 · 同人本", fill=(125, 211, 252), font=f_badge)

    # Title plaque
    draw.rounded_rectangle([54, 670, w - 54, 930], radius=24, fill=(15, 23, 42))
    draw.rounded_rectangle([62, 678, w - 62, 922], radius=20, outline=(56, 189, 248), width=2)
    f_title = _load_cjk_font(64, bold=True)
    f_sub = _load_cjk_font(30, bold=False)
    f_meta = _load_cjk_font(24, bold=False)
    draw.text((96, 706), "晴空物语", fill=(255, 255, 255), font=f_title)
    draw.text((98, 796), "社团：星海社  ·  全彩短篇 6P", fill=(186, 230, 253), font=f_sub)
    draw.text((98, 852), "支持 Web 在线翻页 / CBZ / ComicInfo / PDF", fill=(253, 224, 71), font=f_meta)

    img.save(str(out_path), "JPEG", quality=90)
    img.close()


def _render_doujin_page(out_path: Path, page_num: int) -> None:
    from PIL import Image, ImageDraw

    scenes: List[Tuple[str, Tuple[int, int, int], Tuple[int, int, int], str, str, str]] = [
        (
            "第一幕 · 晨光天台",
            (56, 189, 248),
            (224, 242, 254),
            "“早安！今天天台的风\n正好适合放飞纸飞机呢。”",
            "“把这一话的草稿折进去，\n说不定能飞过整片海！”",
            "清晨七点，海风吹过白色的栏杆。",
        ),
        (
            "第二幕 · 社团教室",
            (129, 140, 248),
            (238, 242, 255),
            "“星海社的新刊封面终于上色完了，\n快来看看配色怎么样！”",
            "“哇，天空的渐变好通透，\n印成画册一定很惊艳！”",
            "画桌上摆满了水彩颜料与分镜稿。",
        ),
        (
            "第三幕 · 午后微风",
            (52, 211, 153),
            (236, 253, 245),
            "“顺路去买两瓶弹珠汽水吧，\n阳光刚好照到走廊尽头。”",
            "“好主意，回来的路上\n正好顺手整理书架！”",
            "树影在木地板上轻轻晃动。",
        ),
        (
            "第四幕 · 纸飞机启航",
            (244, 114, 182),
            (253, 242, 248),
            "“准备好了吗？三、二、一——\n朝着云海飞出去吧！”",
            "“它乘着上升气流越飞越高，\n简直像在画里滑翔！”",
            "白色机翼划过澄澈的晴空。",
        ),
        (
            "第五幕 · 橙色黄昏",
            (251, 146, 60),
            (255, 247, 237),
            "“夕阳把海面染成了橘子汽水的颜色，\n真想把这一刻永远保存下来。”",
            "“放心，打包成 CBZ 和 PDF 之后，\n随时都能翻开重温！”",
            "晚霞洒满沿海的铁道护栏。",
        ),
        (
            "终幕 · 星光约定",
            (99, 102, 241),
            (30, 41, 59),
            "“第一册《晴空物语》圆满收官，\n下一部作品也要一起画下去！”",
            "“谢谢翻看到最后一页的你——\n欢迎开启你的本地漫画收藏！”",
            "星海社 · 试用示例 完",
        ),
    ]
    title, accent, bg_tint, dlg1, dlg2, caption = scenes[(page_num - 1) % len(scenes)]

    w, h = 760, 1080
    page = Image.new("RGB", (w, h), (248, 250, 252))
    draw = ImageDraw.Draw(page)

    f_hdr = _load_cjk_font(28, bold=True)
    f_dlg = _load_cjk_font(24, bold=False)
    f_cap = _load_cjk_font(22, bold=True)
    f_num = _load_cjk_font(22, bold=True)

    # Top header strip
    draw.rectangle([0, 0, w, 64], fill=(15, 23, 42))
    draw.text((28, 16), f"晴空物语  |  {title}", fill=(248, 250, 252), font=f_hdr)
    draw.text((w - 110, 18), f"P.{page_num:02d}/06", fill=(125, 211, 252), font=f_num)

    # Panel 1 (Wide Hero Panel)
    p1 = (32, 86, w - 32, 466)
    p1_grad = _make_vertical_gradient((p1[2] - p1[0], p1[3] - p1[1]), accent, bg_tint)
    page.paste(p1_grad, (p1[0], p1[1]))
    p1_grad.close()
    draw.rectangle(p1, outline=(15, 23, 42), width=5)

    # Illustrated visual elements inside Panel 1
    sun_x = 130 + (page_num * 82) % 440
    draw.ellipse([sun_x, 128, sun_x + 92, 220], fill=(254, 240, 138))
    _draw_paper_plane(draw, 540 if page_num % 2 else 210, 260, 1.35)
    # Stylized horizon hills
    draw.polygon([(34, 464), (240, 355), (490, 415), (w - 34, 340), (w - 34, 464)], fill=(30, 41, 59))
    _draw_speech_bubble(draw, (56, 114, 430, 226), dlg1, f_dlg, tail_left=True)

    # Panel 2 (Bottom-left) & Panel 3 (Bottom-right)
    p2 = (32, 492, 368, 926)
    p3 = (392, 492, w - 32, 926)

    p2_grad = _make_vertical_gradient((p2[2] - p2[0], p2[3] - p2[1]), bg_tint, accent)
    page.paste(p2_grad, (p2[0], p2[1]))
    p2_grad.close()
    draw.rectangle(p2, outline=(15, 23, 42), width=5)
    # Geometric speed lines / stars
    for i in range(6):
        sx = p2[0] + 45 + i * 48
        sy = p2[1] + 54 + (i % 3) * 42
        draw.ellipse([sx, sy, sx + 14, sy + 14], fill=(255, 255, 255))
    draw.ellipse([110, 650, 290, 830], fill=(255, 255, 255), outline=(15, 23, 42), width=4)
    draw.ellipse([155, 705, 175, 725], fill=(15, 23, 42))
    draw.ellipse([225, 705, 245, 725], fill=(15, 23, 42))
    draw.arc([165, 735, 235, 785], start=15, end=165, fill=(15, 23, 42), width=4)

    p3_grad = _make_vertical_gradient((p3[2] - p3[0], p3[3] - p3[1]), (30, 41, 59), accent)
    page.paste(p3_grad, (p3[0], p3[1]))
    p3_grad.close()
    draw.rectangle(p3, outline=(15, 23, 42), width=5)
    for idx in range(7):
        bx = p3[0] + 22 + idx * 44
        bh = 90 + ((idx * 37 + page_num * 23) % 130)
        draw.rectangle([bx, p3[3] - bh, bx + 30, p3[3] - 4], fill=(15, 23, 42))
    _draw_speech_bubble(draw, (414, 524, w - 54, 656), dlg2, f_dlg, tail_left=False)

    # Bottom narration footer box
    draw.rounded_rectangle([32, 950, w - 32, 1044], radius=14, fill=(15, 23, 42))
    draw.text((58, 982), caption, fill=(241, 245, 249), font=f_cap)

    page.save(str(out_path), "JPEG", quality=88)
    page.close()


def _render_webtoon_strip(out_path: Path, strip_num: int) -> None:
    """Render a tall 800x2000 full-color vertical Webtoon strip with 3 stacked frames."""
    from PIL import ImageDraw

    w, h = 800, 2000
    palettes = [
        ((15, 23, 42), (88, 28, 135), (34, 211, 238)),
        ((23, 37, 84), (157, 23, 77), (251, 146, 60)),
        ((17, 24, 39), (6, 95, 70), (56, 189, 248)),
    ]
    top_c, mid_c, neon_c = palettes[(strip_num - 1) % len(palettes)]
    img = _make_vertical_gradient((w, h), top_c, mid_c)
    draw = ImageDraw.Draw(img)

    f_title = _load_cjk_font(44, bold=True)
    f_sub = _load_cjk_font(28, bold=True)
    f_dlg = _load_cjk_font(26, bold=False)

    # Header banner on strip 1; continuation banner on strips 2-3
    draw.rounded_rectangle([36, 36, w - 36, 176], radius=22, fill=(15, 23, 42), outline=neon_c, width=4)
    if strip_num == 1:
        draw.text((66, 56), "霓虹都市夜行 · 第01话", fill=(255, 255, 255), font=f_title)
        draw.text((68, 118), "全彩竖屏条漫试用示例  |  向下滚动沉浸阅读", fill=neon_c, font=f_sub)
    else:
        draw.text((66, 56), f"霓虹都市夜行 · 条漫长图 #{strip_num}", fill=(255, 255, 255), font=f_title)
        draw.text((68, 118), "800×2000 高清竖条分镜 · 丝滑连续下拉", fill=neon_c, font=f_sub)

    frames = [
        (220, 740, f"镜头 {strip_num}-A：霓虹高架桥", "“午夜零点的列车正穿过雨幕，\n城市的信号塔全部亮了起来。”"),
        (800, 1320, f"镜头 {strip_num}-B：赛博站台", "“收到加密坐标了——\n下一站：天空图书馆中转站。”"),
        (1380, 1920, f"镜头 {strip_num}-C：光轨疾驰", "“全彩条漫模式会自动适配屏幕宽度，\n长图阅读零白边、不断裂！”"),
    ]
    for f_idx, (y0, y1, label, dialogue) in enumerate(frames):
        draw.rounded_rectangle([40, y0, w - 40, y1], radius=24, fill=(17, 24, 39), outline=neon_c, width=4)
        # Cyberpunk city skyline silhouette inside each vertical frame
        for b_idx in range(11):
            bx = 58 + b_idx * 62
            bh = 110 + ((b_idx * 53 + strip_num * 41 + f_idx * 29) % 190)
            by = y1 - bh
            draw.rectangle([bx, by, bx + 48, y1 - 6], fill=(30, 41, 59), outline=(51, 65, 85), width=2)
            # Glowing windows
            for wy in range(by + 16, y1 - 24, 28):
                if (bx + wy + f_idx) % 3 != 0:
                    draw.rectangle([bx + 10, wy, bx + 20, wy + 12], fill=neon_c)
                    draw.rectangle([bx + 28, wy, bx + 38, wy + 12], fill=(253, 224, 71))
        # Diagonal light beam
        draw.line([(60, y0 + 180), (w - 60, y0 + 95)], fill=neon_c, width=5)
        draw.rounded_rectangle([64, y0 + 22, 430, y0 + 74], radius=14, fill=(30, 41, 59))
        draw.text((82, y0 + 32), label, fill=neon_c, font=f_sub)
        _draw_speech_bubble(
            draw,
            (84, y0 + 112, w - 84, y0 + 244),
            dialogue,
            f_dlg,
            tail_left=(f_idx % 2 == 0),
        )

    img.save(str(out_path), "JPEG", quality=88)
    img.close()


def _render_anime_cover(out_path: Path) -> None:
    from PIL import ImageDraw

    w, h = 720, 1020
    img = _make_vertical_gradient((w, h), (15, 23, 42), (76, 29, 149))
    draw = ImageDraw.Draw(img)

    # Glowing cosmic clockwork portal rings
    cx, cy = w // 2, 410
    for r, col, wid in [
        (235, (56, 189, 248), 5),
        (195, (192, 132, 252), 4),
        (150, (251, 191, 36), 6),
        (96, (255, 255, 255), 3),
    ]:
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=col, width=wid)

    # Play triangle icon in portal center
    draw.polygon([(cx - 34, cy - 48), (cx - 34, cy + 48), (cx + 54, cy)], fill=(255, 255, 255))

    # Starfield dots
    for i in range(42):
        sx = (i * 97 + 43) % (w - 40) + 20
        sy = (i * 131 + 29) % 640 + 20
        sr = 2 + (i % 4)
        draw.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=(224, 242, 254))

    f_badge = _load_cjk_font(26, bold=True)
    f_title = _load_cjk_font(62, bold=True)
    f_sub = _load_cjk_font(28, bold=False)
    f_meta = _load_cjk_font(24, bold=False)

    draw.rounded_rectangle([48, 52, 326, 104], radius=24, fill=(14, 165, 233))
    draw.text((72, 64), "试用示例 · 动漫番剧", fill=(255, 255, 255), font=f_badge)

    draw.rounded_rectangle([48, 690, w - 48, 956], radius=24, fill=(15, 23, 42), outline=(168, 85, 247), width=3)
    draw.text((86, 720), "时光旅人", fill=(255, 255, 255), font=f_title)
    draw.text((88, 808), "1080P · S01E01 - S01E02（内置双集 MP4）", fill=(196, 181, 253), font=f_sub)
    draw.text((88, 868), "点击卡片直接在线播放，支持拖拽进度条与切集", fill=(125, 211, 252), font=f_meta)

    img.save(str(out_path), "JPEG", quality=90)
    img.close()


def _render_epub_cover_png_bytes() -> bytes:
    from PIL import ImageDraw

    w, h = 560, 800
    img = _make_vertical_gradient((w, h), (15, 23, 42), (30, 64, 175))
    draw = ImageDraw.Draw(img)

    # Ornamental gold book-cover border
    draw.rounded_rectangle([24, 24, w - 24, h - 24], radius=20, outline=(251, 191, 36), width=4)
    draw.rounded_rectangle([38, 38, w - 38, h - 38], radius=14, outline=(147, 197, 253), width=2)

    # Stylized arched library window & glowing lantern
    draw.pieslice([150, 120, 410, 380], start=180, end=360, fill=(30, 58, 138), outline=(251, 191, 36), width=3)
    draw.rectangle([150, 250, 410, 430], fill=(30, 58, 138), outline=(251, 191, 36), width=3)
    draw.ellipse([236, 220, 324, 308], fill=(254, 240, 138))
    draw.rectangle([176, 360, 384, 382], fill=(251, 191, 36))
    draw.rectangle([196, 392, 364, 410], fill=(125, 211, 252))

    f_badge = _load_cjk_font(22, bold=True)
    f_title = _load_cjk_font(54, bold=True)
    f_sub = _load_cjk_font(26, bold=False)

    draw.rounded_rectangle([58, 60, 290, 104], radius=18, fill=(251, 191, 36))
    draw.text((78, 68), "试用示例 · EPUB", fill=(15, 23, 42), font=f_badge)

    draw.text((92, 486), "苍穹图书馆", fill=(255, 255, 255), font=f_title)
    draw.text((96, 568), "精校全本（4章 + 番外TXT）", fill=(253, 224, 71), font=f_sub)
    draw.text((96, 622), "著：青岚", fill=(191, 219, 254), font=f_sub)
    draw.text((96, 686), "支持 EPUB 章节目录 / 护眼阅读", fill=(147, 197, 253), font=f_badge)

    buf = io.BytesIO()
    img.save(buf, "PNG")
    img.close()
    return buf.getvalue()


def _build_demo_epub(epub_path: Path) -> Path:
    """Create a standards-compliant 4-chapter Chinese EPUB3/EPUB2 file with embedded PNG cover art."""
    cover_png = _render_epub_cover_png_bytes()

    chapters: List[Tuple[str, str, List[str]]] = [
        (
            "ch01.xhtml",
            "第一章 浮空书塔的来信",
            [
                "初秋的傍晚，一封用淡蓝色火漆封口的信件，乘着折痕工整的纸飞机飘进了阁楼窗口。",
                "信纸上只写着一行娟秀的墨迹：『当你整理好第一百本藏书，苍穹图书馆的云梯就会在屋顶降落。』",
                "林澈合上手中的笔记本，推开木窗望向云层深处。晚霞之间，一座由无数书脊与铜钟构筑的高塔正缓缓旋转，仿佛在等待新的读者登门。",
                "他把信纸小心夹进随身携带的目录册里，准备踏上这段跨越云海的整理之旅。",
            ],
        ),
        (
            "ch02.xhtml",
            "第二章 纸飞机与星图室",
            [
                "穿过乳白色的云雾走廊，大厅中央悬挂着一盏比房间还巨大的黄铜星象仪，每一道轨道上都停泊着自动归类的卷轴与画册。",
                "守塔少女提着琉璃灯迎上前笑道：『欢迎来到星图室。这里的每一部作品都会自动贴上标签、生成封面缩略图，再也不会在书海里迷路。』",
                "林澈环顾四周：同人本区散发着油墨清香，全彩条漫像瀑布般在玻璃画廊里流转，而深处的放映厅则不断回放着星际番剧的光影。",
                "一切井然有序，让人忍不住想立刻坐下来翻上一整晚。",
            ],
        ),
        (
            "ch03.xhtml",
            "第三章 失落的墨水时钟",
            [
                "午夜钟声敲响前十分钟，东翼档案室的墨水时钟突然停摆。若不能在零点前校准，所有连载章节的排序都会陷入混乱。",
                "林澈沿着旋转楼梯登上钟楼，发现齿轮间卡着一张泛黄的旧书签，上面记录着最早一批读者的批注与章节索引。",
                "他轻手轻脚取出书签，并用目录索引重新对齐了每一卷的序号。清脆的滴答声再次回荡在书塔上空，灯光随之温柔地亮了起来。",
                "原来真正守护图书馆运转的，从来不只是机械齿轮，更是读者对好故事的珍视。",
            ],
        ),
        (
            "ch04.xhtml",
            "第四章 云端藏书馆的黎明",
            [
                "第一缕晨光穿透彩色玻璃窗时，苍穹图书馆迎来了一天中最澄澈的时刻。整整齐齐的书架倒映在镜面地板上，宛如一片静谧的星海。",
                "『试用导览到这里就告一段落啦。』守塔少女递给林澈一枚银色纸飞机徽章，『以后你收集的每一部漫画、番剧与小说，都可以安心交给这里保管。』",
                "林澈收好徽章，点击打开下一页番外 TXT，准备继续他在云端书阁里的阅读时光。",
                "（《苍穹图书馆》精校全本 · 完）",
            ],
        ),
    ]

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )

    manifest_items = [
        '    <item id="cover-image" href="images/cover.png" media-type="image/png" properties="cover-image"/>',
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
    ]
    spine_items: List[str] = []
    nav_links: List[str] = []
    ncx_points: List[str] = []

    for idx, (fname, title, _paras) in enumerate(chapters, start=1):
        cid = f"ch{idx:02d}"
        manifest_items.append(f'    <item id="{cid}" href="{fname}" media-type="application/xhtml+xml"/>')
        spine_items.append(f'    <itemref idref="{cid}"/>')
        nav_links.append(f'      <li><a href="{fname}">{title}</a></li>')
        ncx_points.append(
            f'    <navPoint id="navPoint-{idx}" playOrder="{idx}">\n'
            f"      <navLabel><text>{title}</text></navLabel>\n"
            f'      <content src="{fname}"/>\n'
            "    </navPoint>"
        )

    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="BookId">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        '    <dc:identifier id="BookId">urn:uuid:tg-comic-dl-trial-novel-900004</dc:identifier>\n'
        "    <dc:title>苍穹图书馆 精校全本</dc:title>\n"
        "    <dc:creator>青岚</dc:creator>\n"
        "    <dc:language>zh-CN</dc:language>\n"
        "    <dc:description>纸飞机资源下载器内置 EPUB 交互试用示例，含封面图与四章精校正文。</dc:description>\n"
        '    <meta name="cover" content="cover-image"/>\n'
        "  </metadata>\n"
        "  <manifest>\n"
        + "\n".join(manifest_items)
        + "\n  </manifest>\n"
        '  <spine toc="ncx">\n'
        + "\n".join(spine_items)
        + "\n  </spine>\n"
        "</package>\n"
    )

    nav_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="zh-CN">\n'
        "<head><meta charset=\"utf-8\"/><title>目录</title></head>\n"
        "<body>\n"
        '  <nav epub:type="toc" id="toc">\n'
        "    <h1>目录</h1>\n"
        "    <ol>\n"
        + "\n".join(nav_links)
        + "\n    </ol>\n"
        "  </nav>\n"
        "</body>\n"
        "</html>\n"
    )

    toc_ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        '    <meta name="dtb:uid" content="urn:uuid:tg-comic-dl-trial-novel-900004"/>\n'
        "  </head>\n"
        "  <docTitle><text>苍穹图书馆 精校全本</text></docTitle>\n"
        "  <navMap>\n"
        + "\n".join(ncx_points)
        + "\n  </navMap>\n"
        "</ncx>\n"
    )

    epub_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = epub_path.with_suffix(".epub.tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # Per EPUB spec, mimetype MUST be first and stored uncompressed
            zf.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"))
            zf.writestr("OEBPS/content.opf", content_opf.encode("utf-8"))
            zf.writestr("OEBPS/nav.xhtml", nav_xhtml.encode("utf-8"))
            zf.writestr("OEBPS/toc.ncx", toc_ncx.encode("utf-8"))
            zf.writestr("OEBPS/images/cover.png", cover_png, compress_type=zipfile.ZIP_STORED)
            for fname, title, paras in chapters:
                body = "\n".join(f"  <p>{p}</p>" for p in paras)
                xhtml = (
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE html>\n'
                    '<html xmlns="http://www.w3.org/1999/xhtml" lang="zh-CN">\n'
                    f"<head><meta charset=\"utf-8\"/><title>{title}</title></head>\n"
                    "<body>\n"
                    f"  <h1>{title}</h1>\n"
                    f"{body}\n"
                    "</body>\n"
                    "</html>\n"
                )
                zf.writestr(f"OEBPS/{fname}", xhtml.encode("utf-8"))
        os.replace(str(tmp), str(epub_path))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return epub_path


# ---------------------------------------------------------------------------
# Trial Identification, Counting, Seeding, Live Download, Cleanup
# ---------------------------------------------------------------------------


def _is_live_trial_url(url: str) -> bool:
    """Return True if `url` matches LIVE_TRIAL_TELEGRAPH_URL (percent-encoded or UTF-8 unquoted)."""
    raw = (url or "").strip()
    if not raw:
        return False
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != _LIVE_TRIAL_HOST:
        return False
    slug = urllib.parse.unquote((parsed.path or "").strip("/")).lower()
    return slug == _LIVE_TRIAL_SLUG


def is_trial_record(rec: ComicRecord) -> bool:
    """Return True ONLY for isolated sandbox trial records (chat, tag, or live trial URL)."""
    if (rec.chat or "").strip().lower() == TRIAL_CHAT.lower():
        return True
    if any(t.strip() == TRIAL_TAG for t in (rec.tags or [])):
        return True
    if _is_live_trial_url(rec.source_url):
        return True
    return False


def _record_files_exist(library: ComicLibrary, rec: ComicRecord) -> bool:
    if not library.record_is_local(rec):
        return False
    if rec.folder_path:
        fp = Path(rec.folder_path)
        if fp.is_dir():
            try:
                if any(fp.iterdir()):
                    return True
            except OSError:
                pass
    if rec.cbz_path and Path(rec.cbz_path).is_file():
        return True
    if rec.pdf_path and Path(rec.pdf_path).is_file():
        return True
    return False


def count_trial_items(library: ComicLibrary) -> Dict[str, Any]:
    """Count all isolated trial items currently present in `library`."""
    candidates = library.trial_candidates(TRIAL_CHAT, TRIAL_TAG, _LIVE_TRIAL_HOST)
    trial_recs = [rec for rec in candidates if is_trial_record(rec)]
    return {
        "trial_count": len(trial_recs),
        "trial_ids": [rec.id for rec in trial_recs],
        "trial_bytes": sum(max(0, int(rec.total_bytes or 0)) for rec in trial_recs),
        "live_url": LIVE_TRIAL_TELEGRAPH_URL,
    }


def _seed_comic_work(library: ComicLibrary, *, make_cbz: bool, make_pdf: bool) -> Tuple[ComicRecord, bool]:
    existing = library.find_by_source(TRIAL_CHAT, _TRIAL_COMIC_POST_ID)
    if existing and _record_files_exist(library, existing):
        library.ensure_thumbnail(existing.id)
        refreshed = library.get_comic(existing.id) or existing
        return refreshed, False
    if existing:
        library.delete_comic(existing.id, delete_files=True)

    title = "[试用示例] 星海社 晴空物语"
    tags = ["同人本", "全彩", "校园治愈", TRIAL_TAG]
    target_root = library.library_root / "同人本"

    with tempfile.TemporaryDirectory(prefix="tg_trial_comic_") as tmp:
        tmp_path = Path(tmp)
        cover_dir = tmp_path / "cover"
        pages_dir = tmp_path / "pages"
        cover_dir.mkdir(parents=True, exist_ok=True)
        pages_dir.mkdir(parents=True, exist_ok=True)

        _render_doujin_cover(cover_dir / "100_cover.jpg")
        for idx in range(1, 7):
            _render_doujin_page(pages_dir / f"{100 + idx}_page_{idx:02d}.jpg", idx)

        meta = ComicMetadata(
            title=title,
            series="晴空物语",
            writer="星海社",
            genre="同人本",
            tags=tags,
            summary="纸飞机资源下载器内置交互试用漫画：含 1 张封面 + 6 页故事分镜，支持在线阅读、CBZ(含 ComicInfo.xml) 与 PDF 导出。",
            web=f"https://t.me/{TRIAL_CHAT}/{_TRIAL_COMIC_POST_ID}",
            language_iso="zh",
            publisher="试用体验馆",
            manga="YesAndRightToLeft",
            notes="trial_demo=comic",
        )
        pkg = organize_and_package(
            output_root=target_root,
            title=title,
            post_id=_TRIAL_COMIC_POST_ID,
            comment_raw_dir=pages_dir,
            cover_raw_dir=cover_dir,
            make_cbz=make_cbz,
            make_pdf=make_pdf,
            keep_folder=True,
            metadata=meta,
            dedup_images=True,
            include_comic_info=True,
            validate_images=True,
        )

    rec = library.record_comic(
        title=title,
        category="同人本",
        chat=TRIAL_CHAT,
        post_id=_TRIAL_COMIC_POST_ID,
        source_url=f"https://t.me/{TRIAL_CHAT}/{_TRIAL_COMIC_POST_ID}",
        author="星海社",
        tags=tags,
        channel_name="试用体验馆",
        page_count=pkg.image_count,
        cover_count=pkg.cover_count,
        attachment_count=pkg.attachment_count,
        content_type="comic",
        video_count=0,
        novel_count=0,
        folder_path=pkg.folder_path,
        cbz_path=pkg.cbz_path,
        pdf_path=pkg.pdf_path,
        total_bytes=pkg.total_bytes,
        regenerate_thumb=True,
    )
    return rec, True


def _seed_webtoon_work(library: ComicLibrary, *, make_cbz: bool) -> Tuple[ComicRecord, bool]:
    existing = library.find_by_source(TRIAL_CHAT, _TRIAL_WEBTOON_POST_ID)
    if existing and _record_files_exist(library, existing):
        library.ensure_thumbnail(existing.id)
        refreshed = library.get_comic(existing.id) or existing
        return refreshed, False
    if existing:
        library.delete_comic(existing.id, delete_files=True)

    title = "[试用示例] 霓虹都市夜行 全彩条漫 第01话"
    series_name = "霓虹都市夜行"
    tags = ["全彩条漫", "赛博都市", "竖屏条漫", TRIAL_TAG]
    target_root = library.library_root / "全彩条漫" / series_name

    with tempfile.TemporaryDirectory(prefix="tg_trial_webtoon_") as tmp:
        pages_dir = Path(tmp) / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(1, 4):
            _render_webtoon_strip(pages_dir / f"{200 + idx}_strip_{idx:02d}.jpg", idx)

        meta = ComicMetadata(
            title=title,
            series=series_name,
            writer="夜行工作室",
            genre="全彩条漫",
            tags=tags,
            summary="纸飞机资源下载器内置全彩条漫试用示例：3 张 800×2000 竖屏多格故事长图，支持无缝下拉阅读与自动裁剪封面。",
            web=f"https://t.me/{TRIAL_CHAT}/{_TRIAL_WEBTOON_POST_ID}",
            language_iso="zh",
            number="1",
            publisher="试用体验馆",
            manga="No",
            notes="trial_demo=webtoon",
        )
        pkg = organize_and_package(
            output_root=target_root,
            title=title,
            post_id=_TRIAL_WEBTOON_POST_ID,
            comment_raw_dir=pages_dir,
            cover_raw_dir=None,
            make_cbz=make_cbz,
            make_pdf=False,
            keep_folder=True,
            metadata=meta,
            dedup_images=True,
            include_comic_info=True,
            validate_images=True,
        )

    rec = library.record_comic(
        title=title,
        category="全彩条漫",
        chat=TRIAL_CHAT,
        post_id=_TRIAL_WEBTOON_POST_ID,
        source_url=f"https://t.me/{TRIAL_CHAT}/{_TRIAL_WEBTOON_POST_ID}",
        series_name=series_name,
        author="夜行工作室",
        tags=tags,
        channel_name="试用体验馆",
        page_count=pkg.image_count,
        cover_count=pkg.cover_count,
        attachment_count=pkg.attachment_count,
        content_type="comic",
        video_count=0,
        novel_count=0,
        folder_path=pkg.folder_path,
        cbz_path=pkg.cbz_path,
        pdf_path=pkg.pdf_path,
        total_bytes=pkg.total_bytes,
        regenerate_thumb=True,
    )
    return rec, True


def _seed_anime_work(library: ComicLibrary) -> Tuple[ComicRecord, bool]:
    existing = library.find_by_source(TRIAL_CHAT, _TRIAL_ANIME_POST_ID)
    if existing and _record_files_exist(library, existing):
        library.ensure_thumbnail(existing.id)
        refreshed = library.get_comic(existing.id) or existing
        return refreshed, False
    if existing:
        library.delete_comic(existing.id, delete_files=True)

    title = "[试用示例] 时光旅人 1080P S01E01-E02"
    series_name = "时光旅人"
    tags = ["动漫番剧", "1080P", "双集连播", TRIAL_TAG]
    safe_folder = sanitize_filename(title, fallback="trial_anime")
    anime_dir = library.library_root / "动漫番剧" / series_name / safe_folder
    anime_dir.mkdir(parents=True, exist_ok=True)

    _render_anime_cover(anime_dir / "000_cover.jpg")
    build_playable_demo_mp4(anime_dir / "01_时光旅人_S01E01_1080P.mp4", seed=0)
    build_playable_demo_mp4(anime_dir / "02_时光旅人_S01E02_1080P.mp4", seed=1)

    rec = library.record_comic(
        title=title,
        category="动漫番剧",
        chat=TRIAL_CHAT,
        post_id=_TRIAL_ANIME_POST_ID,
        source_url=f"https://t.me/{TRIAL_CHAT}/{_TRIAL_ANIME_POST_ID}",
        series_name=series_name,
        author="星际动画制作委员会",
        tags=tags,
        channel_name="试用体验馆",
        page_count=0,
        cover_count=1,
        attachment_count=0,
        content_type="anime",
        video_count=2,
        novel_count=0,
        folder_path=anime_dir,
        regenerate_thumb=True,
    )
    return rec, True


def _seed_novel_work(library: ComicLibrary) -> Tuple[ComicRecord, bool]:
    existing = library.find_by_source(TRIAL_CHAT, _TRIAL_NOVEL_POST_ID)
    if existing and _record_files_exist(library, existing):
        library.ensure_thumbnail(existing.id)
        refreshed = library.get_comic(existing.id) or existing
        return refreshed, False
    if existing:
        library.delete_comic(existing.id, delete_files=True)

    title = "[试用示例] 苍穹图书馆 精校全本"
    series_name = "苍穹图书馆"
    tags = ["电子小说", "轻小说", "EPUB精校", TRIAL_TAG]
    safe_folder = sanitize_filename(title, fallback="trial_novel")
    novel_dir = library.library_root / "电子小说" / series_name / safe_folder
    novel_dir.mkdir(parents=True, exist_ok=True)

    # No loose cover image here so library auto-extracts the embedded PNG cover from the .epub!
    _build_demo_epub(novel_dir / "01_苍穹图书馆_精校全本.epub")

    extra_txt = (
        "《苍穹图书馆》番外篇 · 星夜茶话会\n"
        "========================================\n\n"
        "夜色渐深，云端露台摆上了温热的红茶与桂花糕。\n\n"
        "守塔少女合上刚校验完的目录本，轻声说道：\n"
        "「这一篇是专为 TXT 文本阅读器准备的番外章节。你可以自由切换护眼配色、字号大小，\n"
        "也可以随时返回上一份 EPUB 精校全本，通过章节目录自由跳转。」\n\n"
        "远方的星空微微闪烁，纸飞机静静停在窗台边，等待下一趟满载好书的航程。\n\n"
        "—— 纸飞机资源一键下载器 · 电子小说试用示例\n"
    )
    (novel_dir / "02_苍穹图书馆_番外篇.txt").write_text(extra_txt, encoding="utf-8")

    rec = library.record_comic(
        title=title,
        category="电子小说",
        chat=TRIAL_CHAT,
        post_id=_TRIAL_NOVEL_POST_ID,
        source_url=f"https://t.me/{TRIAL_CHAT}/{_TRIAL_NOVEL_POST_ID}",
        series_name=series_name,
        author="青岚",
        tags=tags,
        channel_name="试用体验馆",
        page_count=0,
        cover_count=0,
        attachment_count=0,
        content_type="novel",
        video_count=0,
        novel_count=2,
        folder_path=novel_dir,
        regenerate_thumb=True,
    )
    return rec, True


def seed_trial_library(
    library: ComicLibrary,
    *,
    make_cbz: bool = True,
    make_pdf: bool = True,
) -> Dict[str, Any]:
    """Idempotently populate 4 isolated interactive demo works (comic, webtoon, anime MP4, EPUB+TXT novel)."""
    created = 0
    existing = 0
    comics: List[Dict[str, Any]] = []

    builders = (
        lambda: _seed_comic_work(library, make_cbz=bool(make_cbz), make_pdf=bool(make_pdf)),
        lambda: _seed_webtoon_work(library, make_cbz=bool(make_cbz)),
        lambda: _seed_anime_work(library),
        lambda: _seed_novel_work(library),
    )

    for build_fn in builders:
        rec, was_created = build_fn()
        if was_created:
            created += 1
        else:
            existing += 1
        comics.append(rec.to_dict())

    total_trial = count_trial_items(library)["trial_count"]
    return {
        "ok": True,
        "created": created,
        "existing": existing,
        "total_trial": total_trial,
        "comics": comics,
    }


def start_live_trial_download(
    job_manager: JobManager,
    *,
    mode: str = "full",
    proxy: str = "",
) -> Dict[str, Any]:
    """Enqueue a real zero-login Telegraph trial download (`full` or `quota_demo`)."""
    norm_mode = (mode or "full").strip().lower()
    if norm_mode not in ("full", "quota_demo"):
        raise ValueError(f"不支持的试用下载模式：{mode}（仅支持 full 或 quota_demo）")

    link = parse_any_link(LIVE_TRIAL_TELEGRAPH_URL)
    if link is None:
        raise ValueError("内置试用 Telegraph 链接解析失败")

    norm_proxy = normalize_proxy_url(proxy) if proxy else ""

    if norm_mode == "quota_demo":
        job_manager.reset_session_quota()
        overrides: Dict[str, Any] = {
            "max_download_files": 2,
            "max_download_gb": 0.0,
            "quota_scope": "session",
            "quota_action": "stop_all",
            "make_cbz": True,
            "make_pdf": False,
            "keep_folder": True,
            "force_redownload": True,
        }
        message = "已启动自动停止限额试测（上限 2 张 / 自动停止），下载满 2 张后将自动停机并保留已保存页面。"
    else:
        overrides = {
            "make_cbz": True,
            "make_pdf": True,
            "keep_folder": True,
            "force_redownload": True,
            "max_download_files": 0,
            "max_download_gb": 0.0,
        }
        message = "已启动免登录实网真下载试跑（5 图 Telegraph 画集 + CBZ/ComicInfo/PDF 打包），请查看下载队列进度。"

    if norm_proxy:
        overrides["proxy"] = norm_proxy

    job = job_manager.enqueue(link, overrides=overrides)
    return {
        "ok": True,
        "mode": norm_mode,
        "url": link.canonical_url,
        "job": job.to_dict(),
        "message": message,
    }


def _measure_record_disk_bytes(library: ComicLibrary, rec: ComicRecord) -> int:
    total = max(0, int(rec.total_bytes or 0))
    if total > 0:
        return total
    calc = 0
    if rec.folder_path and Path(rec.folder_path).is_dir():
        for p in Path(rec.folder_path).rglob("*"):
            if p.is_file():
                try:
                    calc += int(p.stat().st_size)
                except OSError:
                    pass
    for single in (rec.cbz_path, rec.pdf_path, rec.thumb_path):
        if single and Path(single).is_file():
            try:
                calc += int(Path(single).stat().st_size)
            except OSError:
                pass
    return calc


def cleanup_trial_items(
    library: ComicLibrary,
    job_manager: Optional[JobManager] = None,
) -> Dict[str, Any]:
    """Safely delete ONLY isolated trial items from `library` without touching any real user downloads."""
    removed_comics = 0
    freed_bytes = 0

    for rec in library.list_comics():
        if not is_trial_record(rec):
            continue
        rec_bytes = _measure_record_disk_bytes(library, rec)
        if library.delete_comic(rec.id, delete_files=True):
            removed_comics += 1
            freed_bytes += rec_bytes

    cache_cleaned = library.cleanup_cache()
    freed_bytes += max(0, int(cache_cleaned.get("freed_bytes") or 0))

    if job_manager is not None:
        job_manager.reset_session_quota()

    return {
        "ok": True,
        "removed_comics": removed_comics,
        "freed_bytes": freed_bytes,
        "cache_cleaned": cache_cleaned,
    }


# ---------------------------------------------------------------------------
# Environment Health Diagnostics
# ---------------------------------------------------------------------------


def _check_proxy(cfg: Dict[str, Any]) -> Dict[str, Any]:
    raw_proxy = str(cfg.get("proxy") or "").strip()
    norm_proxy = normalize_proxy_url(raw_proxy)
    t0 = time.perf_counter()
    ok, msg = test_proxy_connectivity(norm_proxy)
    latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))

    if not norm_proxy:
        return {
            "id": "proxy",
            "label": "网络代理连通性",
            "status": "warn",
            "detail": "未配置代理（直连模式；访问 Telegram/Telegraph 通常建议开启本地代理）",
            "latency_ms": latency_ms,
            "action": "proxy",
        }
    if ok:
        return {
            "id": "proxy",
            "label": "网络代理连通性",
            "status": "ok",
            "detail": f"{msg}（延迟 {latency_ms} ms）",
            "latency_ms": latency_ms,
            "action": None,
        }
    return {
        "id": "proxy",
        "label": "网络代理连通性",
        "status": "error",
        "detail": msg,
        "latency_ms": latency_ms,
        "action": "proxy",
    }


def _check_tdl(project_root: Path) -> Dict[str, Any]:
    t0 = time.perf_counter()
    try:
        tdl_path = find_tdl_binary(project_root)
    except TdlError as exc:
        return {
            "id": "tdl",
            "label": "tdl 下载内核",
            "status": "error",
            "detail": str(exc),
            "latency_ms": max(0, int(round((time.perf_counter() - t0) * 1000))),
            "action": None,
        }

    version_text = ""
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [str(tdl_path), "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=3.0,
            creationflags=creation_flags,
        )
        raw_out = (proc.stdout or proc.stderr or "").strip()
        for line in raw_out.splitlines():
            clean = line.strip()
            if clean:
                version_text = clean[:80]
                if "version" in clean.lower():
                    break
        latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))
        if proc.returncode == 0:
            detail = f"已就绪：{tdl_path.name}" + (f"（{version_text}）" if version_text else "")
            return {
                "id": "tdl",
                "label": "tdl 下载内核",
                "status": "ok",
                "detail": detail,
                "latency_ms": latency_ms,
                "action": None,
            }
        return {
            "id": "tdl",
            "label": "tdl 下载内核",
            "status": "warn",
            "detail": f"检测到 {tdl_path.name}，但版本命令返回异常（exit={proc.returncode}）",
            "latency_ms": latency_ms,
            "action": None,
        }
    except Exception as exc:
        latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))
        return {
            "id": "tdl",
            "label": "tdl 下载内核",
            "status": "warn",
            "detail": f"检测到 {tdl_path.name}，版本探测失败：{exc}",
            "latency_ms": latency_ms,
            "action": None,
        }


def _check_storage(library: ComicLibrary) -> Dict[str, Any]:
    t0 = time.perf_counter()
    root = library.library_root
    if not root.is_dir():
        return {
            "id": "storage",
            "label": "本地媒体库存储",
            "status": "error",
            "detail": f"媒体库目录不存在：{root}",
            "latency_ms": max(0, int(round((time.perf_counter() - t0) * 1000))),
            "action": None,
        }

    # Safe atomic writeability probe using a temporary hidden file that unlinks immediately
    writable = False
    probe_err = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(root),
            prefix=".diag_probe_",
            suffix=".tmp",
            delete=True,
        ) as fp:
            fp.write(b"ok")
            fp.flush()
        writable = True
    except OSError as exc:
        probe_err = str(exc)

    free_gb = 0.0
    total_gb = 0.0
    try:
        usage = shutil.disk_usage(str(root))
        free_gb = usage.free / float(1024 ** 3)
        total_gb = usage.total / float(1024 ** 3)
    except OSError:
        pass

    latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))
    drive_label = root.drive or str(root)

    if not writable:
        return {
            "id": "storage",
            "label": "本地媒体库存储",
            "status": "error",
            "detail": f"目录不可写：{root}（{probe_err}）",
            "latency_ms": latency_ms,
            "action": None,
        }
    if free_gb < 1.0:
        return {
            "id": "storage",
            "label": "本地媒体库存储",
            "status": "warn",
            "detail": f"{drive_label} 盘剩余空间偏低：{free_gb:.2f} GB / {total_gb:.1f} GB（目录：{root}）",
            "latency_ms": latency_ms,
            "action": None,
        }
    return {
        "id": "storage",
        "label": "本地媒体库存储",
        "status": "ok",
        "detail": f"{root} 可读写，{drive_label} 盘可用 {free_gb:.1f} GB / {total_gb:.1f} GB",
        "latency_ms": latency_ms,
        "action": None,
    }


def _check_packages() -> Dict[str, Any]:
    t0 = time.perf_counter()
    installed: List[str] = []
    missing_optional: List[str] = []
    missing_required: List[str] = []

    for mod_name, _label, required in _DIAG_PACKAGES:
        found = importlib.util.find_spec(mod_name) is not None
        if found:
            installed.append(mod_name)
        elif required:
            missing_required.append(mod_name)
        else:
            missing_optional.append(mod_name)

    latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))
    total = len(_DIAG_PACKAGES)

    if missing_required:
        return {
            "id": "packages",
            "label": "加速与打包组件",
            "status": "error",
            "detail": f"缺少核心依赖：{', '.join(missing_required)}（已安装：{', '.join(installed) or '无'}）",
            "latency_ms": latency_ms,
            "action": None,
        }
    if missing_optional:
        return {
            "id": "packages",
            "label": "加速与打包组件",
            "status": "warn",
            "detail": f"已安装 {len(installed)}/{total}（{', '.join(installed)}），可选组件缺失：{', '.join(missing_optional)}",
            "latency_ms": latency_ms,
            "action": None,
        }
    return {
        "id": "packages",
        "label": "加速与打包组件",
        "status": "ok",
        "detail": f"全部 {total}/{total} 就绪（{', '.join(installed)}）",
        "latency_ms": latency_ms,
        "action": None,
    }


def _check_login(project_root: Path, proxy: str) -> Dict[str, Any]:
    t0 = time.perf_counter()
    tdl_state = "unknown"
    try:
        tdl_state = str(tdl_login_state(project_root, proxy) or "unknown")
    except Exception:
        tdl_state = "unknown"

    telethon_ok = False
    try:
        telethon_ok = bool(is_telethon_logged_in(project_root))
    except Exception:
        telethon_ok = False

    latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))

    if tdl_state == "logged_in" and telethon_ok:
        return {
            "id": "login",
            "label": "Telegram 登录状态",
            "status": "ok",
            "detail": "tdl 已登录，检测到 Telethon 本地会话，下载时再验证授权",
            "latency_ms": latency_ms,
            "action": None,
        }
    if tdl_state == "logged_in":
        return {
            "id": "login",
            "label": "Telegram 登录状态",
            "status": "ok",
            "detail": "tdl 主引擎已登录，可正常下载公开与已加入频道",
            "latency_ms": latency_ms,
            "action": None,
        }
    if telethon_ok:
        return {
            "id": "login",
            "label": "Telegram 登录状态",
            "status": "warn",
            "detail": "检测到 Telethon 本地会话，尚未在线验证授权。频道列表仍需要 tdl 登录。",
            "latency_ms": latency_ms,
            "action": None,
        }
    if tdl_state == "checking":
        return {
            "id": "login",
            "label": "Telegram 登录状态",
            "status": "warn",
            "detail": "正在后台校验 tdl 会话状态（免登录仍可使用一键试用与 Telegraph 实网试下）",
            "latency_ms": latency_ms,
            "action": "login",
        }
    return {
        "id": "login",
        "label": "Telegram 登录状态",
        "status": "warn",
        "detail": "尚未登录 Telegram（免登录即可体验全能试用库与 Telegraph 试下；下载 TG 频道请先扫码登录）",
        "latency_ms": latency_ms,
        "action": "login",
    }


def _check_shortcut() -> Dict[str, Any]:
    t0 = time.perf_counter()
    lnk_name = f"{DEFAULT_SHORTCUT_NAME}.lnk"
    try:
        desktop_dir = get_windows_desktop_dir()
        lnk_path = desktop_dir / lnk_name
        exists = lnk_path.is_file()
    except Exception:
        lnk_path = Path(lnk_name)
        exists = False
    latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))

    if exists:
        return {
            "id": "shortcut",
            "label": "Windows 桌面快捷方式",
            "status": "ok",
            "detail": f"桌面快捷方式已就绪：{lnk_path.name}",
            "latency_ms": latency_ms,
            "action": None,
        }
    return {
        "id": "shortcut",
        "label": "Windows 桌面快捷方式",
        "status": "warn",
        "detail": f"桌面尚未找到「{lnk_name}」，可一键创建以便随时双击启动",
        "latency_ms": latency_ms,
        "action": "shortcut",
    }


def run_diagnostics(
    project_root: Path,
    config_store: ConfigStore,
    library: ComicLibrary,
) -> Dict[str, Any]:
    """Run 6 fast, bounded, side-effect-free health checks across the downloader environment."""
    root = Path(project_root).resolve()
    cfg = config_store.get()
    proxy = str(cfg.get("proxy") or "").strip()

    checks: List[Dict[str, Any]] = [
        _check_proxy(cfg),
        _check_tdl(root),
        _check_storage(library),
        _check_packages(),
        _check_login(root, proxy),
        _check_shortcut(),
    ]

    by_id = {c["id"]: c for c in checks}
    err_count = sum(1 for c in checks if c["status"] == "error")
    core_warn_count = sum(
        1 for cid in ("proxy", "tdl", "storage", "packages") if by_id[cid]["status"] == "warn"
    )
    login_ok = by_id["login"]["status"] == "ok"
    shortcut_ok = by_id["shortcut"]["status"] == "ok"

    if err_count > 0:
        overall = "attention"
        summary = f"发现 {err_count} 项环境异常需要处理（离线体验库仍可随时试用）"
    elif not login_ok:
        overall = "needs_login"
        if core_warn_count > 0:
            summary = f"尚未登录 Telegram，且有 {core_warn_count} 项基础配置建议优化（现已支持免登录一键试用）"
        else:
            summary = "核心下载环境已就绪，扫码登录 Telegram 即可下载频道（现已支持免登录一键试用）"
    elif core_warn_count > 0:
        overall = "attention"
        summary = f"已登录 Telegram，但有 {core_warn_count} 项基础环境建议检查"
    else:
        overall = "ready"
        if shortcut_ok:
            summary = "全部 6 项环境体检通过，随时可以高速下载！"
        else:
            summary = "核心下载环境已全部就绪（可选：一键创建桌面快捷方式）"

    return {
        "overall": overall,
        "summary": summary,
        "checks": checks,
    }
