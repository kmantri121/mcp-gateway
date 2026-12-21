"""Turns demo.txt (real output of demo.py) into demo.svg, an animated terminal for the README.

    python3 docs/demo/build_svg.py

Lines appear one by one, then the whole thing loops. Plain CSS animation inside the SVG,
so GitHub plays it in an <img> without scripts.
"""
from html import escape
from pathlib import Path

HERE = Path(__file__).parent
COMMAND = "$ uv run python docs/demo/demo.py"
FONT_SIZE, LINE_HEIGHT, CHAR_WIDTH = 14, 24, 8.43
PAD_X, TOP = 22, 58
STEP_SECONDS, HOLD_SECONDS = 1.3, 4.0
# Checked in order, so a line with both "allowed" and "rate-limited" is shown as rate-limited.
COLORS = {"rate-limited": "#ffd479", "refused": "#ff8a80", "no,": "#ff8a80", "allowed": "#7fd1b9"}


def colour(outcome: str) -> str:
    for word, hue in COLORS.items():
        if word in outcome:
            return hue
    return "#c9d4df"


def main() -> None:
    lines = [line.rstrip() for line in (HERE / "demo.txt").read_text().splitlines() if line.strip()]
    rows = [(COMMAND, None)] + [(line[:35], line[35:]) for line in lines]
    width = round(PAD_X * 2 + 16 + CHAR_WIDTH * max(len(r[0]) + len(r[1] or "") for r in rows))
    height = TOP + LINE_HEIGHT * len(rows) + 18
    total = STEP_SECONDS * len(rows) + HOLD_SECONDS

    css, text = [], []
    for i, (left, right) in enumerate(rows):
        start = i * STEP_SECONDS / total * 100
        css.append(f"@keyframes l{i}{{0%,{start:.2f}%{{opacity:0}}{start + 0.5:.2f}%,97%{{opacity:1}}100%{{opacity:0}}}}"
                   f".l{i}{{animation:l{i} {total:.1f}s linear infinite}}")
        y = TOP + i * LINE_HEIGHT
        if right is None:
            text.append(f'<text class="l{i}" x="{PAD_X}" y="{y}" fill="#ffffff">{escape(left)}</text>')
        else:
            text.append(f'<text class="l{i}" x="{PAD_X}" y="{y}" xml:space="preserve">'
                        f'<tspan fill="#c9d4df">{escape(left)}</tspan>'
                        f'<tspan fill="{colour(right)}">{escape(right)}</tspan></text>')

    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="Demo: an agent's calls through the gateway. No key is refused, a write it may use is allowed, a delete it may not use is refused as unknown, and 70 searches in a row hit the rate limit.">
<style>text{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:{FONT_SIZE}px}}{"".join(css)}</style>
<rect width="{width}" height="{height}" rx="10" fill="#0f1720"/>
<circle cx="22" cy="20" r="6" fill="#ff5f57"/><circle cx="42" cy="20" r="6" fill="#febc2e"/><circle cx="62" cy="20" r="6" fill="#28c840"/>
<text x="{width / 2:.0f}" y="25" fill="#7b8b9a" text-anchor="middle" style="font-size:12px">mcp-gateway demo (real output)</text>
{chr(10).join(text)}
</svg>
'''
    (HERE / "demo.svg").write_text(svg)
    print(f"demo.svg: {width}x{height}, {len(rows)} lines, loops every {total:.0f} s")


main()
