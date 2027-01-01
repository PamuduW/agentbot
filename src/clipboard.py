"""Render source Markdown locally and publish it to the clipboard in one operation."""

from __future__ import annotations

import base64
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .host import on_mac

if TYPE_CHECKING:
    from markdown_it.token import Token

RICH = ("jira", "confluence", "teams", "outlook", "word", "html")
TARGETS = (*RICH, "plain", "markdown", "gitlab", "bitbucket", "obsidian", "chat", "excel")
LIMIT = 512 * 1024
POWERSHELL = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")

# Keep document text out of the command line and PowerShell source. Base64 lines
# survive Windows console code pages and preserve Unicode and trailing whitespace.
BRIDGE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$data = New-Object System.Windows.Forms.DataObject
$text = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([Console]::ReadLine()))
$data.SetData([Windows.Forms.DataFormats]::UnicodeText, $false, $text)
$fragment = [Console]::ReadLine()
if ($fragment) {
    # Preserve CF_HTML byte offsets across the native Windows Forms conversion.
    $stream = [IO.MemoryStream]::new([Convert]::FromBase64String($fragment))
    $data.SetData([Windows.Forms.DataFormats]::Html, $false, $stream)
}
[Windows.Forms.Clipboard]::SetDataObject($data, $true, 5, 100)
"""

OSASCRIPT = Path("/usr/bin/osascript")

# The same two Base64 lines. Nothing is cleared until both are ready to write.
MAC_BRIDGE = """
ObjC.import('AppKit');
function run() {
    const input = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    const lines = $.NSString.alloc.initWithDataEncoding(input, $.NSASCIIStringEncoding).js.split('\\n');
    const item = $.NSPasteboardItem.alloc.init;
    const put = (line, type) => {
        const data = $.NSData.alloc.initWithBase64EncodedStringOptions(line, 0);
        if (data.isNil() || !item.setDataForType(data, type)) throw new Error('unusable data');
    };
    put(lines[0], 'public.utf8-plain-text');
    if (lines[1]) put(lines[1], 'public.html');
    const board = $.NSPasteboard.generalPasteboard;
    board.clearContents;
    if (!board.writeObjects($([item]))) throw new Error('refused');
}
"""


def read_source(path: Path | None, dedent: bool) -> str:
    if path is None:
        if sys.stdin.isatty():
            raise ValueError("Supply a UTF-8 file or pipe Markdown to stdin.")
        raw = sys.stdin.buffer.read(LIMIT + 1)
    else:
        if not path.is_file():
            raise ValueError("Expected a readable regular file.")
        with path.open("rb") as stream:
            raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Clipboard input exceeds 512 KiB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise ValueError("Expected UTF-8 text.") from None
    text = re.sub(r"\x1b\[[0-9:;]*m", "", text.replace("\r\n", "\n").replace("\r", "\n"))
    if not text.strip() or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", text):
        raise ValueError("Empty or unsupported control data. Use the original Markdown.")
    return textwrap.dedent(text) if dedent else text


def cf_html(fragment: str) -> bytes:
    """CF_HTML offsets count UTF-8 bytes from the start of the ASCII header."""
    header = (
        "Version:1.0\r\nStartHTML:%010d\r\nEndHTML:%010d\r\n"
        "StartFragment:%010d\r\nEndFragment:%010d\r\n"
    )
    prefix = b'<html><head><meta charset="utf-8"></head><body><!--StartFragment-->'
    suffix = b"<!--EndFragment--></body></html>"
    body = fragment.encode("utf-8")
    start = len(header % (0, 0, 0, 0))
    first = start + len(prefix)
    last = first + len(body)
    offsets = header % (start, last + len(suffix), first, last)
    return offsets.encode("ascii") + prefix + body + suffix


def _cell(token: Token) -> str:
    content = "".join(
        child.content
        for child in token.children or ()
        if child.type in ("text", "code_inline", "image")
    )
    content = re.sub(r"[\r\n\t]+", " ", content)
    if content.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + content
    return content


def _check_tables(tokens: list[Token], text: str) -> None:
    # GFM silently drops surplus cells. Reject those rows before copying.
    from markdown_it.rules_block.table import escapedSplit

    lines = text.split("\n")
    columns = 0
    for token in tokens:
        if token.type == "table_open":
            columns = 0
        elif token.type == "th_open":
            columns += 1
        elif token.type == "tr_open" and token.level == 2 and columns and token.map:
            number = token.map[0]
            fields = escapedSplit(lines[number].strip())
            count = len(fields) - (fields[0] == "") - (fields[-1] == "")
            if count > columns:
                raise ValueError(f"Extra table cells on line {number + 1}. Escape literal pipes.")


def _tsv(tokens: list[Token]) -> str:
    if not tokens or tokens[0].type != "table_open" or sum(t.level == 0 for t in tokens) != 2:
        raise ValueError("Excel requires exactly one Markdown table, without surrounding prose.")
    rows = []
    cells: list[str] = []
    for token in tokens:
        if token.type == "inline":
            cells.append(_cell(token))
        elif token.type == "tr_close":
            rows.append("\t".join(cells))
            cells = []
    return "\n".join(rows)


def render(target: str, text: str) -> tuple[str, str | None]:
    if target not in RICH and target != "excel":
        return text, None
    try:
        from markdown_it import MarkdownIt
    except ImportError:
        raise ValueError(
            "Markdown parser missing. Refresh the Agentbot Python environment."
        ) from None

    class SafeMarkdown(MarkdownIt):
        def validateLink(self, url: str) -> bool:
            try:
                parts = urlsplit(url)
                return (
                    parts.scheme in ("http", "https")
                    and bool(parts.hostname)
                    and parts.username is None
                )
            except ValueError:
                return False

    parser = SafeMarkdown("commonmark", {"html": False}).enable(["table", "strikethrough"])
    tokens = parser.parse(text)
    _check_tables(tokens, text)
    if target == "excel":
        return _tsv(tokens), None
    for token in tokens:
        for child in token.children or ():
            if child.type == "image":
                child.type = "text"
                child.content = child.content or "[image omitted]"
        if token.type == "table_open" and target != "teams":
            token.attrSet("border", "1")
            token.attrSet("cellpadding", "5")
            token.attrSet("style", "border-collapse:collapse")
    return text, parser.renderer.render(tokens, parser.options, {})


def publish(text: str, fragment: str | None) -> None:
    if on_mac():
        name, reach, access = "Mac", "that you are logged in at its desktop", "clipboard access"
        command = [str(OSASCRIPT), "-l", "JavaScript", "-e", MAC_BRIDGE]
        plain = text.encode("utf-8")
        # Without a declared charset, some Mac editors read the bytes as Latin-1.
        rich = f'<meta charset="utf-8">{fragment}'.encode() if fragment else b""
    elif POWERSHELL.is_file():
        name, reach, access = "Windows", "WSL interop", "PowerShell access"
        command = [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-STA", "-Command", BRIDGE]
        plain = text.replace("\n", "\r\n").encode("utf-8")
        rich = cf_html(fragment) + b"\0" if fragment else b""
    else:
        raise ValueError(
            "Windows PowerShell unavailable. Use WSL with Windows interop or --preview."
        )
    try:
        result = subprocess.run(
            command,
            input=base64.b64encode(plain) + b"\n" + base64.b64encode(rich) + b"\n",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
            cwd=Path(command[0]).parent,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(f"Could not reach the {name} clipboard. Check {reach}.") from None
    if result.returncode:
        raise ValueError(f"{name} clipboard write failed. Check {access} and retry.")


def copy(target: str, path: Path | None, *, dedent: bool, preview: bool) -> int:
    text, fragment = render(target, read_source(path, dedent))
    if preview:
        sys.stdout.buffer.write((fragment if fragment is not None else text).encode("utf-8"))
    else:
        publish(text, fragment)
        print(f"  Copied for {target}.")
    return 0
