"""Builds flow.svg, the README's first picture: three calls going through the gateway.

    python3 docs/demo/build_flow.py

1. Allowed: every step passes and the call reaches the MCP server.
2. Denied: it stops at Permission; the refusal is still written to the audit log.
3. Rate-limited: it stops at the rate limit; also logged.

Plain CSS animation inside the SVG, so GitHub plays it in an <img> without scripts.
"""
from pathlib import Path

HERE = Path(__file__).parent
W, H = 900, 330
SCENE = 4.5                      # seconds per call
TOTAL = SCENE * 3
ROW_Y = 145                      # the line the requests travel along
STEPS = ["API key", "Permission", "Rate limit", "Forward", "Audit log"]
PILL_W, PILL_GAP, PILL_X0 = 84, 12, 207
START_X, END_X = 152, 732        # agent box edge, upstream box edge
GREEN, RED, AMBER, BLUE = "#7fd1b9", "#ff8a80", "#ffd479", "#8ab4f8"
FG, MUTED, BOX, LINE = "#e8edf2", "#8a9aab", "#1b2733", "#2c3d4d"

css: list[str] = []
shapes: list[str] = []
counter = 0


def pct(seconds: float) -> float:
    return seconds / TOTAL * 100


def show_between(element: str, on: float, off: float) -> str:
    """Visible from `on` to `off` seconds into the loop; returns the class name."""
    global counter
    counter += 1
    name = f"a{counter}"
    a, b = pct(on), pct(off)
    css.append(f"@keyframes {name}{{0%,{a:.2f}%{{opacity:0}}{a + 0.4:.2f}%,{b:.2f}%{{opacity:1}}"
               f"{min(b + 0.4, 100):.2f}%,100%{{opacity:0}}}}.{name}{{opacity:0;animation:{name} {TOTAL}s linear infinite}}")
    shapes.append(element.replace("CLASS", name))
    return name


def pill_x(i: int) -> int:
    return PILL_X0 + i * (PILL_W + PILL_GAP)


def pill_centre(i: int) -> int:
    return pill_x(i) + PILL_W // 2


def moving_dot(scene: int, stop_x: int, travel: float, colour: str) -> None:
    """A request dot that leaves the agent at the scene's start and stops at stop_x."""
    global counter
    counter += 1
    name = f"d{counter}"
    t0 = scene * SCENE
    a, b, c = pct(t0), pct(t0 + travel), pct(t0 + SCENE - 0.3)
    css.append(f"@keyframes {name}{{0%,{a:.2f}%{{transform:translate({START_X}px,{ROW_Y}px);opacity:0}}"
               f"{a + 0.3:.2f}%{{opacity:1}}{b:.2f}%,{c:.2f}%{{transform:translate({stop_x}px,{ROW_Y}px);opacity:1}}"
               f"{c + 0.4:.2f}%,100%{{transform:translate({stop_x}px,{ROW_Y}px);opacity:0}}}}"
               f".{name}{{opacity:0;animation:{name} {TOTAL}s linear infinite}}")
    shapes.append(f'<circle class="{name}" r="8" fill="{colour}"/>')


def time_at(scene: int, x: int, stop_x: int, travel: float) -> float:
    """When the dot of `scene` passes x."""
    return scene * SCENE + travel * (x - START_X) / (stop_x - START_X)


def light(scene: int, step: int, colour: str, at: float) -> None:
    x = pill_x(step)
    show_between(f'<rect class="CLASS" x="{x}" y="{ROW_Y - 20}" width="{PILL_W}" height="40" rx="8" '
                 f'fill="none" stroke="{colour}" stroke-width="2.5"/>', at, (scene + 1) * SCENE - 0.3)


def caption(scene: int, title: str, colour: str, text: str) -> None:
    show_between(f'<text class="CLASS" x="{W / 2:.0f}" y="300" text-anchor="middle" fill="{FG}" font-size="16">'
                 f'<tspan fill="{colour}" font-weight="700">{title}</tspan>  {text}</text>',
                 scene * SCENE + 0.1, (scene + 1) * SCENE - 0.3)


# --- the still parts ---
shapes.append(f'<rect width="{W}" height="{H}" rx="12" fill="#0f1720"/>')
# agent
shapes.append(f'<rect x="20" y="{ROW_Y - 32}" width="{START_X - 20}" height="64" rx="10" fill="{BOX}" stroke="{LINE}"/>'
              f'<text x="{(20 + START_X) / 2:.0f}" y="{ROW_Y - 4}" text-anchor="middle" fill="{FG}" font-size="16" font-weight="700">AI agent</text>'
              f'<text x="{(20 + START_X) / 2:.0f}" y="{ROW_Y + 16}" text-anchor="middle" fill="{MUTED}" font-size="12">Claude Code, any client</text>')
# gateway
gx0, gx1 = pill_x(0) - 18, pill_x(4) + PILL_W + 18
shapes.append(f'<rect x="{gx0}" y="{ROW_Y - 72}" width="{gx1 - gx0}" height="130" rx="12" fill="none" stroke="{BLUE}" stroke-width="1.5" stroke-dasharray="5 4"/>'
              f'<text x="{(gx0 + gx1) / 2:.0f}" y="{ROW_Y - 44}" text-anchor="middle" fill="{BLUE}" font-size="16" font-weight="700">mcp-gateway</text>')
shapes.append(f'<line x1="{START_X}" y1="{ROW_Y}" x2="{END_X}" y2="{ROW_Y}" stroke="{LINE}" stroke-width="2"/>')
for i, label in enumerate(STEPS):
    x = pill_x(i)
    shapes.append(f'<rect x="{x}" y="{ROW_Y - 20}" width="{PILL_W}" height="40" rx="8" fill="{BOX}" stroke="{LINE}"/>'
                  f'<text x="{x + PILL_W / 2:.0f}" y="{ROW_Y + 5}" text-anchor="middle" fill="{FG}" font-size="13">{label}</text>')
# upstreams
# Notes sits on the request line; the others above and below it.
for y, label, sub in [(ROW_Y - 90, "Filesystem", "MCP server"), (ROW_Y - 22, "Notes", "MCP server"),
                      (ROW_Y + 46, "Any MCP server", "GitHub, a database…")]:
    shapes.append(f'<rect x="{END_X}" y="{y}" width="148" height="44" rx="10" fill="{BOX}" stroke="{LINE}"/>'
                  f'<text x="{END_X + 74}" y="{y + 19}" text-anchor="middle" fill="{FG}" font-size="14" font-weight="700">{label}</text>'
                  f'<text x="{END_X + 74}" y="{y + 35}" text-anchor="middle" fill="{MUTED}" font-size="11">{sub}</text>')
# stores
for x, label in [(pill_x(1) - 10, "PostgreSQL: keys, rules, audit log"), (pill_x(3) - 6, "Redis: rate-limit buckets")]:
    shapes.append(f'<text x="{x}" y="{ROW_Y + 98}" fill="{MUTED}" font-size="12">{label}</text>')
shapes.append(f'<text x="{(gx0 + gx1) / 2:.0f}" y="{ROW_Y + 50}" text-anchor="middle" fill="{MUTED}" font-size="11">every call, in this order</text>')

# --- scene 1: allowed ---
travel = 2.6
moving_dot(0, END_X, travel, GREEN)
for i in range(5):
    light(0, i, GREEN, time_at(0, pill_centre(i), END_X, travel))
light_end = time_at(0, END_X, END_X, travel)
show_between(f'<rect class="CLASS" x="{END_X}" y="{ROW_Y - 22}" width="148" height="44" rx="10" fill="none" stroke="{GREEN}" stroke-width="2.5"/>',
             light_end, SCENE - 0.3)
caption(0, "Allowed:", GREEN, "valid key, a rule allows it, under the limit, so it's forwarded and logged.")

# --- scene 2: denied at Permission ---
travel = 1.3
stop = pill_x(1) - 10   # just in front of the step, so its label stays readable
moving_dot(1, stop, travel, RED)
light(1, 0, GREEN, time_at(1, pill_centre(0), stop, travel))
light(1, 1, RED, time_at(1, stop, stop, travel))
light(1, 4, BLUE, time_at(1, stop, stop, travel) + 0.5)
caption(1, "Denied:", RED, "no rule for this write. The server never sees it, but the refusal is logged.")

# --- scene 3: rate-limited ---
travel = 1.8
stop = pill_x(2) - 10
moving_dot(2, stop, travel, AMBER)
light(2, 0, GREEN, time_at(2, pill_centre(0), stop, travel))
light(2, 1, GREEN, time_at(2, pill_centre(1), stop, travel))
light(2, 2, AMBER, time_at(2, stop, stop, travel))
light(2, 4, BLUE, time_at(2, stop, stop, travel) + 0.5)
caption(2, "Rate-limited:", AMBER, "too many calls this minute. Refused with a retry time, and logged.")

svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" '
       f'aria-label="How the gateway works: an agent\'s call passes API key, permission, rate limit, forward, and audit log. '
       f'An allowed call reaches the MCP server; a denied or rate-limited call stops early and is still logged.">\n'
       f'<style>text{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}}{"".join(css)}</style>\n'
       + "\n".join(shapes) + "\n</svg>\n")
(HERE / "flow.svg").write_text(svg)
print(f"flow.svg: {W}x{H}, loops every {TOTAL:.1f} s")
