"""Styled terminal art for the Narwhal logo across dark, light, and `NO_COLOR` themes."""

from __future__ import annotations

import itertools

from rich.text import Text

from .terminal.console import NarwhalTheme, active_theme

SMALL = (
    ("⠑⢦⡄", "ttt"),
    ("  ⠙⢿⢠⡄    ⢀⣀⣀", "  tttt    bbb"),
    ("    ⠘⠷⣿⣦⡰⠿⠛⠋⠙⠛⢷⣤", "    ttttbbbbbbbb"),
    ("      ⠘⠻⣿⣶⡆ ⣶⠄ ⠙⣷⣀", "      ttttt bb bbb"),
    ("   ⢠⣄   ⠈⡉⠁     ⢹⣿⣿⣄", "   bb   ttt     bbbb"),
    (" ⠰⣶⣿⣿   ⢀⡿    ⢰⡄⣼⡟⠉⠙", " bbbb   bb    bbbbbb"),
    ("  ⠈⠉⢷⣄⠐⠒⠋⠁  ⢀⣴⣿⣷⠟", "  bbbbbbbb  bbbbb"),
    ("     ⠉⠻⠶⣶⣶⣶⣿⣿⠿⠛⠁", "     bbbbbbbbbbb"),
)
LARGE = (
    ("⠙⢦⣄", "ttt"),
    ("  ⠙⢿⢰⣄", "  tttt"),
    ("    ⠘⢿⡼⣶⡀⡀     ⢀⣀⣀⣀⣀", "    tttttt     bbbbb"),
    ("       ⢿⡇⣿⣆⣄ ⣴⣿⠿⠛⠛⠛⠻⢿⣷⣤⡀", "       ttttt bbbbbbbbbbb"),
    ("        ⠁⠻⣿⣿⣷⣌⢀⡀     ⠈⠻⣿⣆", "        tttttttt     bbbb"),
    ("          ⠈⠘⣿⣿⣿⣿  ⣿⡷   ⠘⣿⣧⣄⡀", "          tttttt  bb   bbbbb"),
    ("     ⢀⡀     ⠈⡙⠋⠁        ⢹⣿⣿⣿⣦⡀", "     bb     tttt        bbbbbb"),
    ("  ⢀⣀⣀⣿⣿⡆     ⢸⣆         ⢸⣿⣿⣿⣿⣷", "  bbbbbb     bb         bbbbbb"),
    ("  ⠹⣿⣿⣿⣿⠇     ⣼⡟      ⢠⣷⡀⣸⣿⠇", "  bbbbbb     bb      bbbbbb"),
    ("    ⠉⠙⣷⣀ ⠠⠤⠴⠟⠋     ⢀⣰⣿⣿⣷⣿⠏", "    bbbb bbbbb     bbbbbbb"),
    ("      ⠈⠻⣷⣤⣀⣀   ⢀⣀⣤⣴⣿⣿⣿⣿⠟⠁", "      bbbbbb   bbbbbbbbbb"),
    ("         ⠉⠛⠿⢿⣿⣿⣿⣿⣿⡿⠿⠟⠋⠁", "         bbbbbbbbbbbbbb"),
)
HERO = (
    ("⠙⢦⣄⡀", "tttt"),
    (" ⠈⠻⣿⣦⡀", " ttttt"),
    ("   ⠈⠻⣇⢹⣦⡀", "   tttttt"),
    ("     ⠈⠸⣿⡇⢹⣦⡀", "     ttttttt"),
    ("       ⠈⠓⢸⣿⣧⢰⣦     ⢀⣤⣴⣶⣾⣿⣿⣶⣶⣤⣄⡀", "       ttttttt     bbbbbbbbbbbb"),
    ("          ⢿⣿⠸⣿⣧⢰⣄ ⢾⣿⣿⠿⠛⠉⠉⠉⠉⠙⠛⠿⣿⣶⣄", "          ttttttt bbbbbbbbbbbbbbb"),
    ("           ⠙ ⣿⣿⢸⣿⣧⡀⠉          ⠈⠻⣿⣷⡀", "           t ttttttb          bbbbb"),
    ("             ⠈⠻⡄⣿⣿⣿⣶⣴⣦   ⢠⣤⡀    ⠘⣿⣿⡄", "             ttttttttt   bbb    bbbb"),
    ("                ⠹⣿⣿⣿⣿⣿⠇  ⢿⣿⠟     ⠘⣿⣿⣤⣄⡀", "                ttttttt  bbb     bbbbbb"),
    ("                 ⠈⠙⠛⠛⠋            ⢻⣿⣿⣿⣿⣦⡀", "                 ttttt            bbbbbbb"),
    ("       ⣰⣿⣆        ⠰⣄              ⢸⣿⣿⣿⣿⣿⣷⡄", "       bbb        bb              bbbbbbbb"),
    ("   ⢀⣀⣀⣀⣿⣿⣿⡆        ⣿⣇          ⡀  ⢸⣿⣿⣿⠿⠿⠿⣷", "   bbbbbbbb        bb          b  bbbbbbbb"),
    ("   ⠻⣿⣿⣿⣿⣿⣿⠇       ⢀⣿⡟         ⢰⣷⡀ ⣾⣿⡿", "   bbbbbbbb       bbb         bbb bbb"),
    ("    ⠙⠻⢿⣿⣿⠛      ⢀⣠⣾⠟⠁        ⣠⣿⣿⡇⢰⣿⣿⠃", "    bbbbbb      bbbbb        bbbbbbbb"),
    ("        ⠻⣷⣄  ⠰⠶⠾⠛⠋⠁        ⢀⣴⣿⣿⣿⣧⣿⡿⠃", "        bbb  bbbbbb        bbbbbbbbb"),
    ("         ⠙⢿⣷⣄⡀          ⢀⣠⣶⣿⣿⣿⣿⣿⣿⠟⠁", "         bbbbb          bbbbbbbbbbb"),
    ("           ⠙⠻⣿⣿⣶⣶⣤⣤⣤⣤⣶⣶⣿⣿⣿⣿⣿⣿⣿⠿⠋⠁", "           bbbbbbbbbbbbbbbbbbbbbb"),
    ("              ⠉⠛⠻⠿⢿⣿⣿⣿⣿⣿⣿⠿⠿⠛⠋⠁", "              bbbbbbbbbbbbbbbb"),
)
STYLES = {"t": "bright_cyan", "b": "bright_white"}


def art(
    rows: tuple[tuple[str, str], ...] = LARGE,
    *,
    theme: NarwhalTheme | None = None,
) -> Text:
    """Render `rows` as styled Rich terminal text adapted to the active `NarwhalTheme`."""
    resolved = active_theme() if theme is None else theme
    styles = {"t": resolved.logo_tusk, "b": resolved.logo_body}
    drawn = Text(no_wrap=True)
    for row, (characters, parts) in enumerate(rows):
        if row:
            drawn.append("\n")
        for part, run in itertools.groupby(zip(characters, parts, strict=True), lambda c: c[1]):
            drawn.append("".join(character for character, _ in run), styles.get(part, ""))
    return drawn
