from __future__ import annotations

AGENT_GLYPHS: list[list[str]] = [
    [" /\\ \n<  >\n \\/ ", " /| \n|  |\n |/ ", " /\\ \n<**>\n \\/ ", " |\\ \n|  |\n \\| "],
    [" o. \n.  o\n .  ", " .o \no  .\n  . ", "  o \n.  .\n o  ", " o  \n . .\n  o "],
    [" () \n(  )\n () ", " () \n(())\n () ", " () \n(oo)\n () ", " .. \n(  )\n .. "],
    [" -> \n >> \n -> ", "  ^ \n /| \n  | ", " <- \n << \n <- ", "  | \n |/ \n  v "],
    [" (*)\n(  )\n    ", " (@)\n(())\n    ", " (o)\n(  )\n    ", " (@)\n(())\n    "],
]

AGENT_NAMES: list[tuple[str, str]] = [
    ("1. LEAD", "#22d3ee"),
    ("2. RESEARCH", "#22d3ee"),
    ("3. RISK", "#f59e0b"),
    ("4. TRADER", "#22c55e"),
    ("5. MONITOR", "#9ca3af"),
]


def get_glyph_frame(
    agent_idx: int,
    tick: int,
    *,
    is_active: bool,
    drawdown_pct: float,
    reduce_motion: bool,
) -> str:
    frames = AGENT_GLYPHS[agent_idx]
    if reduce_motion:
        return frames[0]
    if agent_idx == 2 and drawdown_pct >= 80.0:
        divisor = 1
    elif is_active or (agent_idx == 2 and drawdown_pct >= 50.0):
        divisor = 1
    else:
        divisor = 3
    return frames[(tick // divisor) % len(frames)]
