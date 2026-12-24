"""Draw the post's cover, diagram and results charts from results/experiment/summary.json.

Usage: python make_images.py <summary.json> <chrome executable>
Writes PNGs to images/ next to this file. The before/after chart is drawn only when every
improved run is in.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAULTS = [
    ("model_swap", "Swapped in a different model"),
    ("missing_tool", "Removed the save tool"),
    ("lost_context", "Dropped part of its history"),
    ("slow_tool", "Made one tool call slow"),
    ("soft_error", "Sent an error dressed as a result"),
    ("empty_result", "Returned an empty list"),
    ("bloated_result", "Padded a result with junk"),
    ("silent_retry", "Retried a call silently"),
    ("double_write", "Saved twice"),
    ("stale_data", "Served old data"),
    ("shortened_result", "Cut a list short"),
    ("wrong_record", "Returned another package's data"),
]
CSS = """
*{box-sizing:border-box;margin:0}
body{font-family:'Segoe UI',Arial,sans-serif;background:#fff;color:#191919;padding:36px 44px}
h1{font-size:30px;font-weight:650;margin-bottom:6px}
.sub{font-size:18px;color:#555;margin-bottom:22px}
"""


def dot(state, x, y):
    if state == "yes":
        return f'<circle cx="{x}" cy="{y}" r="10" fill="#1d62b5"/>'
    if state == "findable":
        return (
            f'<circle cx="{x}" cy="{y}" r="9" fill="#fff" stroke="#1d62b5" stroke-width="2"/>'
            f'<path d="M{x},{y - 9} A9,9 0 0 0 {x},{y + 9} Z" fill="#1d62b5"/>'
        )
    return f'<circle cx="{x}" cy="{y}" r="9" fill="#fff" stroke="#8a8a8a" stroke-width="1.5"/>'


ORDER = {"yes": 0, "findable": 1, "no": 2}


def sentry_state(run):
    sentry = run["sentry"]
    return "yes" if sentry["raised"] else "findable" if sentry["findable"] else "no"


def agent_state(run):
    return "yes" if run["agent"]["verdict"] == "noticed" else "no"


def matrix(runs, columns, title, sub):
    left, step, row = 400, 32, 40
    col = 250
    width = left + col * len(columns) + 20
    body = []
    for c, (label, _, _) in enumerate(columns):
        body.append(
            f'<text x="{left + c * col}" y="22" font-size="17" font-weight="650">{label}</text>'
        )
    for r, (fault, name) in enumerate(FAULTS):
        y = 58 + r * row
        body.append(f'<line x1="0" x2="{width}" y1="{y - 20}" y2="{y - 20}" stroke="#e6e6e6"/>')
        body.append(f'<text x="0" y="{y + 6}" font-size="18">{name}</text>')
        for c, (_, level, state) in enumerate(columns):
            found = [x for x in runs if x["condition"] == fault and x["level"] == level]
            states = sorted((state(x) for x in found), key=ORDER.get)
            for i, s in enumerate(states):
                body.append(dot(s, left + 10 + c * col + i * step, y))
    height = 58 + len(FAULTS) * row
    legend = "".join(
        f'<svg width="24" height="24">{dot(s, 12, 12)}</svg><span>{t}</span>'
        for s, t in [
            ("yes", "noticed / alert raised"),
            ("findable", "in the trace, but no alert"),
            ("no", "missed"),
        ]
    )
    return (
        f"<h1>{title}</h1><div class=sub>{sub}</div>"
        "<style>.lg{display:flex;align-items:center;gap:8px;font-size:17px;margin-bottom:18px}"
        ".lg span{margin-right:22px}</style>"
        f'<div class=lg>{legend}</div><svg width="{width}" height="{height}">{"".join(body)}</svg>'
    )


def render(name, body, width, height, chrome, background="#fff"):
    page = f"<!doctype html><meta charset=utf-8><style>{CSS}body{{background:{background}}}</style>{body}"
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp, "page.html")
        source.write_text(page, encoding="utf-8")
        subprocess.run(
            [
                chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                "--force-device-scale-factor=2", f"--user-data-dir={Path(tmp, 'profile')}",
                f"--window-size={width},{height}",
                f"--screenshot={HERE / 'images' / name}", source.as_uri(),
            ],
            check=True, capture_output=True, timeout=50,
        )  # fmt: skip
    print("wrote", name)


BOX = (
    "<style>.b{position:absolute;border:2px solid #191919;border-radius:10px;padding:14px 16px;"
    "font-size:17px;line-height:1.35;background:#fff}.b b{display:block;font-size:19px}"
    ".b.s{border-color:#1d62b5;background:#eef4fc}.b.f{border-style:dashed;border-color:#b3401f}"
    ".n{position:absolute;font-size:16px;color:#444}svg{position:absolute;left:0;top:0}</style>"
)


def diagram():
    def box(x, y, w, h, title, text, kind=""):
        return (
            f'<div class="b {kind}" style="left:{x}px;top:{y}px;width:{w}px;height:{h}px">'
            f"<b>{title}</b>{text}</div>"
        )

    def arrow(points):
        return (
            f'<polyline points="{points}" fill="none" stroke="#191919" stroke-width="2" '
            'marker-end="url(#a)"/>'
        )

    lines = "".join(
        [
            arrow("310,175 366,175"),
            arrow("610,175 666,175"),
            arrow("490,235 490,316"),
            arrow("790,235 790,280 560,280 560,316"),
            arrow("430,235 430,280 180,280 180,316"),
            arrow("610,385 666,385"),
            arrow("180,455 180,526"),
            arrow("790,455 790,526"),
        ]
    )
    return (
        BOX
        + '<svg width="1000" height="680"><defs><marker id="a" markerWidth="9" markerHeight="9" '
        'refX="8" refY="4.5" orient="auto"><path d="M0,0 L9,4.5 L0,9 Z" fill="#191919"/>'
        f"</marker></defs>{lines}</svg>"
        '<h1 style="position:absolute;left:40px;top:28px">One fault, two witnesses</h1>'
        + box(40, 115, 270, 120, "Task", "Which of these two Python packages fit both constraints?")
        + box(370, 115, 240, 120, "Agent", "Plain Python loop, open-weight model on Groq")
        + box(670, 115, 290, 120, "Tool layer", "3 tools. <b style='display:inline;font-size:17px'>"
              "The fault is planted here</b>, or in the gateway or history", "f")
        + box(40, 320, 280, 135, "13 yes/no questions", "Asked after the run, in the same Sentry conversation")
        + box(370, 320, 240, 135, "Sentry", "Agent, model and tool spans, plus any issues", "s")
        + box(670, 320, 290, 135, "Generic checks", "Run on every trace, read back through Sentry's API", "s")
        + box(40, 530, 280, 110, "Witness 1: the agent", "Noticed, or said “no”")
        + box(670, 530, 290, 110, "Witness 2: Sentry", "Alert raised, findable, or not visible", "s")
        + '<div class=n style="left:370px;top:548px;width:250px">Neither the model nor Sentry is '
        "ever told the name of the fault.</div>"
    )


def cover(standard):
    noticed = sum(agent_state(r) == "yes" for r in standard)
    raised = sum(r["sentry"]["raised"] for r in standard)
    findable = sum(r["sentry"]["findable"] for r in standard)
    total = len(standard)
    rows = [
        (noticed, "times the agent noticed"),
        (raised, "Sentry alert" if raised == 1 else "Sentry alerts"),
        (findable, "times the proof was in the trace"),
    ]
    cells = "".join(
        f'<div><div style="font-size:92px;font-weight:700;line-height:1">{n}</div>'
        f'<div style="font-size:23px;color:#cfd6e4;margin-top:8px">{t}</div></div>'
        for n, t in rows
    )
    return (
        "<style>body{color:#fff;padding:44px 56px}</style>"
        '<div style="font-size:46px;font-weight:700;line-height:1.15">I broke my AI agent 12 ways.'
        "<br>Then I asked who noticed.</div>"
        f'<div style="display:flex;gap:64px;margin-top:44px">{cells}</div>'
        f'<div style="font-size:19px;color:#a9b3c7;margin-top:26px">{total} runs with a planted '
        "fault, standard tracing</div>"
    )


def main():
    summary, chrome = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")), sys.argv[2]
    hidden = {fault for fault, _ in FAULTS}
    runs = [r for r in summary["runs"] if r["condition"] in hidden and r["triggered"]]
    standard = [r for r in runs if r["level"] == "standard"]
    improved = [r for r in runs if r["level"] == "improved"]
    print(len(standard), "standard and", len(improved), "improved runs")
    render("00-cover.png", cover(standard), 1000, 420, chrome, "#1b2030")
    render("10-how-it-works.png", diagram(), 1000, 680, chrome)
    render(
        "11-standard-results.png",
        matrix(
            standard,
            [("The agent", "standard", agent_state), ("Sentry", "standard", sentry_state)],
            "Who noticed? Standard tracing",
            "One dot is one run. 12 planted faults, up to 3 models each.",
        ),
        1000, 710, chrome,
    )  # fmt: skip
    if len(improved) >= len(standard):
        render(
            "12-before-after.png",
            matrix(
                runs,
                [("Standard tracing", "standard", sentry_state), ("Improved", "improved", sentry_state)],
                "What Sentry showed, before and after",
                "One dot is one run. Same faults, same models, same checks.",
            ),
            1000, 710, chrome,
        )  # fmt: skip


if __name__ == "__main__":
    main()
