#!/usr/bin/env python3
"""SwiftBar 插件：点击菜单后等待若干秒，把剪贴板文本当作真实键盘按键打到当前焦点窗口。

流程：点击菜单 → 等 N 秒（默认 2 秒，留时间让你点好输入框）→ pbpaste 读剪贴板 →
按字符查 US 键盘键码，用 CGEvent 发 keydown/keyup；大写和符号额外发真正的 Shift
按下/抬起事件。

为什么按键码而不是 unicode 字符串：这是「真的在敲键盘」，目标应用看到的是标准
虚拟键码 + 修饰键，对游戏、远程桌面、快捷键敏感的界面比注入 unicode 更接近真人。
代价是只支持 ASCII（中文等非 ASCII 字符会被跳过并提示），且受输入法影响：

- 当前输入法不是 ASCII 可用（例如拼音）时，按键会被输入法吃掉变成候选词；
- 所以打字前会临时切到系统的 ASCII 布局（一般是 ABC），打完自动切回你原来的输入法。

其它细节：
- 只去掉结尾换行（避免误回车提交），`\\n` / `\\t` / `\\x7f` 映射成 Return / Tab / Delete；
- Shift 用真实按键事件模拟，按下后停 4ms 再敲键，避免系统把修饰键和字符键合并；
- 每个字符之间停 8ms，速度约 120 字符/秒，太快目标应用会丢字。

前提：系统设置 → 隐私与安全性 → 辅助功能里勾上 SwiftBar，否则系统直接丢弃键盘事件。
菜单会显示权限、输入法、剪贴板 ASCII 可用字符数，未授权时可一键跳到设置页。
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_DELAY = 2.0
DELAY_CHOICES = (2.0, 3.0, 5.0)
CHAR_PAUSE = 0.008
SHIFT_PAUSE = 0.004
MAX_PREVIEW = 36

ACCESSIBILITY_PANE = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
)

# US 键盘键码（kVK_ANSI_*）：字符 -> (虚拟键码, 是否需要 Shift)
_UNSHIFTED: dict[str, int] = {
    "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28,
    "9": 25, "0": 29, "-": 27, "=": 24,
    "q": 12, "w": 13, "e": 14, "r": 15, "t": 17, "y": 16, "u": 32, "i": 34,
    "o": 31, "p": 35, "[": 33, "]": 30,
    "a": 0, "s": 1, "d": 2, "f": 3, "g": 5, "h": 4, "j": 38, "k": 40, "l": 37,
    ";": 41, "'": 39, "\\": 42,
    "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "n": 45, "m": 46,
    ",": 43, ".": 47, "/": 44, "`": 50, " ": 49,
}
_UNSHIFTED_TO_SHIFTED: dict[str, str] = {
    "`": "~", "1": "!", "2": "@", "3": "#", "4": "$", "5": "%", "6": "^",
    "7": "&", "8": "*", "9": "(", "0": ")", "-": "_", "=": "+", "[": "{",
    "]": "}", "\\": "|", ";": ":", "'": '"', ",": "<", ".": ">", "/": "?",
}

KEYMAP: dict[str, tuple[int, bool]] = {
    char: (code, False) for char, code in _UNSHIFTED.items()
}
KEYMAP.update(
    {shifted: (_UNSHIFTED[base], True) for base, shifted in _UNSHIFTED_TO_SHIFTED.items()}
)
KEYMAP.update(
    {char.upper(): (_UNSHIFTED[char], True) for char in "abcdefghijklmnopqrstuvwxyz"}
)

# 控制字符：Return / Tab / Delete
KEYMAP["\n"] = (36, False)
KEYMAP["\r"] = (36, False)
KEYMAP["\t"] = (48, False)
KEYMAP["\x7f"] = (51, False)
KEYMAP["\b"] = (51, False)

SHIFT_KEYCODE = 56
CTRL_KEYCODE = 59
OPTION_KEYCODE = 58
COMMAND_KEYCODE = 55
KCG_EVENT_FLAG_SHIFT = 0x00020000


def load_framework(name: str) -> ctypes.CDLL:
    return ctypes.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")


_ax_lib: ctypes.CDLL | None = None


def accessibility_trusted() -> bool:
    """当前进程（实际是 SwiftBar）是否已获得辅助功能权限。"""
    global _ax_lib
    try:
        if _ax_lib is None:
            lib = load_framework("ApplicationServices")
            lib.AXIsProcessTrusted.restype = ctypes.c_bool
            lib.AXIsProcessTrusted.argtypes = []
            _ax_lib = lib
        return bool(_ax_lib.AXIsProcessTrusted())
    except OSError:
        return False


class InputSource:
    """读写当前输入法（Carbon Text Input Source）。"""

    def __init__(self) -> None:
        self._cf = load_framework("CoreFoundation")
        self._carbon = load_framework("Carbon")
        cf = self._cf
        carbon = self._carbon
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_long,
            ctypes.c_uint32,
        ]
        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        carbon.TISCopyCurrentKeyboardInputSource.restype = ctypes.c_void_p
        carbon.TISCopyCurrentASCIICapableKeyboardInputSource.restype = ctypes.c_void_p
        carbon.TISGetInputSourceProperty.restype = ctypes.c_void_p
        carbon.TISGetInputSourceProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        carbon.TISSelectInputSource.restype = ctypes.c_int32
        carbon.TISSelectInputSource.argtypes = [ctypes.c_void_p]
        self._id_key = ctypes.c_void_p.in_dll(
            carbon, "kTISPropertyInputSourceID"
        ).value

    def copy_current(self) -> int | None:
        ref = self._carbon.TISCopyCurrentKeyboardInputSource()
        return ref or None

    def copy_ascii_capable(self) -> int | None:
        ref = self._carbon.TISCopyCurrentASCIICapableKeyboardInputSource()
        return ref or None

    def source_id(self, ref: int | None) -> str | None:
        if not ref:
            return None
        value = self._carbon.TISGetInputSourceProperty(ref, self._id_key)
        if not value:
            return None
        buffer = ctypes.create_string_buffer(256)
        # kCFStringEncodingUTF8 = 0x08000100
        if not self._cf.CFStringGetCString(value, buffer, 256, 0x08000100):
            return None
        return buffer.value.decode("utf-8", "replace")

    def select(self, ref: int | None) -> bool:
        if not ref:
            return False
        return self._carbon.TISSelectInputSource(ref) == 0

    def release(self, ref: int | None) -> None:
        if ref:
            self._cf.CFRelease(ref)

    def current_id(self) -> str | None:
        ref = self.copy_current()
        try:
            return self.source_id(ref)
        finally:
            self.release(ref)


class Typer:
    """用 CGEvent 按键码模拟键盘输入（仅 ASCII）。"""

    def __init__(self) -> None:
        self._cg = load_framework("CoreGraphics")
        self._cf = load_framework("CoreFoundation")
        cg = self._cg
        cf = self._cf
        cg.CGEventSourceCreate.restype = ctypes.c_void_p
        cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint16,
            ctypes.c_bool,
        ]
        cg.CGEventSetFlags.restype = None
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventPost.restype = None
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        # kCGEventSourceStateHIDSystemState = 1
        self._source = cg.CGEventSourceCreate(1)
        if not self._source:
            raise RuntimeError("CGEventSourceCreate 失败")

    def type_ascii(self, text: str) -> tuple[int, int]:
        """输入 text 中的 ASCII 字符，返回 (已输入字符数, 跳过字符数)。"""
        self._reset_modifiers()
        typed = 0
        skipped = 0
        for char in text:
            mapped = KEYMAP.get(char)
            if mapped is None:
                skipped += 1
                continue
            key_code, needs_shift = mapped
            self._press(key_code, needs_shift)
            typed += 1
            time.sleep(CHAR_PAUSE)
        return typed, skipped

    # -- 内部实现 -------------------------------------------------------- #

    def _post(self, key_code: int, pressed: bool, flags: int = 0) -> None:
        event = self._cg.CGEventCreateKeyboardEvent(self._source, key_code, pressed)
        if not event:
            raise RuntimeError("CGEventCreateKeyboardEvent 失败")
        if flags:
            self._cg.CGEventSetFlags(event, flags)
        # kCGHIDEventTap = 0
        self._cg.CGEventPost(0, event)
        self._cf.CFRelease(event)

    def _reset_modifiers(self) -> None:
        # 上一次输入如果被打断，Shift 可能还处于按下状态
        for key_code in (SHIFT_KEYCODE, CTRL_KEYCODE, OPTION_KEYCODE, COMMAND_KEYCODE):
            self._post(key_code, False, 0)
        time.sleep(0.01)

    def _press(self, key_code: int, needs_shift: bool) -> None:
        if not needs_shift:
            self._post(key_code, True)
            self._post(key_code, False)
            return
        self._post(SHIFT_KEYCODE, True, KCG_EVENT_FLAG_SHIFT)
        time.sleep(SHIFT_PAUSE)
        self._post(key_code, True, KCG_EVENT_FLAG_SHIFT)
        self._post(key_code, False, KCG_EVENT_FLAG_SHIFT)
        time.sleep(SHIFT_PAUSE)
        self._post(SHIFT_KEYCODE, False, 0)


# --------------------------------------------------------------------------- #
# 剪贴板 / 通知
# --------------------------------------------------------------------------- #


def read_clipboard() -> str | None:
    try:
        result = subprocess.run(
            ["/usr/bin/pbpaste", "-Prefer", "txt"],
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "replace")


def notify(message: str, title: str = "剪贴板键盘输入") -> None:
    script = [
        "-e",
        "on run argv",
        "-e",
        'display notification (item 1 of argv) with title (item 2 of argv) sound name "default"',
        "-e",
        "end run",
    ]
    try:
        subprocess.run(
            ["/usr/bin/osascript", *script, message[:300], title],
            check=False,
            timeout=10,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def request_accessibility_prompt() -> None:
    """弹系统授权提示，让 SwiftBar 自动出现在辅助功能列表里。"""
    try:
        cf = load_framework("CoreFoundation")
        ax = load_framework("ApplicationServices")
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        cf.CFDictionaryCreate.restype = ctypes.c_void_p
        cf.CFDictionaryCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        ax.AXIsProcessTrustedWithOptions.restype = ctypes.c_bool
        ax.AXIsProcessTrustedWithOptions.argtypes = [ctypes.c_void_p]

        # kCFStringEncodingUTF8 = 0x08000100
        key = cf.CFStringCreateWithCString(None, b"AXTrustedCheckOptionPrompt", 0x08000100)
        enabled = ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue").value
        keys = (ctypes.c_void_p * 1)(key)
        values = (ctypes.c_void_p * 1)(enabled)
        options = cf.CFDictionaryCreate(None, keys, values, 1, None, None)
        if not options:
            return
        ax.AXIsProcessTrustedWithOptions(options)
        cf.CFRelease(options)
        if key:
            cf.CFRelease(key)
    except (OSError, AttributeError):
        pass


def open_accessibility_settings() -> None:
    try:
        subprocess.run(
            ["/usr/bin/open", ACCESSIBILITY_PANE],
            check=False,
            timeout=10,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def current_input_source_id() -> str | None:
    try:
        sources = InputSource()
    except OSError:
        return None
    return sources.current_id()


def ascii_input_ready() -> bool | None:
    """当前输入法是否本身就是 ASCII 可用布局；None 表示读取失败。"""
    try:
        sources = InputSource()
    except OSError:
        return None
    current = sources.copy_current()
    ascii_capable = sources.copy_ascii_capable()
    try:
        if not current or not ascii_capable:
            return None
        return sources.source_id(current) == sources.source_id(ascii_capable)
    finally:
        sources.release(current)
        sources.release(ascii_capable)


def ensure_ascii_input() -> tuple[int | None, int | None]:
    """输入法不支持 ASCII 时临时切到 ASCII 布局。

    返回 (原输入法 ref, ASCII 布局 ref)，未切换时为 (None, None)；调用方负责释放。
    """
    try:
        sources = InputSource()
    except OSError:
        return None, None
    original = sources.copy_current()
    ascii_capable = sources.copy_ascii_capable()
    try:
        if not original or not ascii_capable:
            return None, None
        if sources.source_id(original) == sources.source_id(ascii_capable):
            return None, None
        if not sources.select(ascii_capable):
            return None, None
        time.sleep(0.15)
        return original, ascii_capable
    finally:
        sources.release(ascii_capable)


# --------------------------------------------------------------------------- #
# 动作
# --------------------------------------------------------------------------- #


def do_type(delay_text: str) -> int:
    try:
        delay = float(delay_text)
    except ValueError:
        delay = DEFAULT_DELAY
    delay = max(0.0, min(delay, 60.0))
    time.sleep(delay)

    text = read_clipboard()
    if text is None:
        notify("读取剪贴板失败")
        return 1
    text = text.rstrip("\r\n")
    if not text.strip():
        notify("剪贴板里没有文本")
        return 1

    if not accessibility_trusted():
        notify("没有辅助功能权限，键盘事件会被系统丢弃。请给 SwiftBar 授权后重试。")
        request_accessibility_prompt()
        open_accessibility_settings()
        return 1

    original_source, _ = ensure_ascii_input()
    try:
        typed, skipped = Typer().type_ascii(text)
    except Exception as error:  # noqa: BLE001
        notify(f"输入失败: {type(error).__name__}: {error}")
        return 1
    finally:
        if original_source:
            try:
                sources = InputSource()
                sources.select(original_source)
                sources.release(original_source)
            except OSError:
                pass

    if typed == 0:
        notify("剪贴板里没有可输入的 ASCII 文本")
        return 1
    if skipped:
        notify(f"已输入 {typed} 个字符，跳过 {skipped} 个非 ASCII 字符")
    return 0


# --------------------------------------------------------------------------- #
# 菜单
# --------------------------------------------------------------------------- #


def safe_menu_text(value: str) -> str:
    return value.replace("|", "-").replace("\n", " ").replace("\r", " ").strip()


def menu_command(action: str, *params: str) -> str:
    script = str(Path(__file__).resolve())
    command = f'bash="{script}" param1={action}'
    for index, value in enumerate(params, start=2):
        command += f" param{index}={value}"
    return f"{command} terminal=false refresh=true"


def ascii_stats(text: str) -> tuple[int, int]:
    usable = 0
    skipped = 0
    for char in text:
        if char in KEYMAP:
            usable += 1
        else:
            skipped += 1
    return usable, skipped


def render_menu() -> int:
    trusted = accessibility_trusted()
    text = read_clipboard()
    content = (text or "").rstrip("\r\n")
    source_id = current_input_source_id()
    ascii_ready = ascii_input_ready()
    usable, skipped = ascii_stats(content)

    print(
        "⌨️ | tooltip=等待后把剪贴板文本当作键盘按键输入（仅 ASCII）"
        if trusted
        else "⌨️⚠️ | tooltip=缺少辅助功能权限，键盘事件会被系统丢弃"
    )
    # 第一行是标题，`---` 之前的行都会被当成标题轮流显示，所以先分隔再放菜单项
    print("---")

    for delay in DELAY_CHOICES:
        label = f"输入剪贴板文本 · {delay:g} 秒后"
        print(
            f"{label} | {menu_command('--type', f'{delay:g}')} "
            'tooltip="点击后开始倒计时，把焦点切到要输入的输入框；'
            '按 US 键码模拟按键，非 ASCII 字符会跳过，打完还原输入法"'
        )

    print("---")

    if text is None:
        print("剪贴板: 读取失败 | color=red")
    elif not content.strip():
        print("剪贴板: 没有文本 | color=#8E8E93")
    else:
        preview = safe_menu_text(" ".join(content.split()))[:MAX_PREVIEW]
        print(f"剪贴板: {len(content)} 字符 · {preview} | color=#8E8E93")
        if skipped:
            print(
                f"可输入 ASCII: {usable} 字符，将跳过 {skipped} 个非 ASCII 字符 | color=orange"
            )
        else:
            print(f"可输入 ASCII: {usable} 字符 | color=#8E8E93")

    if source_id:
        if ascii_ready is False:
            print(
                f"当前输入法: {safe_menu_text(source_id)}（输入前会切到 ASCII 布局，打完还原） "
                "| color=#8E8E93"
            )
        else:
            print(f"当前输入法: {safe_menu_text(source_id)} | color=#8E8E93")

    if trusted:
        print("辅助功能权限: 已授权 | color=#8E8E93")
    else:
        print("辅助功能权限: 未授权，键盘事件会被丢弃 | color=red")
        print(
            "请求辅助功能权限（弹系统提示） "
            f"| {menu_command('--accessibility')}"
        )
        print(
            "打开 系统设置 → 隐私与安全性 → 辅助功能 "
            f'| bash="/usr/bin/open" param1={ACCESSIBILITY_PANE} terminal=false'
        )
        print("给 SwiftBar 打勾后重启 SwiftBar 再试 | color=#8E8E93")

    print("---")
    print("立即刷新 | refresh=true")
    return 0


def main() -> int:
    arguments = sys.argv[1:]
    action = arguments[0] if arguments else ""
    if action == "--type":
        return do_type(arguments[1] if len(arguments) > 1 else str(DEFAULT_DELAY))
    if action == "--accessibility":
        request_accessibility_prompt()
        open_accessibility_settings()
        return 0
    return render_menu()


if __name__ == "__main__":
    sys.exit(main())
