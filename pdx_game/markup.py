"""Render EU5 formatted text from debug.log as plain text.

debug_log writes localized text with the engine's markup still in it:

- 0x15 opens a format or a tooltip and 0x15 '!' closes it. A format is a code
  and '; ' ("R; 9.84") or a style name and a space ("subtle_name ").
- 0x15 'TOOLTIP:TYPE,key ' attaches a tooltip to the text that follows.
  TOOLTIP:STRINGPAIRLIST carries the tooltip body itself, base64 encoded. Data
  functions that return a breakdown (Pop.GetGoodsInformation, for example) put
  the factor lines there, so the visible text shows only the total.
- 0x16 'name!' is an inline icon.

decode() strips the markup and writes each STRINGPAIRLIST body as indented
lines under the line that carries it.
"""
import base64
import binascii
import re

PAIRLIST = re.compile(r"\x15TOOLTIP:STRINGPAIRLIST,([A-Za-z0-9+/=]+) ?")
TOOLTIP = re.compile(r"\x15TOOLTIP:[A-Z_]+,\S* ?")
ICON = re.compile(r"\x16[^!\s\x15\x16]*! ?")
CLOSE = re.compile(r"\x15!")
FORMAT = re.compile(r"\x15[A-Za-z0-9_]+(?:; ?| )")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f]")
INDENT = "    "


def _payload(b64: str) -> str:
    try:
        return base64.b64decode(b64).decode("utf-8", errors="replace")
    except (binascii.Error, ValueError):
        return b64


def decode_line(line: str, depth: int = 0) -> list[str]:
    """Return the plain text of one line, each tooltip body indented below the
    segment that carries it. A literal backslash-n from debug_log text splits segments."""
    out = []
    for segment in line.split("\\n"):
        bodies = []

        def keep(m):
            bodies.append(_payload(m.group(1)))
            return ""

        text = PAIRLIST.sub(keep, segment)
        for pat in (TOOLTIP, ICON, CLOSE, FORMAT, CONTROL):
            text = pat.sub("", text)
        out.append(INDENT * depth + text)
        for body in bodies:
            for body_line in body.split("\n"):
                out.extend(decode_line(body_line, depth + 1))
    return out


def decode(text: str) -> str:
    return "\n".join(ln for raw in text.split("\n") for ln in decode_line(raw))
