from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .packager import (
    ComicMetadata,
    SUPPORTED_IMAGE_EXTS,
    _natural_page_sort_key,
    repackage_folder,
    verify_cbz_archive,
)


def compute_image_dhash(raw_bytes: bytes) -> Optional[int]:
    """Compute a fast 64-bit difference hash (dHash) using Pillow for near-duplicate page matching."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            gray = img.convert("L").resize((9, 8))
            pixels = list(gray.getdata())
        bits = 0
        for row in range(8):
            row_start = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
        return bits
    except Exception:
        return None


def hamming_distance_64(a: int, b: int) -> int:
    return bin((int(a) ^ int(b)) & ((1 << 64) - 1)).count("1")


def _is_safe_zip_member(name: str) -> bool:
    if not name or "\x00" in name:
        return False
    norm = name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return False
    return ".." not in norm.split("/")


def inspect_local_book_pages(source_path: Path) -> Dict[str, Any]:
    """Inspect a dropped local CBZ archive or image folder and compute SHA-256 + dHash for every valid page.

    Rejects zip-slip archive entries and symlink/junction escapes (T17 / T21).
    """
    p = Path(source_path)
    if not p.exists():
        return {"ok": False, "error": f"本地路径不存在：{p}", "pages": []}

    pages: List[Dict[str, Any]] = []
    corrupt_files: List[str] = []
    rejected_unsafe_entries: List[str] = []

    if p.is_file() and p.suffix.lower() == ".cbz":
        try:
            with zipfile.ZipFile(p, "r") as zf:
                safe_names = []
                for n in zf.namelist():
                    if not _is_safe_zip_member(n):
                        rejected_unsafe_entries.append(n)
                        continue
                    if Path(n).suffix.lower() in SUPPORTED_IMAGE_EXTS:
                        safe_names.append(n)
                members = sorted(safe_names, key=lambda n: _natural_page_sort_key(Path(n)))
                for idx, mname in enumerate(members, 1):
                    data = zf.read(mname)
                    if not data:
                        corrupt_files.append(mname)
                        continue
                    dhash = compute_image_dhash(data)
                    if dhash is None:
                        corrupt_files.append(mname)
                        continue
                    pages.append(
                        {
                            "index": idx,
                            "local_index": idx,
                            "name": mname,
                            "size_bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "dhash": dhash,
                            "decodable": True,
                            "corrupt": False,
                            "source_kind": "cbz_member",
                        }
                    )
        except Exception as exc:
            return {"ok": False, "error": f"无法读取旧 CBZ：{exc}", "pages": []}
    elif p.is_dir():
        base_resolved = p.resolve()
        cand_files: List[Path] = []
        for f in p.iterdir():
            if f.is_symlink():
                rejected_unsafe_entries.append(f.name)
                continue
            try:
                rf = f.resolve()
                if not rf.is_relative_to(base_resolved):
                    rejected_unsafe_entries.append(f.name)
                    continue
            except OSError:
                rejected_unsafe_entries.append(f.name)
                continue
            if f.is_file() and f.suffix.lower() in SUPPORTED_IMAGE_EXTS:
                cand_files.append(f)
        files = sorted(cand_files, key=lambda x: _natural_page_sort_key(x, base_dir=p))
        for idx, fp in enumerate(files, 1):
            try:
                data = fp.read_bytes()
            except OSError:
                corrupt_files.append(fp.name)
                continue
            dhash = compute_image_dhash(data)
            if dhash is None:
                corrupt_files.append(fp.name)
                continue
            pages.append(
                {
                    "index": idx,
                    "local_index": idx,
                    "name": fp.name,
                    "path": str(fp),
                    "size_bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "dhash": dhash,
                    "decodable": True,
                    "corrupt": False,
                    "source_kind": "folder_file",
                }
            )
    else:
        return {"ok": False, "error": "仅支持拖入 .cbz 压缩漫画或包含图片的本地文件夹。", "pages": []}

    return {
        "ok": True,
        "source_path": str(p),
        "source_type": "cbz" if p.is_file() else "folder",
        "page_count": len(pages),
        "corrupt_files": corrupt_files,
        "rejected_unsafe_entries": rejected_unsafe_entries,
        "pages": pages,
    }


def match_local_book_against_online_manifest(
    local_pages: Sequence[Dict[str, Any]],
    online_items: Sequence[Dict[str, Any]],
    *,
    dhash_threshold: int = 8,
) -> Dict[str, Any]:
    """
    Workflow #32: Compare local old comic pages against an online post manifest.
    - Exact SHA-256 (or exact filename+size when online hash unavailable) -> `exact_reuse`
    - Visually similar dHash (distance <= threshold) -> `ambiguous_similar` (side-by-side preview required!)
    - Unmatched online items -> `missing_to_download`
    """
    by_sha: Dict[str, Dict[str, Any]] = {}
    by_size_name: Dict[Tuple[str, int], Dict[str, Any]] = {}
    by_name_only: Dict[str, List[Dict[str, Any]]] = {}
    for lp in local_pages:
        if lp.get("corrupt") or not lp.get("decodable", True):
            continue
        if lp.get("sha256"):
            by_sha.setdefault(str(lp["sha256"]), dict(lp))
        lname = Path(str(lp.get("name") or "")).name.lower()
        lsize = int(lp.get("size_bytes") or 0)
        by_size_name.setdefault((lname, lsize), dict(lp))
        if lname:
            by_name_only.setdefault(lname, []).append(dict(lp))

    exact_reuse: List[Dict[str, Any]] = []
    out_of_order: List[Dict[str, Any]] = []
    ambiguous_similar: List[Dict[str, Any]] = []
    missing_to_download: List[Dict[str, Any]] = []

    for slot, oit in enumerate(online_items, 1):
        o_sha = str(oit.get("sha256") or "")
        o_dhash = oit.get("dhash")
        o_name = Path(str(oit.get("filename") or "")).name.lower()
        o_size = int(oit.get("size_bytes") or 0)

        matched = None
        match_basis = ""
        if o_sha and o_sha in by_sha:
            matched = by_sha[o_sha]
            match_basis = "sha256_exact"
        elif not o_sha and o_name and o_size > 0 and (o_name, o_size) in by_size_name:
            matched = by_size_name[(o_name, o_size)]
            match_basis = "name_and_size_exact"

        if matched is not None:
            local_idx = int(matched.get("index") or 0)
            is_reordered = local_idx > 0 and local_idx != slot
            rec = {
                "slot_index": slot,
                "local_index": local_idx,
                "online_item": dict(oit),
                "local_page": matched,
                "match_type": "exact",
                "match_basis": match_basis,
                "out_of_order": is_reordered,
            }
            exact_reuse.append(rec)
            if is_reordered:
                out_of_order.append(
                    {
                        **rec,
                        "note": f"本地第 {local_idx} 页对应线上第 {slot} 页（页序错位，重排即可复用，无需重新下载）。",
                    }
                )
            continue

        # Check perceptual similarity if dHash is available (e.g. translated/revised/recompressed page)
        best_sim = None
        best_dist = 999
        if o_dhash is not None:
            for lp in local_pages:
                if lp.get("dhash") is None or lp.get("corrupt"):
                    continue
                dist = hamming_distance_64(int(o_dhash), int(lp["dhash"]))
                if dist <= dhash_threshold and dist < best_dist:
                    best_dist = dist
                    best_sim = dict(lp)

        if best_sim is not None:
            ambiguous_similar.append(
                {
                    "slot_index": slot,
                    "online_item": dict(oit),
                    "local_page": best_sim,
                    "hamming_distance": best_dist,
                    "reason": "dhash_similar_bytes_differ",
                    "note": "外观高度相似但字节不同（可能是修订页、不同清晰度或译本），请并排核对后决定复用或重下。",
                }
            )
            continue

        # Filename-only collision (same filename, different size/hash or unknown size) -> UNCERTAIN, NEVER force-match!
        same_name_cands = by_name_only.get(o_name, []) if o_name else []
        if same_name_cands:
            ambiguous_similar.append(
                {
                    "slot_index": slot,
                    "online_item": dict(oit),
                    "local_page": same_name_cands[0],
                    "hamming_distance": None,
                    "reason": "filename_only_mismatch",
                    "note": "仅文件名相同但体积或哈希不一致（或线上无体积/哈希），按安全规则标为不确定，绝不强行视为同一页。",
                }
            )
        else:
            missing_to_download.append({"slot_index": slot, "online_item": dict(oit)})

    reusable_bytes = sum(int(x["local_page"].get("size_bytes") or 0) for x in exact_reuse)
    estimated_new_bytes = 0
    unknown_size_count = 0
    for m in missing_to_download:
        sz = int(m["online_item"].get("size_bytes") or 0)
        if sz > 0:
            estimated_new_bytes += sz
        else:
            unknown_size_count += 1

    return {
        "total_online": len(online_items),
        "total_local": len(local_pages),
        "exact_reuse": exact_reuse,
        "aligned_reusable": exact_reuse,
        "out_of_order": out_of_order,
        "ambiguous_similar": ambiguous_similar,
        "uncertain": ambiguous_similar,
        "missing_to_download": missing_to_download,
        "likely_missing": missing_to_download,
        "reusable_bytes": reusable_bytes,
        "estimated_new_bytes": estimated_new_bytes,
        "unknown_size_count": unknown_size_count,
        "files_to_replace": [],
        "preserves_original": True,
        "summary": (
            f"核对完成：共 {len(online_items)} 页，可明确复用 {len(exact_reuse)} 页"
            + (f"（其中 {len(out_of_order)} 页需重排顺序）" if out_of_order else "")
            + f"，需补下载 {len(missing_to_download)} 页"
            + (f"，另有 {len(ambiguous_similar)} 页不确定待人工核对" if ambiguous_similar else "")
            + "；修补将生成新版文件，保留原件不覆盖。"
        ),
    }


def build_repaired_book_version(
    old_source_path: Path,
    *,
    ordered_slot_bytes: Sequence[Tuple[int, str, bytes]],
    output_dir: Path,
    title: str,
    metadata: Optional[ComicMetadata] = None,
) -> Dict[str, Any]:
    """
    Assemble & verify a NEW repaired CBZ version while strictly preserving the original file untouched (T09 / WF #32).
    """
    old_p = Path(old_source_path)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if not ordered_slot_bytes:
        return {"ok": False, "error": "没有可用于构建新版本的页面数据。"}

    version_tag = time.strftime("%Y%m%d_%H%M%S")
    base_name = f"{title}_repaired_{version_tag}"

    with tempfile.TemporaryDirectory(prefix="tg_repair_build_") as tmp:
        stage_dir = Path(tmp) / base_name
        stage_dir.mkdir(parents=True, exist_ok=True)
        for slot_idx, fname, raw in sorted(ordered_slot_bytes, key=lambda x: x[0]):
            ext = Path(fname).suffix.lower() or ".jpg"
            (stage_dir / f"{slot_idx:04d}_{Path(fname).stem[:40]}{ext}").write_bytes(raw)

        meta = metadata or ComicMetadata(title=title, page_count=len(ordered_slot_bytes))
        meta.page_count = len(ordered_slot_bytes)
        pkg = repackage_folder(
            stage_dir,
            make_cbz=True,
            make_pdf=False,
            metadata=meta,
            output_dir=out_dir,
            output_name=base_name,
            validate_images=True,
        )
        if not pkg.cbz_path:
            return {"ok": False, "error": "新版 CBZ 构建失败，原文件保持完好。"}
        chk = verify_cbz_archive(pkg.cbz_path, expected_pages=len(ordered_slot_bytes), require_comicinfo=True)
        if not chk["ok"]:
            try:
                pkg.cbz_path.unlink()
            except OSError:
                pass
            return {"ok": False, "error": f"新版 CBZ 校验未通过（已保留原件）：{chk['error']}"}

        return {
            "ok": True,
            "new_cbz_path": str(pkg.cbz_path),
            "preserved_old_path": str(old_p),
            "old_intact": old_p.exists(),
            "page_count": chk["page_count"],
            "has_comicinfo": chk["has_comicinfo"],
            "can_rollback": old_p.exists(),
        }


def compare_version_upgrade(
    local_info: Dict[str, Any],
    candidate_info: Dict[str, Any],
) -> Dict[str, Any]:
    """Workflow #34: Compare local comic/video against a higher-quality / subtitled / alternate-translation upgrade."""
    old_bytes = max(0, int(local_info.get("size_bytes") or 0))
    new_bytes = max(0, int(candidate_info.get("size_bytes") or 0))
    extra_bytes = new_bytes - old_bytes
    old_rank = int(local_info.get("resolution_rank") or 0)
    new_rank = int(candidate_info.get("resolution_rank") or 0)
    reasons: List[str] = []
    if new_rank > old_rank:
        reasons.append(f"清晰度提升：{local_info.get('resolution_label') or '未知'} → {candidate_info.get('resolution_label') or '更高清'}")
    if candidate_info.get("has_subtitles") and not local_info.get("has_subtitles"):
        reasons.append("新增字幕轨道/内嵌字幕")
    if candidate_info.get("is_original_doc") and not local_info.get("is_original_doc"):
        reasons.append("升级为无损原图文档")
    if candidate_info.get("variant") and candidate_info.get("variant") != local_info.get("variant"):
        reasons.append(f"不同译本/版本：{local_info.get('variant') or '旧版'} vs {candidate_info.get('variant')}")

    # Never treat "unknown resolution" as low-res or auto-delete old copy!
    unknown_quality = (not candidate_info.get("resolution_label")) or candidate_info.get("resolution_label") == "未知"
    return {
        "worth_review": bool(reasons) and not unknown_quality,
        "unknown_quality_warning": "候选版本画质未知，系统不会将其视作低清或自动替换。" if unknown_quality else "",
        "reasons": reasons,
        "old_bytes": old_bytes,
        "new_bytes": new_bytes,
        "extra_bytes": extra_bytes,
        "keep_old_by_default": True,
        "verify_new_before_switch": True,
    }
