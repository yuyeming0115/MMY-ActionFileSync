"""覆盖前检查 SVN 本地修改（只读、不联网）。

为什么需要：同事（或你自己之前）在 SVN 工作副本里改过、但还没提交的文件，
如果被本工具直接覆盖，那些修改就没了。这里在传输前先问一下 SVN：
「目标目录里哪些文件有未提交的修改？」，再由确认窗口提醒用户。

做法：运行 `svn status --xml <目标目录>`。
- 只读取本地工作副本的状态，不联网、不修改任何文件。
- 用 --xml 输出，是因为 XML 格式固定，不会因为 SVN 是中文版还是英文版而变化。

找不到 svn 命令时（没装 TortoiseSVN 的命令行工具）不报错，只返回一句说明，
传输照常进行，只是少了这道检查。
"""

from __future__ import annotations

import locale
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

# 需要提醒的 SVN 状态（XML 里 wc-status 的 item 值） -> 界面上显示的中文说明。
# 其他状态不提醒：normal（没改过）、unversioned（没加入 SVN）、missing（文件不见了）等。
WARN_STATUSES = {
    "modified": "已修改未提交",
    "conflicted": "有冲突",
    "added": "已添加未提交",
    "replaced": "已替换未提交",
}

# PATH 里找不到 svn 时，再到这些常见安装位置找一下
_FALLBACK_PATHS = (
    r"C:\Program Files\TortoiseSVN\bin\svn.exe",
    r"C:\Program Files (x86)\TortoiseSVN\bin\svn.exe",
    "/opt/homebrew/bin/svn",  # macOS Homebrew（Apple 芯片）
    "/usr/local/bin/svn",     # macOS Homebrew（Intel）
    "/usr/bin/svn",           # Linux
)

INSTALL_HINT = "安装 TortoiseSVN 时勾选 command line client tools 即可启用"


@dataclass
class SvnCheckResult:
    """一次检查的结果。

    available: 这次检查有没有真正做成（False = 跳过了，原因写在 note 里）。
    changes:   有未提交修改的文件，键是 normalize_key() 处理过的完整路径，值是中文说明。
    note:      给用户看的一句说明；检查顺利完成时为空字符串。
    """

    available: bool
    changes: dict[str, str] = field(default_factory=dict)
    note: str = ""


def normalize_key(path) -> str:
    """把路径统一成可以直接比较的样子。

    同一个文件可能写成 E:/a/B.png、e:\\a\\b.png 等不同形式。这里：
    - realpath：转成完整路径，并解开快捷方式式的链接（和界面里 Path.resolve() 结果一致）；
    - normcase：Windows 上统一成小写和反斜杠（Windows 路径不区分大小写）。
    """
    return os.path.normcase(os.path.realpath(str(path)))


def find_svn_executable() -> str | None:
    """找 svn 命令的位置；找不到返回 None。"""
    found = shutil.which("svn")  # 先在系统 PATH 里找
    if found:
        return found
    for candidate in _FALLBACK_PATHS:
        if os.path.isfile(candidate):
            return candidate
    return None


def parse_status_xml(xml_bytes: bytes) -> dict[str, str]:
    """解析 `svn status --xml` 的输出，只挑出需要提醒的文件。

    输出大致长这样：
        <status><target path="E:\\...\\503094">
          <entry path="E:\\...\\NW\\attack\\attack_001.png">
            <wc-status item="modified" props="none" revision="13593"/>
          </entry>
        </target></status>
    """
    root = ET.fromstring(xml_bytes)
    result: dict[str, str] = {}
    for entry in root.iter("entry"):  # 遍历每一个 <entry>（一个文件或文件夹）
        path = entry.get("path")
        wc_status = entry.find("wc-status")
        if not path or wc_status is None:
            continue
        item = wc_status.get("item", "")
        # 「树冲突」写在另一个属性里，也当作冲突处理
        if wc_status.get("tree-conflicted") == "true":
            item = "conflicted"
        label = WARN_STATUSES.get(item)
        if label:
            result[normalize_key(path)] = label
    return result


def _decode(data: bytes) -> str:
    """把 svn 的错误输出转成文字：先按 UTF-8，不行再按系统编码（中文 Windows 一般是 GBK）。"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False), errors="replace")


def check_local_changes(target_root: str, *, timeout: float = 15.0, svn_path: str | None = None) -> SvnCheckResult:
    """检查目标目录里有哪些文件存在未提交的 SVN 修改。

    Args:
        target_root: 目标目录（SVN 工作目录里的某个文件夹）。
        timeout: 最多等几秒；目录特别大时超时就跳过检查，避免界面一直卡住。
        svn_path: 指定 svn 程序位置，一般不用传（主要给测试用）。
    """
    if not target_root or not os.path.isdir(target_root):
        # 目标目录还不存在（比如新角色）：不会覆盖任何文件，不用检查
        return SvnCheckResult(available=True)

    svn = svn_path or find_svn_executable()
    if not svn:
        return SvnCheckResult(available=False, note=f"未检测到 SVN 命令行工具，已跳过本地修改检查（{INSTALL_HINT}）")

    extra = {}
    if os.name == "nt":
        # 打包成 exe 后从界面里调用命令行程序，Windows 默认会闪一下黑色命令行窗口，这个选项不让它出现
        extra["creationflags"] = subprocess.CREATE_NO_WINDOW
    command = [svn, "status", "--xml", "--non-interactive", os.path.abspath(target_root)]
    try:
        # capture_output=True：把 svn 的输出收集起来，而不是打印到屏幕上
        completed = subprocess.run(command, capture_output=True, timeout=timeout, check=False, **extra)
    except subprocess.TimeoutExpired:
        return SvnCheckResult(available=False, note=f"SVN 检查超过 {int(timeout)} 秒仍未完成，已跳过本地修改检查")
    except OSError as exc:
        return SvnCheckResult(available=False, note=f"无法运行 SVN 命令（{exc}），已跳过本地修改检查")

    stderr = _decode(completed.stderr)
    # 155007 是 SVN 固定的错误编号，意思是「这里不是 SVN 工作副本」；中英文版都一样
    if "155007" in stderr:
        return SvnCheckResult(available=False, note="目标目录不在 SVN 工作副本里，已跳过本地修改检查")
    if completed.returncode != 0:
        first_line = stderr.strip().splitlines()[0] if stderr.strip() else f"退出码 {completed.returncode}"
        return SvnCheckResult(available=False, note=f"SVN 检查失败（{first_line}），已跳过本地修改检查")
    try:
        changes = parse_status_xml(completed.stdout)
    except ET.ParseError:
        return SvnCheckResult(available=False, note="无法读取 SVN 的检查结果，已跳过本地修改检查")
    return SvnCheckResult(available=True, changes=changes)
