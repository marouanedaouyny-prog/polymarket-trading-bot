from __future__ import annotations

import math
from typing import Sequence

import numpy as np

CHARS = np.array(list(" .:-=+*#%@"))
TAGS_DEFAULT = np.array(["[#ef4444]", "[#f59e0b]", "[#22d3ee]", "[#22c55e]"])
TAGS_HIGH_CONTRAST = np.array(["[#ff4d4d]", "[#ffcc00]", "[#00ffff]", "[#00ff66]"])


class PnLSurfaceRenderer:
    """Vectorized NumPy Z-buffered 3D P&L terrain renderer (~52 FPS)."""

    def __init__(self, cols: int = 62, rows: int = 20) -> None:
        self.cols = cols
        self.rows = rows
        self._build_grid()

    def _build_grid(self) -> None:
        iz = np.arange(-12.0, 12.01, 0.65)
        ix = np.arange(-14.0, 14.01, 0.55)
        ix_grid, iz_grid = np.meshgrid(ix, iz)
        self.ix_f = ix_grid.ravel()
        self.iz_f = iz_grid.ravel()
        self.nx = self.ix_f / 14.0
        self.nz = self.iz_f / 12.0
        self.dd_trough = -0.7 * np.exp(-((self.nx - 0.15) ** 2 + (self.nz + 0.35) ** 2) * 5.0)

    def _height_field(
        self,
        pnl_series: Sequence[float],
        tick: int,
        drop_anim: float,
    ) -> np.ndarray:
        t = tick * 0.05
        if len(pnl_series) >= 4:
            arr = np.asarray(pnl_series, dtype=np.float64)
            span = max(float(np.max(np.abs(arr))), 1.0)
            norm = np.clip(arr / span, -1.0, 1.0)
            x_idx = np.linspace(-1.0, 1.0, len(norm))
            trend = np.interp(self.nx, x_idx, norm) * 0.85
            wave = np.sin(self.nx * 2.4 + t * 0.15) * np.cos(self.nz * 2.0) * 0.25
            base = trend + wave + self.dd_trough * 0.45
        else:
            wave = np.sin(self.nx * 2.4 + t * 0.15) * np.cos(self.nz * 2.0) * 0.45
            base = wave + (self.nx * 0.55) + self.dd_trough

        if drop_anim > 0.0:
            spike = drop_anim * 0.9 * np.exp(-((self.nx - 0.5) ** 2 + (self.nz - 0.1) ** 2) * 14.0)
            base = base + spike
        return base

    def render_3d(
        self,
        pnl_series: Sequence[float],
        orbit_angle: float,
        tick: int,
        *,
        drop_anim: float = 0.0,
        flash: bool = False,
        high_contrast: bool = False,
    ) -> str:
        cols, rows = self.cols, self.rows
        h = self._height_field(pnl_series, tick, drop_anim)

        cos_a = math.cos(orbit_angle)
        sin_a = math.sin(orbit_angle)
        rx = self.ix_f * cos_a - self.iz_f * sin_a
        rz = self.ix_f * sin_a + self.iz_f * cos_a

        depth = rz + 28.0
        scale = 32.0 / depth
        sx = np.rint(cols / 2.0 + rx * scale * 1.45).astype(np.int32)
        sy = np.rint(rows / 2.0 - (h * 4.8 - rz * 0.58) * scale * 0.55).astype(np.int32)

        mask = (sx >= 0) & (sx < cols) & (sy >= 0) & (sy < rows)
        sx_m, sy_m, d_m, h_m = sx[mask], sy[mask], depth[mask], h[mask]
        idx_m = sy_m * cols + sx_m

        order = np.argsort(d_m, kind="mergesort")
        char_buf = np.full(rows * cols, " ", dtype="<U1")
        tag_buf = np.full(rows * cols, -1, dtype=np.int8)

        h_ord = h_m[order]
        norm_h = np.clip((h_ord + 1.0) / 2.2, 0.0, 1.0)
        c_idx = np.minimum(len(CHARS) - 1, (norm_h * (len(CHARS) - 1)).astype(np.int32))
        char_buf[idx_m[order]] = CHARS[c_idx]

        if flash:
            tag_buf[idx_m[order]] = 2
        else:
            tag_buf[idx_m[order]] = np.where(
                h_ord >= 0.35, 3, np.where(h_ord >= -0.05, 2, np.where(h_ord >= -0.45, 1, 0))
            )

        palette = TAGS_HIGH_CONTRAST if high_contrast else TAGS_DEFAULT
        lines: list[str] = []
        for r in range(rows):
            start = r * cols
            row_chars = char_buf[start : start + cols]
            row_tags = tag_buf[start : start + cols]
            parts: list[str] = []
            cur_tag = -1
            for c in range(cols):
                ch = row_chars[c]
                tg = row_tags[c]
                if ch == " ":
                    if cur_tag != -1:
                        parts.append("[/]")
                        cur_tag = -1
                    parts.append(" ")
                else:
                    if tg != cur_tag:
                        if cur_tag != -1:
                            parts.append("[/]")
                        parts.append(palette[tg])
                        cur_tag = tg
                    parts.append(ch)
            if cur_tag != -1:
                parts.append("[/]")
            lines.append("".join(parts))
        return "\n".join(lines)

    @staticmethod
    def render_2d_fallback(pnl_series: Sequence[float], width: int = 44) -> str:
        blocks = "▁▂▃▄▅▆▇█"
        if not pnl_series:
            return "[#22d3ee]" + ("▄" * min(width, 20)) + "[/]"
        vals = list(pnl_series)[-width:]
        lo, hi = min(vals), max(vals)
        span = hi - lo if hi > lo else 1.0
        out = []
        for v in vals:
            idx = min(len(blocks) - 1, max(0, int(((v - lo) / span) * (len(blocks) - 1))))
            color = "#22c55e" if v >= 0 else "#ef4444"
            out.append(f"[{color}]{blocks[idx]}[/]")
        return "".join(out)
