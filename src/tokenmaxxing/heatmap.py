"""
tokenmaxxing by enqualia.io — render Claude Code usage posters from local transcripts.

Reads JSONL files under ~/.claude/projects/**/*.jsonl and emits dark glassy
PNG posters showing per-day activity at 5-minute resolution.

Usage:
    tokenmaxxing --days 14 --metric messages
    tokenmaxxing --days 7  --metric tokens

Two PNGs are written per run:
    <base>_daily_5min.png   one row per calendar day, 288 5-min bars
    <base>_rolling_24h.png  rolling 24h windows ending now, newest at bottom
"""
from __future__ import annotations

import argparse
import json
import sys

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# ---------------- argparse ----------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--metric", choices=["messages", "tokens", "assistant"], default="messages")
    p.add_argument("--project", default="")
    p.add_argument("--root", default=str(Path.home() / ".claude" / "projects"))
    p.add_argument("--png", default="tokenmaxxing.png",
                   help="Base path for output PNGs. Two files are written: "
                        "<base>_daily_5min.png and <base>_rolling_24h.png.")
    p.add_argument("--style", choices=["classic", "glass"], default="glass")
    p.add_argument("--watermark", default=DEFAULT_WATERMARK,
                   help="Watermark text in the corner. Pass an empty string to hide it.")
    p.add_argument("--min-per-hour", type=float, default=None,
                   help="Minimum metric value per hour to count it as 'active'. "
                        "Defaults: messages=5, assistant=3, tokens=500. "
                        "Filters out incidental harness pings / one-off checks.")
    return p.parse_args()


def default_min_per_hour(metric: str) -> float:
    return {"messages": 5, "assistant": 3, "tokens": 2000}.get(metric, 5)

# ---------------- data ingest ----------------

def parse_ts(s: str) -> datetime | None:
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def tokens_from(entry: dict) -> int:
    msg = entry.get("message") or {}
    usage = msg.get("usage") or entry.get("usage") or {}
    return int(usage.get("output_tokens", 0) or 0)


def iter_jsonl(root: Path, project_filter: str):
    for d in root.iterdir():
        if not d.is_dir():
            continue
        if project_filter and project_filter.lower() not in d.name.lower():
            continue
        for f in d.glob("*.jsonl"):
            yield f


def collect(args):
    root = Path(args.root)
    if not root.exists():
        print(f"No directory at {root}", file=sys.stderr)
        sys.exit(1)
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
    per_day_hour: dict[str, list[float]] = defaultdict(lambda: [0.0] * 24)
    per_day_5min: dict[str, list[float]] = defaultdict(lambda: [0.0] * 288)
    total_entries = 0
    counted = 0
    for jsonl in iter_jsonl(root, args.project):
        try:
            with jsonl.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    total_entries += 1
                    ts = parse_ts(entry.get("timestamp"))
                    if ts is None or ts < cutoff:
                        continue
                    etype = entry.get("type")
                    if args.metric == "assistant" and etype != "assistant":
                        continue
                    if args.metric == "tokens" and etype != "assistant":
                        continue
                    if args.metric == "messages" and etype not in {"user", "assistant"}:
                        continue
                    local = ts.astimezone()
                    weight = tokens_from(entry) if args.metric == "tokens" else 1
                    day = local.strftime("%Y-%m-%d")
                    per_day_hour[day][local.hour] += weight
                    per_day_5min[day][(local.hour * 60 + local.minute) // 5] += weight
                    counted += 1
        except OSError:
            continue
    return total_entries, counted, per_day_hour, per_day_5min


def _fill_gaps(active_mask: list[bool], max_gap: int = 2) -> list[bool]:
    """Fill gaps of up to `max_gap` consecutive inactive hours that sit BETWEEN
    two active hours. Longer pauses (lunch+afternoon, sleep, etc.) stay inactive.
    Default max_gap=2 → an hour rolls up only if it's part of a continuous session
    with at most a 2-hour quiet pause."""
    result = list(active_mask)
    n = len(result)
    i = 0
    while i < n:
        if not result[i]:
            # Find the run of False
            j = i
            while j < n and not result[j]:
                j += 1
            # result[i..j-1] is a run of False of length (j-i)
            has_left = i > 0 and result[i - 1]
            has_right = j < n and result[j]
            if has_left and has_right and (j - i) <= max_gap:
                for k in range(i, j):
                    result[k] = True
            i = j
        else:
            i += 1
    return result


def active_hours_from_5min(buckets: list[float], min_per_hour: float = 1.0) -> int:
    """Collapse 5-min buckets into 24 hour bins; count hours whose total metric
    value meets `min_per_hour`, with mid-session quiet hours filled in (span-fill)."""
    hours = [0.0] * 24
    for i, v in enumerate(buckets):
        hours[i // 12] += v
    mask = [h >= min_per_hour for h in hours]
    return sum(1 for v in _fill_gaps(mask) if v)


def active_hours_from_hourly(row: list[float], min_per_hour: float = 1.0) -> int:
    mask = [v >= min_per_hour for v in row]
    return sum(1 for v in _fill_gaps(mask) if v)

# ---------------- color helpers ----------------

def _hex_to_rgb(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) / 255.0 for i in (0, 2, 4))


def _lerp(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


# Claude Code brand palette: walnut → terracotta → claude-orange → cream
CLAUDE_PALETTE = [
    (0.00, "#1a0f08", 0.55),   # deepest walnut
    (0.18, "#3d1e10", 0.85),   # warm brown
    (0.38, "#8a3a1f", 0.95),   # rust
    (0.62, "#d97757", 1.00),   # claude orange (primary)
    (0.82, "#e8a87c", 1.00),   # warm peach
    (1.00, "#f4e1c1", 1.00),   # cream highlight
]


def _gradient_color(t: float):
    stops = [(s, _hex_to_rgb(c), a) for s, c, a in CLAUDE_PALETTE]
    t = max(0.0, min(1.0, t))
    for i in range(len(stops) - 1):
        s0, s1 = stops[i], stops[i + 1]
        if s0[0] <= t <= s1[0]:
            span = s1[0] - s0[0] or 1.0
            local = (t - s0[0]) / span
            rgb = _lerp(s0[1], s1[1], local)
            a = s0[2] + (s1[2] - s0[2]) * local
            return (rgb[0], rgb[1], rgb[2], a)
    rgb = stops[-1][1]
    return (rgb[0], rgb[1], rgb[2], stops[-1][2])


def _format_count(v: float) -> str:
    if v >= 1_000_000:
        return f"{v/1_000_000:.2f}M"
    if v >= 10_000:
        return f"{v/1000:.0f}k"
    if v >= 1000:
        return f"{v/1000:.1f}k"
    return f"{int(v)}"

# ---------------- glass primitives ----------------

def _glass_setup(fig_w: float, fig_h: float):
    import matplotlib.pyplot as plt
    from matplotlib.patches import FancyBboxPatch
    import numpy as np

    fig = plt.figure(figsize=(fig_w, fig_h), dpi=160)
    fig.patch.set_facecolor("#0a0604")

    bg_ax = fig.add_axes([0, 0, 1, 1], zorder=0)
    bg_ax.set_axis_off()
    res = 600
    yy, xx = np.mgrid[0:res, 0:res] / (res - 1)
    # Warm dark gradient — Claude Code aesthetic
    c_top_left = np.array(_hex_to_rgb("#2d1810"))   # warm dark
    c_top_right = np.array(_hex_to_rgb("#1a0f08"))  # walnut
    c_bot_left = np.array(_hex_to_rgb("#0d0805"))
    c_bot_right = np.array(_hex_to_rgb("#050302"))
    top = c_top_left[None, None, :] * (1 - xx[..., None]) + c_top_right[None, None, :] * xx[..., None]
    bot = c_bot_left[None, None, :] * (1 - xx[..., None]) + c_bot_right[None, None, :] * xx[..., None]
    grad = top * (1 - yy[..., None]) + bot * yy[..., None]
    # Soft terracotta glow upper-left
    r = np.sqrt((xx - 0.15) ** 2 + (yy - 0.10) ** 2)
    highlight = np.clip(1 - r / 0.55, 0, 1) ** 2
    grad = grad + np.array(_hex_to_rgb("#d97757"))[None, None, :] * highlight[..., None] * 0.22
    # Subtle peach glow lower-right
    r2 = np.sqrt((xx - 0.92) ** 2 + (yy - 0.95) ** 2)
    highlight2 = np.clip(1 - r2 / 0.5, 0, 1) ** 2
    grad = grad + np.array(_hex_to_rgb("#e8a87c"))[None, None, :] * highlight2[..., None] * 0.14
    grad = np.clip(grad, 0, 1)
    rng = np.random.default_rng(7)
    grain = (rng.random((res, res, 1)) - 0.5) * 0.02
    grad = np.clip(grad + grain, 0, 1)
    bg_ax.imshow(grad, extent=(0, 1, 0, 1), aspect="auto", interpolation="bilinear", zorder=0)
    bg_ax.set_xlim(0, 1); bg_ax.set_ylim(0, 1)

    panel_ax = fig.add_axes([0, 0, 1, 1], zorder=1)
    panel_ax.set_axis_off()
    panel_ax.set_xlim(0, 1); panel_ax.set_ylim(0, 1)

    PL, PR, PB, PT = 0.035, 0.965, 0.05, 0.96
    for spread, alpha in [(0.012, 0.20), (0.006, 0.24)]:
        shadow = FancyBboxPatch(
            (PL - spread, PB - spread),
            (PR - PL) + 2 * spread, (PT - PB) + 2 * spread,
            boxstyle="round,pad=0,rounding_size=0.022",
            linewidth=0, facecolor=(0, 0, 0, alpha), zorder=1,
        )
        panel_ax.add_patch(shadow)
    panel = FancyBboxPatch(
        (PL, PB), PR - PL, PT - PB,
        boxstyle="round,pad=0,rounding_size=0.020",
        linewidth=1.0, edgecolor=(244 / 255, 225 / 255, 193 / 255, 0.12),
        facecolor=(244 / 255, 225 / 255, 193 / 255, 0.035), zorder=2,
    )
    panel_ax.add_patch(panel)
    gloss = FancyBboxPatch(
        (PL + 0.005, PT - 0.060), PR - PL - 0.010, 0.055,
        boxstyle="round,pad=0,rounding_size=0.018",
        linewidth=0, facecolor=(244 / 255, 225 / 255, 193 / 255, 0.03), zorder=2.5,
    )
    panel_ax.add_patch(gloss)
    return fig, panel_ax, (PL, PR, PB, PT)


def _glass_title(fig, panel_ax, panel_rect, eyebrow: str, title: str, subtitle: str) -> float:
    PL, PR, PB, PT = panel_rect
    fig_h = fig.get_figheight()
    pad_top = 0.36
    eyebrow_h = 0.20
    gap_eb = 0.14
    title_h = 0.42
    gap_ts = 0.12
    subtitle_h = 0.22

    def y_from_top(inches): return PT - inches / fig_h

    x = PL + 0.025
    y_eb = y_from_top(pad_top + eyebrow_h / 2)
    y_t = y_from_top(pad_top + eyebrow_h + gap_eb + title_h / 2)
    y_s = y_from_top(pad_top + eyebrow_h + gap_eb + title_h + gap_ts + subtitle_h / 2)
    y_bot = y_from_top(pad_top + eyebrow_h + gap_eb + title_h + gap_ts + subtitle_h)

    panel_ax.text(x, y_eb, eyebrow,
                  fontsize=10.5, color="#d97757", fontweight="bold",
                  family="DejaVu Sans", zorder=5, alpha=0.95, va="center")
    panel_ax.text(x, y_t, title,
                  fontsize=22, color="#f4e1c1", fontweight="bold",
                  family="DejaVu Sans", zorder=5, va="center")
    panel_ax.text(x, y_s, subtitle,
                  fontsize=11, color="#c8b89a", alpha=0.80,
                  family="DejaVu Sans", zorder=5, va="center")
    return y_bot


def _glass_chip(panel_ax, x_left: float, y: float, width: float, height: float,
                label: str, value: str, accent: str, secondary: str | None = None) -> None:
    """Modern chip: rounded background + left gradient accent stripe (no oval dot)."""
    from matplotlib.patches import FancyBboxPatch, Rectangle
    # Background
    bg = FancyBboxPatch(
        (x_left, y), width, height,
        boxstyle="round,pad=0,rounding_size=0.014",
        linewidth=1, edgecolor=(244 / 255, 225 / 255, 193 / 255, 0.13),
        facecolor=(244 / 255, 225 / 255, 193 / 255, 0.045), zorder=5,
    )
    panel_ax.add_patch(bg)
    # Left accent stripe (a thin rounded bar inset from the left edge)
    accent_w = 0.0040
    accent_x = x_left + 0.010
    accent_pad_y = height * 0.18
    accent_bar = FancyBboxPatch(
        (accent_x, y + accent_pad_y), accent_w, height - 2 * accent_pad_y,
        boxstyle="round,pad=0,rounding_size=0.003",
        linewidth=0, facecolor=accent, zorder=6,
    )
    panel_ax.add_patch(accent_bar)
    text_x = accent_x + accent_w + 0.012
    panel_ax.text(text_x, y + height * 0.72, label,
                  fontsize=7.5, color="#a89888", fontweight="bold",
                  family="DejaVu Sans", zorder=6, va="center")
    panel_ax.text(text_x, y + height * 0.32, value,
                  fontsize=13.5, color="#f4e1c1", fontweight="bold",
                  family="DejaVu Sans", zorder=6, va="center")
    if secondary:
        panel_ax.text(x_left + width - 0.012, y + height * 0.32, secondary,
                      fontsize=8.5, color="#c8b89a", alpha=0.85,
                      family="DejaVu Sans", zorder=6, va="center", ha="right")


DEFAULT_WATERMARK = "tokenmaxxing by enqualia.io"
_WATERMARK_TEXT = DEFAULT_WATERMARK


def set_watermark(text: str) -> None:
    global _WATERMARK_TEXT
    _WATERMARK_TEXT = text


def _glass_watermark(panel_ax, panel_rect) -> None:
    PL, PR, PB, PT = panel_rect
    if not _WATERMARK_TEXT:
        return
    panel_ax.text(PR - 0.012, PB + 0.012, _WATERMARK_TEXT,
                  ha="right", va="bottom", fontsize=8,
                  color="#d97757", family="DejaVu Sans",
                  zorder=5, alpha=0.85, fontweight="bold")

# ---------------- renderers ----------------

def render_per_day_glass(per_day_hour, per_day_5min, days, path, metric, min_per_hour: float = 1.0) -> bool:
    """Per-day x hour glassy heatmap (rounded gradient cells)."""
    try:
        import matplotlib.pyplot as plt
        from matplotlib.patches import FancyBboxPatch, Rectangle
        import numpy as np
    except ImportError:
        return False

    today = datetime.now().date()
    labels = []
    rows = []
    rows_5 = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        labels.append((d.strftime("%a"), d.strftime("%d %b")))
        rows.append(per_day_hour.get(d.strftime("%Y-%m-%d"), [0.0] * 24))
        rows_5.append(per_day_5min.get(d.strftime("%Y-%m-%d"), [0.0] * 288))
    arr = np.array(rows, dtype=float)
    n_rows = len(rows)
    n_cols = 24
    # Active hours per day = hours meeting the min_per_hour threshold
    hours_per_row = [active_hours_from_hourly(row, min_per_hour) for row in rows]
    peak = float(arr.max()) if arr.size else 0.0
    total = float(arr.sum())
    avg_hours = sum(hours_per_row) / n_rows if n_rows else 0.0
    min_hours = min(hours_per_row) if hours_per_row else 0
    max_hours = max(hours_per_row) if hours_per_row else 0
    if peak > 0:
        pi = int(np.argmax(arr))
        pr, pc = divmod(pi, n_cols)
        peak_label = f"{labels[pr][1]} {labels[pr][0]} · {pc:02d}:00"
    else:
        peak_label = "—"
    metric_pretty = {"messages": "messages", "tokens": "output tokens", "assistant": "assistant turns"}.get(metric, metric)

    fig_w = 18.0
    fig_h = 4.8 + 0.55 * n_rows
    fig, panel_ax, panel_rect = _glass_setup(fig_w, fig_h)
    PL, PR, PB, PT = panel_rect
    subtitle_bottom = _glass_title(fig, panel_ax, panel_rect,
        eyebrow="CLAUDE CODE  ·  ACTIVITY",
        title=f"Last {days} days  ·  {metric_pretty}",
        subtitle=f"Hour-of-day distribution  ·  avg active hours/day: {avg_hours:.2f} / 24  ·  active hour ≥ {min_per_hour:g} {metric_pretty} (≤2h gaps filled)")

    grid_left = 0.150
    grid_right = 0.800
    grid_top = subtitle_bottom - 0.55 / fig_h
    grid_bot = PB + 1.55 / fig_h
    cell_w = (grid_right - grid_left) / n_cols
    cell_h = (grid_top - grid_bot) / n_rows
    pad = min(cell_w, cell_h) * 0.13

    # Hour ticks (every 2h)
    for h in range(0, n_cols, 2):
        x = grid_left + cell_w * (h + 0.5)
        panel_ax.text(x, grid_top + 0.18 / fig_h, f"{h:02d}",
                      ha="center", va="bottom",
                      fontsize=9.5, color="#e8d5b0", alpha=0.95,
                      fontweight="bold", family="DejaVu Sans", zorder=5)
    panel_ax.text(grid_left, grid_top + 0.42 / fig_h, "HOUR (local)",
                  ha="left", va="bottom", fontsize=8, color="#8a7660",
                  family="DejaVu Sans", zorder=5)
    panel_ax.text(grid_right + 0.060, grid_top + 0.42 / fig_h, "HRS / 24",
                  ha="center", va="bottom", fontsize=8, color="#8a7660",
                  family="DejaVu Sans", zorder=5)

    for r in range(n_rows):
        if r % 2 == 1:
            stripe = Rectangle(
                (grid_left - 0.004, grid_bot + cell_h * (n_rows - 1 - r)),
                (grid_right - grid_left) + 0.008, cell_h,
                facecolor=(244 / 255, 225 / 255, 193 / 255, 0.01), edgecolor="none", zorder=2.8,
            )
            panel_ax.add_patch(stripe)
        for c in range(n_cols):
            v = arr[r, c]
            y = grid_bot + cell_h * (n_rows - 1 - r)
            x = grid_left + cell_w * c
            if peak > 0 and v > 0:
                t = (v / peak) ** 0.55
                col = _gradient_color(t)
                if t > 0.55:
                    halo = FancyBboxPatch(
                        (x - pad * 0.6, y - pad * 0.6),
                        cell_w + pad * 1.2, cell_h + pad * 1.2,
                        boxstyle="round,pad=0,rounding_size=0.012",
                        linewidth=0,
                        facecolor=(col[0], col[1], col[2], 0.20 * (t - 0.55) / 0.45),
                        zorder=3,
                    )
                    panel_ax.add_patch(halo)
                cell = FancyBboxPatch(
                    (x + pad, y + pad),
                    cell_w - 2 * pad, cell_h - 2 * pad,
                    boxstyle="round,pad=0,rounding_size=0.008",
                    linewidth=0, facecolor=col, zorder=4,
                )
                panel_ax.add_patch(cell)
                inner_h = (cell_h - 2 * pad) * 0.35
                gloss_cell = FancyBboxPatch(
                    (x + pad, y + cell_h - pad - inner_h),
                    cell_w - 2 * pad, inner_h,
                    boxstyle="round,pad=0,rounding_size=0.006",
                    linewidth=0,
                    facecolor=(1.0, 0.95, 0.85, 0.06 + 0.06 * t), zorder=4.5,
                )
                panel_ax.add_patch(gloss_cell)
                if t > 0.32:
                    panel_ax.text(x + cell_w / 2, y + cell_h / 2, _format_count(v),
                                  ha="center", va="center",
                                  fontsize=6.8, color="#1a0f08" if t > 0.7 else "#f4e1c1",
                                  fontweight="bold", alpha=0.95,
                                  family="DejaVu Sans", zorder=5)
            else:
                cell = FancyBboxPatch(
                    (x + pad, y + pad),
                    cell_w - 2 * pad, cell_h - 2 * pad,
                    boxstyle="round,pad=0,rounding_size=0.008",
                    linewidth=0, facecolor=(244 / 255, 225 / 255, 193 / 255, 0.015), zorder=4,
                )
                panel_ax.add_patch(cell)

    # Day labels (left)
    for r in range(n_rows):
        y = grid_bot + cell_h * (n_rows - 1 - r) + cell_h / 2
        wd, date = labels[r]
        weekend = wd in ("Sat", "Sun")
        date_color = "#e8a87c" if weekend else "#f4e1c1"
        wd_color = "#d97757" if weekend else "#c8b89a"
        panel_ax.text(grid_left - 0.010, y, date,
                      ha="right", va="center",
                      fontsize=11, color=date_color, fontweight="bold",
                      family="DejaVu Sans", zorder=5)
        panel_ax.text(grid_left - 0.068, y, wd.upper(),
                      ha="right", va="center",
                      fontsize=9, color=wd_color, alpha=0.85,
                      fontweight="bold", family="DejaVu Sans", zorder=5)

    # Right column: hrs/24 capsule bar + number
    cap_x = grid_right + 0.015
    cap_w = 0.080
    for r in range(n_rows):
        y = grid_bot + cell_h * (n_rows - 1 - r)
        hrs = hours_per_row[r]
        frac = hrs / 24.0
        track = FancyBboxPatch(
            (cap_x, y + cell_h * 0.32), cap_w, cell_h * 0.36,
            boxstyle="round,pad=0,rounding_size=0.010",
            linewidth=0, facecolor=(244 / 255, 225 / 255, 193 / 255, 0.06), zorder=4,
        )
        panel_ax.add_patch(track)
        fill_w = cap_w * frac
        if fill_w > 0.001:
            col = _gradient_color(0.40 + 0.50 * frac)
            fill = FancyBboxPatch(
                (cap_x, y + cell_h * 0.32), fill_w, cell_h * 0.36,
                boxstyle="round,pad=0,rounding_size=0.010",
                linewidth=0, facecolor=col, zorder=4.5,
            )
            panel_ax.add_patch(fill)
        panel_ax.text(cap_x + cap_w + 0.010, y + cell_h / 2, f"{hrs:>2}",
                      ha="left", va="center",
                      fontsize=11, color="#f4e1c1", fontweight="bold",
                      family="DejaVu Sans", zorder=5)

    # Chips (claude palette accents)
    chip_y = PB + 0.40 / fig_h
    chip_h = 0.68 / fig_h
    chip_w = 0.160
    gap = 0.010
    x = PL + 0.025
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "AVG ACTIVE HRS / DAY", f"{avg_hours:.2f} / 24", "#d97757")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "BUSIEST DAY", f"{max_hours} / 24 hrs", "#e8a87c")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "QUIETEST DAY", f"{min_hours} / 24 hrs", "#8a3a1f")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                f"TOTAL {metric_pretty.upper()}", _format_count(total), "#f4e1c1")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w + 0.040, chip_h,
                "PEAK HOUR", _format_count(peak), "#d97757",
                secondary=peak_label)

    _glass_watermark(panel_ax, panel_rect)
    fig.savefig(path, dpi=160, facecolor=fig.get_facecolor())
    plt.close(fig)
    return True


def render_last24h_5min_glass(per_day_5min, path, metric, min_per_hour: float = 1.0) -> bool:
    try:
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
        import numpy as np
    except ImportError:
        return False

    now = datetime.now().astimezone()
    buckets = [0.0] * 288
    end_minute = now.hour * 60 + now.minute
    end_bucket = end_minute // 5
    for i in range(288):
        offset_5 = 287 - i
        total_5 = end_bucket - offset_5
        day_delta = 0
        b = total_5
        while b < 0:
            b += 288
            day_delta -= 1
        d = now.date() + timedelta(days=day_delta)
        buckets[i] = per_day_5min.get(d.strftime("%Y-%m-%d"), [0.0] * 288)[b]

    arr = np.array(buckets, dtype=float)
    peak = float(arr.max()) if arr.size else 0.0
    total = float(arr.sum())
    active_5min = int((arr > 0).sum())
    # Active hours: collapse the 288 buckets into 24 hour bins (rolling from now)
    hour_bins = [0.0] * 24
    for i, v in enumerate(arr):
        # bucket i is "(287 - i) * 5 minutes" before "now"
        minutes_before = (287 - i) * 5
        # which hour of the rolling 24h window? 0 = the hour we're currently in
        hour_idx = minutes_before // 60
        if 0 <= hour_idx < 24:
            hour_bins[hour_idx] += v
    active_hours = sum(1 for h in hour_bins if h >= min_per_hour)
    metric_pretty = {"messages": "messages", "tokens": "output tokens", "assistant": "assistant turns"}.get(metric, metric)
    if peak > 0:
        peak_i = int(np.argmax(arr))
        peak_time = now - timedelta(minutes=(287 - peak_i) * 5)
        peak_label = peak_time.strftime("%a %d %b · %H:%M")
    else:
        peak_label = "—"

    fig_w = 18.0
    fig_h = 7.0
    fig, panel_ax, panel_rect = _glass_setup(fig_w, fig_h)
    PL, PR, PB, PT = panel_rect
    subtitle_bottom = _glass_title(fig, panel_ax, panel_rect,
        eyebrow="CLAUDE CODE  ·  LIVE TIMELINE",
        title=f"Last 24 hours  ·  {metric_pretty}",
        subtitle=f"5-minute resolution  ·  {active_hours} active hours (≥ {min_per_hour:g} {metric_pretty}/hr)  ·  {active_5min}/288 5-min buckets")

    bar_left = 0.060
    bar_right = 0.940
    bar_top = subtitle_bottom - 0.45 / fig_h
    bar_bot = PB + 1.70 / fig_h
    bar_h_total = bar_top - bar_bot
    n = 288
    bar_w = (bar_right - bar_left) / n

    track = Rectangle(
        (bar_left, bar_bot - 0.04 / fig_h), bar_right - bar_left, 0.03 / fig_h,
        facecolor=(244 / 255, 225 / 255, 193 / 255, 0.08), edgecolor="none", zorder=3,
    )
    panel_ax.add_patch(track)

    for i in range(n):
        v = arr[i]
        if peak > 0 and v > 0:
            t = (v / peak) ** 0.5
            col = _gradient_color(t)
            h = bar_h_total * t
            bar = Rectangle(
                (bar_left + i * bar_w, bar_bot),
                bar_w, h,
                facecolor=col, edgecolor="none", zorder=5,
            )
            panel_ax.add_patch(bar)
            if t > 0.65:
                glow = Rectangle(
                    (bar_left + i * bar_w, bar_bot + h - 0.005),
                    bar_w, 0.012,
                    facecolor=(col[0], col[1], col[2], 0.30 * t),
                    edgecolor="none", zorder=5.5,
                )
                panel_ax.add_patch(glow)

    # Hour ticks below
    for hb in range(0, 25, 2):
        five_back = (hb * 60) // 5
        i = (n - 1) - five_back
        if i < 0:
            continue
        x = bar_left + i * bar_w + bar_w / 2
        t = now - timedelta(hours=hb)
        panel_ax.text(x, bar_bot - 0.20 / fig_h, t.strftime("%H:%M"),
                      ha="center", va="top", fontsize=8.5,
                      color="#e8d5b0", fontweight="bold",
                      family="DejaVu Sans", zorder=5)
        tick = Rectangle(
            (x - 0.0008, bar_bot - 0.10 / fig_h), 0.0016, 0.06 / fig_h,
            facecolor=(244 / 255, 225 / 255, 193 / 255, 0.30), edgecolor="none", zorder=4,
        )
        panel_ax.add_patch(tick)

    panel_ax.text(bar_left, bar_bot - 0.46 / fig_h, "← 24h ago",
                  ha="left", va="top", fontsize=8, color="#8a7660",
                  family="DejaVu Sans", zorder=5)
    panel_ax.text(bar_right, bar_bot - 0.46 / fig_h, "now →",
                  ha="right", va="top", fontsize=8, color="#8a7660",
                  family="DejaVu Sans", zorder=5)

    chip_y = PB + 0.40 / fig_h
    chip_h = 0.78 / fig_h
    chip_w = 0.180
    gap = 0.012
    x = PL + 0.025
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "ACTIVE HOURS (24H)", f"{active_hours} / 24", "#d97757")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "ACTIVE 5-MIN BUCKETS", f"{active_5min} / 288", "#e8a87c")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                f"TOTAL {metric_pretty.upper()}", _format_count(total), "#f4e1c1")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w + 0.040, chip_h,
                "PEAK 5-MIN", _format_count(peak), "#d97757",
                secondary=peak_label)

    _glass_watermark(panel_ax, panel_rect)
    fig.savefig(path, dpi=160, facecolor=fig.get_facecolor())
    plt.close(fig)
    return True


def render_rolling_24h_glass(per_day_5min, n_windows: int, path: str, metric: str,
                             min_per_hour: float = 1.0) -> bool:
    """Render N stacked rolling 24-hour windows, each ending at the current exact time.
    Row 0 (top) = last 24h ending now. Row 1 = the 24h before that. Etc."""
    try:
        import matplotlib.pyplot as plt
        from matplotlib.patches import FancyBboxPatch, Rectangle
        import numpy as np
    except ImportError:
        return False

    now = datetime.now().astimezone()
    end_minute = now.hour * 60 + now.minute
    end_bucket = end_minute // 5  # 5-min bucket index for "current" within today

    # Build rows: row r covers minutes-before-now in [r*1440, (r+1)*1440)
    rows: list[list[float]] = []
    labels: list[tuple[str, str]] = []
    for r in range(n_windows):
        row = [0.0] * 288
        # j = bucket within this row, 0 = oldest in this 24h window, 287 = most recent
        for j in range(288):
            five_back_total = (r * 288) + (287 - j)  # 5-min steps back from end_bucket
            total_5 = end_bucket - five_back_total
            day_delta = 0
            b = total_5
            while b < 0:
                b += 288
                day_delta -= 1
            d = now.date() + timedelta(days=day_delta)
            row[j] = per_day_5min.get(d.strftime("%Y-%m-%d"), [0.0] * 288)[b]
        rows.append(row)
        end_time = now - timedelta(days=r)
        rounded = (end_time + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        labels.append((
            end_time.strftime("%a %d %b"),
            f"now ({end_time.strftime('%H:%M')})" if r == 0 else rounded.strftime("%H:00"),
        ))

    arr = np.array(rows, dtype=float)
    n_rows = n_windows
    peak = float(arr.max()) if arr.size else 0.0
    total = float(arr.sum())
    active_hours_row = [active_hours_from_5min(row, min_per_hour) for row in rows]
    avg_active = sum(active_hours_row) / n_rows if n_rows else 0.0
    max_active = max(active_hours_row) if active_hours_row else 0
    min_active = min(active_hours_row) if active_hours_row else 0
    metric_pretty = {"messages": "messages", "tokens": "output tokens", "assistant": "assistant turns"}.get(metric, metric)

    fig_w = 18.0
    fig_h = 4.5 + 0.50 * n_rows
    fig, panel_ax, panel_rect = _glass_setup(fig_w, fig_h)
    PL, PR, PB, PT = panel_rect
    subtitle_bottom = _glass_title(fig, panel_ax, panel_rect,
        eyebrow="CLAUDE CODE  ·  ROLLING TIMELINE",
        title=f"Last {n_windows} × 24 hours  ·  {metric_pretty}",
        subtitle=f"5-minute resolution  ·  rolling windows ending at {now.strftime('%H:%M')} now  ·  avg active hours/window: {avg_active:.2f} / 24  ·  active hour ≥ {min_per_hour:g} {metric_pretty} (≤2h gaps filled)")

    grid_left = 0.180
    grid_right = 0.800
    grid_top = subtitle_bottom - 0.55 / fig_h
    grid_bot = PB + 1.55 / fig_h
    row_total_h = (grid_top - grid_bot) / n_rows
    row_h = row_total_h * 0.78
    n = 288
    bar_w = (grid_right - grid_left) / n

    # Hour-offset ticks (24h ago … now). Every 2 hours back from the right edge.
    for hb in range(0, 25, 2):
        # x position: hb hours before "now" = the right edge
        x = grid_right - (hb * 12 / 288) * (grid_right - grid_left)
        label = "now" if hb == 0 else f"-{hb}h"
        panel_ax.text(x, grid_top + 0.18 / fig_h, label,
                      ha="center", va="bottom",
                      fontsize=9.5,
                      color="#f4e1c1" if hb == 0 else "#e8d5b0",
                      alpha=1.0 if hb == 0 else 0.85,
                      fontweight="bold", family="DejaVu Sans", zorder=5)
    panel_ax.text(grid_left, grid_top + 0.42 / fig_h, "← TIME BEFORE NOW",
                  ha="left", va="bottom", fontsize=8, color="#8a7660",
                  family="DejaVu Sans", zorder=5)
    panel_ax.text(grid_right + 0.060, grid_top + 0.42 / fig_h, "HRS / 24",
                  ha="center", va="bottom", fontsize=8, color="#8a7660",
                  family="DejaVu Sans", zorder=5)

    for r in range(n_rows):
        # Newest window (r=0) at the BOTTOM, oldest at the top.
        row_y = grid_bot + row_total_h * r
        track = Rectangle(
            (grid_left, row_y), grid_right - grid_left, 0.022 / fig_h,
            facecolor=(244 / 255, 225 / 255, 193 / 255, 0.07), edgecolor="none", zorder=3,
        )
        panel_ax.add_patch(track)
        for c in range(n):
            v = arr[r, c]
            if peak > 0 and v > 0:
                t = (v / peak) ** 0.5
                col = _gradient_color(t)
                h = row_h * t
                bar = Rectangle(
                    (grid_left + c * bar_w, row_y), bar_w, h,
                    facecolor=col, edgecolor="none", zorder=5,
                )
                panel_ax.add_patch(bar)
        # Window label (left)
        head, sub = labels[r]
        head_color = "#f4e1c1" if r == 0 else "#e8a87c"
        sub_color = "#d97757" if r == 0 else "#c8b89a"
        y_center = row_y + row_h * 0.45
        panel_ax.text(grid_left - 0.010, y_center, head,
                      ha="right", va="center",
                      fontsize=10.5, color=head_color, fontweight="bold",
                      family="DejaVu Sans", zorder=5)
        panel_ax.text(grid_left - 0.010, y_center - 0.30 * row_h, sub,
                      ha="right", va="center",
                      fontsize=8, color=sub_color, alpha=0.85,
                      family="DejaVu Sans", zorder=5)
        # Right active-hours capsule
        cap_x = grid_right + 0.015
        cap_w = 0.080
        hrs = active_hours_row[r]
        frac = hrs / 24.0
        track2 = FancyBboxPatch(
            (cap_x, row_y + row_h * 0.15), cap_w, row_h * 0.32,
            boxstyle="round,pad=0,rounding_size=0.010",
            linewidth=0, facecolor=(244 / 255, 225 / 255, 193 / 255, 0.06), zorder=4,
        )
        panel_ax.add_patch(track2)
        if frac > 0:
            col = _gradient_color(0.40 + 0.50 * frac)
            fill2 = FancyBboxPatch(
                (cap_x, row_y + row_h * 0.15), cap_w * frac, row_h * 0.32,
                boxstyle="round,pad=0,rounding_size=0.010",
                linewidth=0, facecolor=col, zorder=4.5,
            )
            panel_ax.add_patch(fill2)
        panel_ax.text(cap_x + cap_w + 0.010, y_center, f"{hrs}",
                      ha="left", va="center",
                      fontsize=11, color="#f4e1c1", fontweight="bold",
                      family="DejaVu Sans", zorder=5)

    # Chips
    chip_y = PB + 0.40 / fig_h
    chip_h = 0.68 / fig_h
    chip_w = 0.160
    gap = 0.010
    x = PL + 0.025
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "AVG ACTIVE HRS / WINDOW", f"{avg_active:.2f} / 24", "#d97757")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "BUSIEST WINDOW", f"{max_active} / 24 hrs", "#e8a87c")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "QUIETEST WINDOW", f"{min_active} / 24 hrs", "#8a3a1f")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                f"TOTAL {metric_pretty.upper()}", _format_count(total), "#f4e1c1")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w + 0.040, chip_h,
                "PEAK 5-MIN", _format_count(peak), "#d97757")

    _glass_watermark(panel_ax, panel_rect)
    fig.savefig(path, dpi=160, facecolor=fig.get_facecolor())
    plt.close(fig)
    return True


def render_per_day_5min_glass(per_day_5min, days, path, metric, min_per_hour: float = 1.0) -> bool:
    try:
        import matplotlib.pyplot as plt
        from matplotlib.patches import FancyBboxPatch, Rectangle
        import numpy as np
    except ImportError:
        return False

    today = datetime.now().date()
    rows = []
    labels = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        labels.append((d.strftime("%a"), d.strftime("%d %b")))
        rows.append(per_day_5min.get(d.strftime("%Y-%m-%d"), [0.0] * 288))
    arr = np.array(rows, dtype=float)
    n_rows = len(rows)
    peak = float(arr.max()) if arr.size else 0.0
    total = float(arr.sum())
    # Active hours per day (collapse buckets back to hours)
    active_hours_row = [active_hours_from_5min(row, min_per_hour) for row in rows]
    avg_active = sum(active_hours_row) / n_rows if n_rows else 0.0
    max_active = max(active_hours_row) if active_hours_row else 0
    min_active = min(active_hours_row) if active_hours_row else 0
    metric_pretty = {"messages": "messages", "tokens": "output tokens", "assistant": "assistant turns"}.get(metric, metric)

    fig_w = 18.0
    fig_h = 4.5 + 0.50 * n_rows
    fig, panel_ax, panel_rect = _glass_setup(fig_w, fig_h)
    PL, PR, PB, PT = panel_rect
    subtitle_bottom = _glass_title(fig, panel_ax, panel_rect,
        eyebrow="CLAUDE CODE  ·  DAILY TIMELINE",
        title=f"Last {days} days  ·  {metric_pretty}",
        subtitle=f"5-minute resolution per day  ·  avg active hours/day: {avg_active:.2f} / 24  ·  active hour ≥ {min_per_hour:g} {metric_pretty} (≤2h gaps filled)")

    grid_left = 0.150
    grid_right = 0.800
    grid_top = subtitle_bottom - 0.55 / fig_h
    grid_bot = PB + 1.55 / fig_h
    row_total_h = (grid_top - grid_bot) / n_rows
    row_h = row_total_h * 0.78
    n = 288
    bar_w = (grid_right - grid_left) / n

    # Hour ticks
    for h in range(0, 25, 2):
        x = grid_left + (h * 12) * bar_w if h < 24 else grid_right
        panel_ax.text(x, grid_top + 0.18 / fig_h, f"{h:02d}",
                      ha="center", va="bottom",
                      fontsize=9.5, color="#e8d5b0", alpha=0.95,
                      fontweight="bold", family="DejaVu Sans", zorder=5)
    panel_ax.text(grid_left, grid_top + 0.42 / fig_h, "HOUR (local)",
                  ha="left", va="bottom", fontsize=8, color="#8a7660",
                  family="DejaVu Sans", zorder=5)
    panel_ax.text(grid_right + 0.060, grid_top + 0.42 / fig_h, "HRS / 24",
                  ha="center", va="bottom", fontsize=8, color="#8a7660",
                  family="DejaVu Sans", zorder=5)

    for r in range(n_rows):
        row_y = grid_bot + row_total_h * (n_rows - 1 - r)
        track = Rectangle(
            (grid_left, row_y), grid_right - grid_left, 0.022 / fig_h,
            facecolor=(244 / 255, 225 / 255, 193 / 255, 0.07), edgecolor="none", zorder=3,
        )
        panel_ax.add_patch(track)
        for c in range(n):
            v = arr[r, c]
            if peak > 0 and v > 0:
                t = (v / peak) ** 0.5
                col = _gradient_color(t)
                h = row_h * t
                bar = Rectangle(
                    (grid_left + c * bar_w, row_y),
                    bar_w, h,
                    facecolor=col, edgecolor="none", zorder=5,
                )
                panel_ax.add_patch(bar)
        wd, date = labels[r]
        weekend = wd in ("Sat", "Sun")
        date_color = "#e8a87c" if weekend else "#f4e1c1"
        wd_color = "#d97757" if weekend else "#c8b89a"
        y_center = row_y + row_h * 0.45
        panel_ax.text(grid_left - 0.010, y_center, date,
                      ha="right", va="center",
                      fontsize=10.5, color=date_color, fontweight="bold",
                      family="DejaVu Sans", zorder=5)
        panel_ax.text(grid_left - 0.068, y_center, wd.upper(),
                      ha="right", va="center",
                      fontsize=8.5, color=wd_color, alpha=0.85,
                      fontweight="bold", family="DejaVu Sans", zorder=5)
        cap_x = grid_right + 0.015
        cap_w = 0.080
        hrs = active_hours_row[r]
        frac = hrs / 24.0
        track2 = FancyBboxPatch(
            (cap_x, row_y + row_h * 0.15), cap_w, row_h * 0.32,
            boxstyle="round,pad=0,rounding_size=0.010",
            linewidth=0, facecolor=(244 / 255, 225 / 255, 193 / 255, 0.06), zorder=4,
        )
        panel_ax.add_patch(track2)
        if frac > 0:
            col = _gradient_color(0.40 + 0.50 * frac)
            fill2 = FancyBboxPatch(
                (cap_x, row_y + row_h * 0.15), cap_w * frac, row_h * 0.32,
                boxstyle="round,pad=0,rounding_size=0.010",
                linewidth=0, facecolor=col, zorder=4.5,
            )
            panel_ax.add_patch(fill2)
        panel_ax.text(cap_x + cap_w + 0.010, y_center, f"{hrs}",
                      ha="left", va="center",
                      fontsize=11, color="#f4e1c1", fontweight="bold",
                      family="DejaVu Sans", zorder=5)

    chip_y = PB + 0.40 / fig_h
    chip_h = 0.68 / fig_h
    chip_w = 0.160
    gap = 0.010
    x = PL + 0.025
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "AVG ACTIVE HRS / DAY", f"{avg_active:.2f} / 24", "#d97757")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "BUSIEST DAY", f"{max_active} / 24 hrs", "#e8a87c")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                "QUIETEST DAY", f"{min_active} / 24 hrs", "#8a3a1f")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w, chip_h,
                f"TOTAL {metric_pretty.upper()}", _format_count(total), "#f4e1c1")
    x += chip_w + gap
    _glass_chip(panel_ax, x, chip_y, chip_w + 0.040, chip_h,
                "PEAK 5-MIN", _format_count(peak), "#d97757")

    _glass_watermark(panel_ax, panel_rect)
    fig.savefig(path, dpi=160, facecolor=fig.get_facecolor())
    plt.close(fig)
    return True

# ---------------- main ----------------

def main() -> None:
    args = parse_args()
    set_watermark(args.watermark)
    total, counted, per_day_hour, per_day_5min = collect(args)
    base = args.png
    if not base.endswith(".png"):
        base += ".png"
    daily5_path = base.replace(".png", "_daily_5min.png")
    rolling_path = base.replace(".png", "_rolling_24h.png")

    min_per_hour = args.min_per_hour if args.min_per_hour is not None else default_min_per_hour(args.metric)
    print(f"min-per-hour threshold for 'active' = {min_per_hour:g} ({args.metric})")
    if args.style == "glass":
        if render_per_day_5min_glass(per_day_5min, args.days, daily5_path, args.metric, min_per_hour):
            print(f"wrote {daily5_path}")
        if render_rolling_24h_glass(per_day_5min, args.days, rolling_path, args.metric, min_per_hour):
            print(f"wrote {rolling_path}")
    print(f"scanned {total} entries, counted {counted} matching metric={args.metric} over {args.days}d")


if __name__ == "__main__":
    main()
