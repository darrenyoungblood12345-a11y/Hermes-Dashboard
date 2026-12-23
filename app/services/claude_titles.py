"""A Claude Code session's title for the page: the words the person typed.

The title is the first line of the session's first prompt, and Claude Code and
the Claude app put tags of their own around that prompt. The importer takes them
off now (deploy/import_claude_activity.py, `_typed_text`: the same rules), but
the rows older importers and Stop hooks wrote keep them.
"""
import html
import re

APP_NOTE, APP_NOTE_END = "<system-reminder>", "</system-reminder>"
WAKE_MESSAGE = re.compile(r'<message\b[^>]*\btrigger="true"[^>]*>(.*?)(?:</message>|\Z)', re.DOTALL)
COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
COMMAND_ARGS = re.compile(r"<command-args>(.*?)(?:</command-args>|\Z)", re.DOTALL)
PASTE = re.compile(r'<pasted_content id="[^"]*">(.*?)(?:</pasted_content>|\Z)', re.DOTALL)
# How a stored title starts when it may be one of those tags.
WRAPPERS = (APP_NOTE, "<wake ", "<wake>", "<command-name>", "<command-message>", "<pasted_content")
# The importers keep this much of a prompt: one that long may end inside a tag.
STORED_PROMPT_CHARS = 1000


def typed_text(text: str, cut_off: bool = False) -> str:
    """A prompt without the tags put around it; "" when none of it was typed.
    A prompt that only starts like one (the person writes about the tag) has no
    end to it, and is typed: unless its end was `cut_off`."""
    text = text.strip()
    while text.startswith(APP_NOTE) and APP_NOTE_END in text:
        text = text.partition(APP_NOTE_END)[2].lstrip()
    if text.startswith(APP_NOTE) and cut_off:
        return ""
    if text.startswith(("<wake ", "<wake>")) and ("</wake>" in text or cut_off):
        message = WAKE_MESSAGE.search(text)
        text = html.unescape(message.group(1)) if message else ""
    elif text.startswith(("<command-name>", "<command-message>")) and (name := COMMAND_NAME.search(text)):
        args = COMMAND_ARGS.search(text)
        text = " ".join(part.group(1).strip() for part in (name, args) if part)
    return PASTE.sub(r"\1", text).strip()


def shown_title(title: str | None, task: str | None) -> str | None:
    """The stored title, or the typed words of the stored prompt when the title
    is a tag. None when those were cut off: better no name than a tag."""
    if not (title or "").startswith(WRAPPERS):
        return title
    task = task or ""
    words = typed_text(task, cut_off=len(task) >= STORED_PROMPT_CHARS)
    return words.splitlines()[0].strip() if words else None
