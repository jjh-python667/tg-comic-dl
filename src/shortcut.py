from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

from .parser import sanitize_filename


DEFAULT_SHORTCUT_NAME = "纸飞机资源一键下载器"
DEFAULT_SHORTCUT_DESCRIPTION = (
    r"纸飞机评论区漫画 / 动漫 / 视频 / 小说一键下载器（自动归类至本地资源库）"
)
DEFAULT_TARGET_BAT = "启动漫画下载器.bat"
DEFAULT_ICON_REL_PATH = Path("assets") / "app.ico"
ICON_SIZES: Tuple[Tuple[int, int], ...] = (
    (256, 256),
    (128, 128),
    (64, 64),
    (48, 48),
    (32, 32),
    (16, 16),
)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_uuid(cls, value: uuid.UUID) -> "_GUID":
        fields = value.fields
        tail = value.bytes[8:]
        return cls(
            fields[0],
            fields[1],
            fields[2],
            (ctypes.c_ubyte * 8)(*tail),
        )


def _resolve_known_folder(folder_guid: str, csidl: int) -> Optional[Path]:
    """Query Windows Known Folder / CSIDL path safely via Shell32."""
    if os.name != "nt":
        return None

    try:
        folder_id = _GUID.from_uuid(uuid.UUID(folder_guid))
        ptr = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        ole32 = ctypes.windll.ole32  # type: ignore[attr-defined]
        hr = shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id),
            0,
            None,
            ctypes.byref(ptr),
        )
        if hr == 0 and ptr.value:
            resolved = Path(ptr.value)
            ole32.CoTaskMemFree(ptr)
            if resolved.exists():
                return resolved
        elif ptr.value:
            ole32.CoTaskMemFree(ptr)
    except Exception:
        pass

    try:
        buf = ctypes.create_unicode_buffer(260)
        hr = ctypes.windll.shell32.SHGetFolderPathW(0, csidl, 0, 0, buf)  # type: ignore[attr-defined]
        if hr == 0 and buf.value:
            resolved = Path(buf.value)
            if resolved.exists():
                return resolved
    except Exception:
        pass

    return None


def get_windows_desktop_dir() -> Path:
    """Resolve the real Windows Desktop folder (accurately handling OneDrive/custom redirects)."""
    known = _resolve_known_folder("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}", 0x0010)
    if known is not None:
        return known

    for cand in (
        Path.home() / "OneDrive" / "Desktop",
        Path.home() / "Desktop",
    ):
        if cand.exists():
            return cand
    return Path.home() / "Desktop"


def get_windows_start_menu_programs_dir() -> Path:
    """Resolve the current user's Windows Start Menu `Programs` directory."""
    known = _resolve_known_folder("{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}", 0x0002)
    if known is not None:
        return known

    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        cand = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if cand.exists():
            return cand
        return cand
    return Path.home() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def _lerp_color(
    c1: Tuple[int, int, int],
    c2: Tuple[int, int, int],
    t: float,
) -> Tuple[int, int, int]:
    t = max(0.0, min(1.0, float(t)))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def _make_diagonal_gradient(
    size: Tuple[int, int],
    stops: Sequence[Tuple[float, Tuple[int, int, int]]],
    *,
    x_weight: float = 0.85,
    y_weight: float = 1.15,
):
    """Build a smooth multi-stop diagonal RGBA gradient fast by upscaling a compact grid."""
    from PIL import Image

    w, h = int(size[0]), int(size[1])
    grid = 96
    small = Image.new("RGBA", (grid, grid), (0, 0, 0, 255))
    px = small.load()
    assert px is not None

    ordered = sorted(stops, key=lambda item: item[0])
    denom = float(max(1, grid - 1)) * (x_weight + y_weight)

    def _sample(t: float) -> Tuple[int, int, int]:
        if t <= ordered[0][0]:
            return ordered[0][1]
        if t >= ordered[-1][0]:
            return ordered[-1][1]
        for idx in range(len(ordered) - 1):
            t0, c0 = ordered[idx]
            t1, c1 = ordered[idx + 1]
            if t0 <= t <= t1:
                span = max(1e-6, t1 - t0)
                return _lerp_color(c0, c1, (t - t0) / span)
        return ordered[-1][1]

    for y in range(grid):
        wy = y * y_weight
        for x in range(grid):
            t = (x * x_weight + wy) / denom
            r, g, b = _sample(t)
            px[x, y] = (r, g, b, 255)

    resample = getattr(getattr(Image, "Resampling", Image), "BICUBIC", Image.BILINEAR)
    scaled = small.resize((w, h), resample=resample)
    small.close()
    return scaled


def _render_icon_canvas(size: int = 1024):
    """Render a supersampled RGBA app icon (vivid gradient tile + paper plane + download badge)."""
    from PIL import Image, ImageDraw, ImageFilter

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    # 1. Vivid 3-stop diagonal background (Electric Cyan -> Telegram Azure -> Royal Indigo)
    grad = _make_diagonal_gradient(
        (size, size),
        [
            (0.0, (34, 211, 238)),   # luminous cyan
            (0.46, (14, 165, 233)),  # vibrant telegram sky-azure
            (1.0, (79, 70, 229)),    # rich indigo
        ],
        x_weight=0.82,
        y_weight=1.18,
    )

    # Modern Windows 11 rounded-square squircle proportion
    margin = int(round(size * 0.052))
    radius = int(round(size * 0.225))
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [margin, margin, size - margin, size - margin],
        radius=radius,
        fill=255,
    )
    canvas.paste(grad, (0, 0), mask)
    grad.close()

    # Soft upper-left luminous bloom + lower-right depth tint + crisp glass rim
    overlay = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.ellipse(
        [int(size * -0.10), int(size * -0.18), int(size * 0.78), int(size * 0.56)],
        fill=(255, 255, 255, 52),
    )
    odraw.ellipse(
        [int(size * 0.34), int(size * 0.48), int(size * 1.12), int(size * 1.18)],
        fill=(30, 27, 75, 42),
    )
    overlay = overlay.filter(ImageFilter.GaussianBlur(radius=max(4, size * 0.035)))

    rim = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(rim)
    rim_pad = max(3, int(round(size * 0.005)))
    rdraw.rounded_rectangle(
        [margin + rim_pad, margin + rim_pad, size - margin - rim_pad, size - margin - rim_pad],
        radius=max(12, radius - rim_pad),
        outline=(255, 255, 255, 110),
        width=max(3, int(round(size * 0.008))),
    )
    overlay = Image.alpha_composite(overlay, rim)
    rim.close()

    overlay_clipped = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    overlay_clipped.paste(overlay, (0, 0), mask)
    overlay.close()
    canvas = Image.alpha_composite(canvas, overlay_clipped)
    overlay_clipped.close()
    mask.close()

    # 2. Faceted Telegram-inspired paper plane with soft blurred drop shadow
    def _pt(nx: float, ny: float) -> Tuple[float, float]:
        return (nx * size, ny * size)

    plane_shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(plane_shadow)
    sx, sy = 0.014 * size, 0.026 * size
    plane_outer = [
        _pt(0.795, 0.195),  # nose tip
        _pt(0.155, 0.440),  # left wingtip
        _pt(0.345, 0.525),  # left inner crease
        _pt(0.405, 0.725),  # lower tail tip
        _pt(0.515, 0.610),  # bottom crease return
        _pt(0.675, 0.735),  # right lower wingtip
    ]
    sdraw.polygon([(x + sx, y + sy) for x, y in plane_outer], fill=(15, 23, 42, 92))
    plane_shadow = plane_shadow.filter(ImageFilter.GaussianBlur(radius=max(3, size * 0.016)))
    canvas = Image.alpha_composite(canvas, plane_shadow)
    plane_shadow.close()

    plane_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(plane_layer)

    # Pure white top-left wing
    pdraw.polygon(
        [
            _pt(0.795, 0.195),
            _pt(0.155, 0.440),
            _pt(0.345, 0.525),
            _pt(0.675, 0.735),
        ],
        fill=(255, 255, 255, 255),
    )
    # Cool sky-tinted inner crease fold
    pdraw.polygon(
        [
            _pt(0.795, 0.195),
            _pt(0.345, 0.525),
            _pt(0.405, 0.725),
            _pt(0.490, 0.570),
        ],
        fill=(196, 229, 255, 255),
    )
    # Deep inner pocket shadow triangle
    pdraw.polygon(
        [
            _pt(0.490, 0.570),
            _pt(0.405, 0.725),
            _pt(0.555, 0.625),
        ],
        fill=(125, 190, 252, 255),
    )
    # Crisp bright right wing face
    pdraw.polygon(
        [
            _pt(0.795, 0.195),
            _pt(0.490, 0.570),
            _pt(0.675, 0.735),
        ],
        fill=(244, 249, 255, 255),
    )
    canvas = Image.alpha_composite(canvas, plane_layer)
    plane_layer.close()

    # 3. Bottom-right vivid Sunset-Amber -> Coral-Rose download badge
    cx, cy = int(round(size * 0.745)), int(round(size * 0.745))
    outer_r = int(round(size * 0.200))
    inner_r = int(round(size * 0.168))

    badge_shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    bsdraw = ImageDraw.Draw(badge_shadow)
    bs_dx, bs_dy = int(round(size * 0.008)), int(round(size * 0.018))
    bsdraw.ellipse(
        [cx - outer_r + bs_dx, cy - outer_r + bs_dy, cx + outer_r + bs_dx, cy + outer_r + bs_dy],
        fill=(15, 23, 42, 108),
    )
    badge_shadow = badge_shadow.filter(ImageFilter.GaussianBlur(radius=max(3, size * 0.015)))
    canvas = Image.alpha_composite(canvas, badge_shadow)
    badge_shadow.close()

    badge_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(badge_layer)
    bdraw.ellipse(
        [cx - outer_r, cy - outer_r, cx + outer_r, cy + outer_r],
        fill=(255, 255, 255, 255),
    )

    # Anti-aliased gradient disc for badge interior
    diam = inner_r * 2
    bgrad = _make_diagonal_gradient(
        (diam, diam),
        [
            (0.0, (251, 146, 60)),  # vivid warm amber
            (0.55, (249, 115, 22)), # vibrant orange
            (1.0, (236, 72, 153)),  # vivid coral-rose
        ],
        x_weight=0.9,
        y_weight=1.1,
    )
    bmask = Image.new("L", (diam, diam), 0)
    ImageDraw.Draw(bmask).ellipse([0, 0, diam - 1, diam - 1], fill=255)
    badge_layer.paste(bgrad, (cx - inner_r, cy - inner_r), bmask)
    bgrad.close()
    bmask.close()

    # Bold high-contrast white download arrow + tray bar
    bdraw = ImageDraw.Draw(badge_layer)
    sw = max(8, int(round(size * 0.044)))
    arrow_top = cy - int(round(inner_r * 0.54))
    arrow_mid = cy + int(round(inner_r * 0.08))
    arrow_tip = cy + int(round(inner_r * 0.36))
    wing_w = int(round(inner_r * 0.49))

    bdraw.rounded_rectangle(
        [cx - sw // 2, arrow_top, cx + sw // 2, arrow_mid],
        radius=max(3, sw // 3),
        fill=(255, 255, 255, 255),
    )
    bdraw.polygon(
        [
            (cx - wing_w, arrow_mid - int(round(size * 0.008))),
            (cx + wing_w, arrow_mid - int(round(size * 0.008))),
            (cx, arrow_tip),
        ],
        fill=(255, 255, 255, 255),
    )
    bar_y = cy + int(round(inner_r * 0.47))
    bar_h = max(6, int(round(size * 0.034)))
    bar_w = int(round(inner_r * 0.54))
    bdraw.rounded_rectangle(
        [cx - bar_w, bar_y, cx + bar_w, bar_y + bar_h],
        radius=max(3, bar_h // 2),
        fill=(255, 255, 255, 255),
    )

    canvas = Image.alpha_composite(canvas, badge_layer)
    badge_layer.close()
    return canvas


def generate_app_icon(
    icon_path: Path,
    *,
    sizes: Sequence[Tuple[int, int]] = ICON_SIZES,
) -> Path:
    """Generate a crisp multi-size Windows `.ico` file (256/128/64/48/32/16px) using Pillow."""
    from PIL import Image, ImageEnhance

    dst = Path(icon_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.tmp")

    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
    master = _render_icon_canvas(1024)

    ordered_sizes = sorted({(int(w), int(h)) for w, h in sizes}, reverse=True)
    if not ordered_sizes:
        ordered_sizes = list(ICON_SIZES)

    frames = []
    for sz in ordered_sizes:
        frame = master.resize(sz, resample=resample)
        if max(sz) <= 48:
            sharpened = ImageEnhance.Sharpness(frame).enhance(1.08)
            frame.close()
            frame = sharpened
        frames.append(frame)

    try:
        # Pass pre-downscaled LANCZOS frames explicitly so every icon size is razor-sharp
        frames[0].save(
            str(tmp),
            format="ICO",
            sizes=ordered_sizes,
            append_images=frames[1:],
        )
        os.replace(str(tmp), str(dst))
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    finally:
        master.close()
        for fr in frames:
            try:
                fr.close()
            except Exception:
                pass

    return dst


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _run_powershell_utf16(script: str) -> subprocess.CompletedProcess:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=creation_flags,
    )


@contextmanager
def _unicode_shell_link():
    """WScript may reject CJK paths on non-Chinese Windows. Keep it for older installs."""
    try:
        import pythoncom
        from win32com.shell import shell
    except ImportError:
        yield None
        return

    # Shortcut creation can run on an HTTP worker thread.
    pythoncom.CoInitialize()
    try:
        link = pythoncom.CoCreateInstance(
            shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLinkW
        )
        yield link, link.QueryInterface(pythoncom.IID_IPersistFile)
    finally:
        pythoncom.CoUninitialize()


def _create_lnk_shortcut(
    project_root: Path,
    dest_dir: Path,
    *,
    name: str = DEFAULT_SHORTCUT_NAME,
    description: str = DEFAULT_SHORTCUT_DESCRIPTION,
    target_filename: str = DEFAULT_TARGET_BAT,
    force_icon: bool = False,
    location_label: str = "桌面",
) -> Path:
    """Shared Windows `.lnk` creator with custom multi-size icon and UTF-8 Chinese metadata."""
    root = Path(project_root).resolve()
    target_bat = (root / target_filename).resolve()
    icon_path = (root / DEFAULT_ICON_REL_PATH).resolve()

    if force_icon or not icon_path.is_file() or icon_path.stat().st_size == 0:
        generate_app_icon(icon_path)

    resolved_dest = Path(dest_dir).resolve()
    resolved_dest.mkdir(parents=True, exist_ok=True)

    safe_name = sanitize_filename(name or DEFAULT_SHORTCUT_NAME, fallback=DEFAULT_SHORTCUT_NAME, max_len=80)
    if safe_name.lower().endswith(".lnk"):
        safe_name = safe_name[:-4]
    lnk_path = resolved_dest / f"{safe_name}.lnk"

    if os.name != "nt":
        raise OSError(f"Windows {location_label} shortcut (.lnk) creation requires Windows.")

    with _unicode_shell_link() as native:
        if native is not None:
            link, file = native
            link.SetPath(str(target_bat))
            link.SetWorkingDirectory(str(root))
            link.SetIconLocation(str(icon_path), 0)
            link.SetDescription(description)
            link.SetShowCmd(1)
            file.Save(str(lnk_path), 1)
            return lnk_path

    ps_script = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "$shell = New-Object -ComObject WScript.Shell",
            f"$shortcut = $shell.CreateShortcut({_ps_quote(str(lnk_path))})",
            f"$shortcut.TargetPath = {_ps_quote(str(target_bat))}",
            f"$shortcut.WorkingDirectory = {_ps_quote(str(root))}",
            f"$shortcut.IconLocation = {_ps_quote(f'{icon_path},0')}",
            f"$shortcut.Description = {_ps_quote(description)}",
            "$shortcut.WindowStyle = 1",
            "$shortcut.Save()",
        ]
    )

    proc = _run_powershell_utf16(ps_script)
    if proc.returncode != 0 or not lnk_path.is_file():
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"创建{location_label}快捷方式失败 (exit={proc.returncode}): {detail}")

    return lnk_path


def create_desktop_shortcut(
    project_root: Path,
    *,
    name: str = DEFAULT_SHORTCUT_NAME,
    desktop_dir: Optional[Path] = None,
    description: str = DEFAULT_SHORTCUT_DESCRIPTION,
    target_filename: str = DEFAULT_TARGET_BAT,
    force_icon: bool = False,
) -> Path:
    """Create a Windows Desktop `.lnk` shortcut with custom multi-size icon and UTF-8 Chinese metadata."""
    dest_dir = Path(desktop_dir).resolve() if desktop_dir is not None else get_windows_desktop_dir().resolve()
    return _create_lnk_shortcut(
        project_root,
        dest_dir,
        name=name,
        description=description,
        target_filename=target_filename,
        force_icon=force_icon,
        location_label="桌面",
    )


def create_start_menu_shortcut(
    project_root: Path,
    *,
    name: str = DEFAULT_SHORTCUT_NAME,
    start_menu_dir: Optional[Path] = None,
    subfolder: Optional[str] = None,
    description: str = DEFAULT_SHORTCUT_DESCRIPTION,
    target_filename: str = DEFAULT_TARGET_BAT,
    force_icon: bool = False,
) -> Path:
    """Create a Windows Start Menu Programs `.lnk` shortcut (only when explicitly invoked)."""
    dest_dir = (
        Path(start_menu_dir).resolve()
        if start_menu_dir is not None
        else get_windows_start_menu_programs_dir().resolve()
    )
    if subfolder and subfolder.strip():
        safe_sub = sanitize_filename(subfolder.strip(), fallback="", max_len=60)
        if safe_sub:
            dest_dir = dest_dir / safe_sub
    return _create_lnk_shortcut(
        project_root,
        dest_dir,
        name=name,
        description=description,
        target_filename=target_filename,
        force_icon=force_icon,
        location_label="开始菜单",
    )


def inspect_shortcut(lnk_path: Path) -> Dict[str, str]:
    """Read back a Windows `.lnk` shortcut's properties for verification."""
    path = Path(lnk_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"快捷方式不存在: {path}")
    with _unicode_shell_link() as native:
        if native is not None:
            link, file = native
            file.Load(str(path), 0)
            icon, index = link.GetIconLocation()
            return {
                "FullName": str(path),
                "TargetPath": link.GetPath(0)[0],
                "WorkingDirectory": link.GetWorkingDirectory(),
                "IconLocation": f"{icon},{index}",
                "Description": link.GetDescription(),
                "WindowStyle": str(link.GetShowCmd()),
            }

    ps_script = "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
            "$shell = New-Object -ComObject WScript.Shell",
            f"$sc = $shell.CreateShortcut({_ps_quote(str(path))})",
            "$obj = [ordered]@{",
            "  FullName = $sc.FullName",
            "  TargetPath = $sc.TargetPath",
            "  WorkingDirectory = $sc.WorkingDirectory",
            "  IconLocation = $sc.IconLocation",
            "  Description = $sc.Description",
            "  WindowStyle = [string]$sc.WindowStyle",
            "}",
            "$obj | ConvertTo-Json -Compress",
        ]
    )
    proc = _run_powershell_utf16(ps_script)
    if proc.returncode != 0:
        raise RuntimeError(f"读取快捷方式失败: {(proc.stderr or proc.stdout).strip()}")
    data = json.loads((proc.stdout or "{}").strip() or "{}")
    return {str(k): str(v or "") for k, v in data.items()}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成「纸飞机资源一键下载器」自定义图标与 Windows 桌面快捷方式",
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="项目根目录（默认为当前仓库根目录）",
    )
    parser.add_argument(
        "--name",
        default=DEFAULT_SHORTCUT_NAME,
        help=f"快捷方式名称（默认：{DEFAULT_SHORTCUT_NAME}）",
    )
    parser.add_argument(
        "--desktop-dir",
        type=Path,
        default=None,
        help="自定义目标目录（默认自动识别 Windows 桌面目录）",
    )
    parser.add_argument(
        "--start-menu",
        action="store_true",
        help="同时在 Windows 开始菜单「程序」中创建快捷方式（默认不修改开始菜单）",
    )
    parser.add_argument(
        "--start-menu-dir",
        type=Path,
        default=None,
        help="自定义开始菜单快捷方式目录（配合 --start-menu 使用）",
    )
    parser.add_argument(
        "--force-icon",
        action="store_true",
        help="强制重新生成 assets\\app.ico 图标",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出结果",
    )

    args = parser.parse_args(argv)
    lnk_path = create_desktop_shortcut(
        args.project_root,
        name=args.name,
        desktop_dir=args.desktop_dir,
        force_icon=bool(args.force_icon),
    )
    start_menu_lnk: Optional[Path] = None
    if args.start_menu:
        start_menu_lnk = create_start_menu_shortcut(
            args.project_root,
            name=args.name,
            start_menu_dir=args.start_menu_dir,
            force_icon=False,
        )
    icon_path = (Path(args.project_root).resolve() / DEFAULT_ICON_REL_PATH).resolve()

    if args.as_json:
        payload: Dict[str, Any] = {
            "ok": True,
            "shortcut_path": str(lnk_path),
            "icon_path": str(icon_path),
        }
        if start_menu_lnk is not None:
            payload["start_menu_shortcut_path"] = str(start_menu_lnk)
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"已生成桌面快捷方式：{lnk_path}")
        if start_menu_lnk is not None:
            print(f"已生成开始菜单快捷方式：{start_menu_lnk}")
        print(f"图标路径：{icon_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
