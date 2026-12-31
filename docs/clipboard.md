# Copy a draft from WSL

Use `agentbot copy` with the original Markdown. A terminal selection can
include left margins, wrapped lines and box drawing characters. A screenshot
or a flattened terminal table cannot reliably recover the original cells.

With the `formatted-copy` skill installed, ask “Copy the previous answer for
Confluence, including the table” or “Draft a Jira update and copy only the
comment”. Review the pasted draft before submitting. Drafting on its own
leaves the clipboard untouched.

On a Mac, copying is not supported yet. The command says so and changes
nothing; `--preview` works.

In chat, type `jira copy`, `confluence copy` or `conf copy` after the
answer you want. A second shortcut reuses the same answer and skips the
copy confirmation. Paste before switching destinations because each copy
replaces the previous clipboard item. These shortcuts are chat requests.
In WSL use the command syntax below.

## From the terminal

```bash
agentbot copy jira comment.md
agentbot copy confluence page.md --preview
agentbot copy plain indented.txt --dedent
agentbot copy excel results.md
```

Omit the file or use `-` for piped input. For a synthetic test, run this
from the Agentbot checkout. The example replaces the Windows clipboard.

````bash
./bin/agentbot copy confluence <<'DRAFT'
**QA update**

| Check | Result |
| --- | --- |
| Build | Passed |
| Deploy | Pending |

```yaml
service:
  port: 8080
```
DRAFT
````

Paste with **Ctrl+V** in an empty rich editor paragraph, outside a code block.
Check that the table has two columns and three rows and that YAML indentation
survived. Ctrl+Shift+V often forces plain text. A plain editor receives the
original Markdown. Some receiving editors strip styles or flatten tables.
If a destination cannot accept a table, ask for a bulleted summary.

| Target | Clipboard format |
| --- | --- |
| `jira`, `confluence`, `word`, `outlook`, `html` | HTML fragment with table borders plus Unicode Markdown |
| `teams` | HTML without extra table styling plus Unicode Markdown |
| `gitlab`, `bitbucket`, `obsidian`, `chat`, `markdown`, `plain` | Literal Unicode text. Markdown syntax stays intact. |
| `excel` | One Markdown pipe table converted to tab-separated text. Omit surrounding prose. |

Use a header separator in each pipe table. Escape literal pipes with
`\|`. Use fenced code blocks for scripts and configuration. Excel export
flattens inline formatting and quotes formula-like prefixes with a leading
apostrophe, including negative numbers. Review cell types before calculating.

- Input must be UTF-8, at most 512 KiB. The command normalises line endings,
  removes ANSI colour codes and rejects unsupported controls and empty input.
  `--dedent` removes the common leading margin. Omit it for intentional
  indentation, especially standalone YAML and Python fragments.
- `--preview` prints HTML source, text or tab-separated values and never
  opens the clipboard. Use synthetic content when terminal output is logged.
- HTML comes from Markdown. Raw HTML is escaped, images become labels and
  only HTTP(S) links without embedded credentials become active links.
  Text fallback contains the original Markdown, including links and image
  syntax. Only copy approved material. There is no secret scanner.
- Windows clipboard history, sync and shell or client logging can retain
  content. Agentbot keeps no clipboard history, reads no existing clipboard
  data and performs no posting or network conversion.

## Requirements

Run the normal Agentbot install or update to provision the Markdown parser.
The Windows bridge uses Windows PowerShell in the standard WSL mount,
Windows Forms and WSL interop. It sends the payload over stdin and publishes
Unicode text and [CF_HTML](https://learn.microsoft.com/en-us/windows/win32/dataxchg/html-clipboard-format)
in one operation. If interop is disabled or blocked by a client sandbox, run
the command in an authorised WSL terminal. Preview also works on Linux.
