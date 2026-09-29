import base64

from pdx_game.markup import decode_line


def test_plain_text_passes_through():
    assert decode_line("line 4: plain text") == ["line 4: plain text"]


def test_formats_icons_and_tooltips_are_stripped():
    raw = ("\x15subtle_name \x15TOOLTIP:GOODS,provisions \x16provisions!\x15!"
           "\x15TOOLTIP:GOODS,provisions Provisions\x15!\x15! (Lacks \x15R; 9.84\x15!)")
    assert decode_line(raw) == ["Provisions (Lacks 9.84)"]


def test_stringpairlist_body_is_indented_under_its_segment():
    body = base64.b64encode("Base: +0.15\n\x15V; Development\x15!: x2.40".encode()).decode()
    raw = f"Total: \x15TOOLTIP:STRINGPAIRLIST,{body} \x15L; 9.85\x15!\x15!\\nEND"
    assert decode_line(raw) == ["Total: 9.85", "    Base: +0.15", "    Development: x2.40", "END"]
