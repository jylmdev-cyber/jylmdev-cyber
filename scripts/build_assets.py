#!/usr/bin/env python3
"""Build the hand-curated images of the profile: the banner and the project cards.

Run it by hand after editing PROJECTS or the banner text:

    python -m scripts.build_assets

List public repositories only. Project screenshots live in assets/projects/ and are
embedded in the cards, because an SVG shown as an image cannot load other files.
Uses only the Python 3.12+ standard library.
"""

from __future__ import annotations

import base64
import textwrap
from dataclasses import dataclass
from pathlib import Path

from scripts.sync_stack import (
    CARD_GUTTER,
    CARD_WIDTH,
    DARK_THEME,
    FONT,
    LIGHT_THEME,
    ChartTheme,
    _xml_escape,
    repo_root,
    write_if_changed,
)

CYAN, EMERALD, BLUE = "#06B6D4", "#10B981", "#3B82F6"
BANNER_WIDTH, BANNER_HEIGHT = 846, 236
SHOT_HEIGHT = 217


@dataclass(frozen=True)
class Project:
    repo: str
    summary: str
    stack: str
    color: str
    has_demo: bool = False


# Two per row, in this order.
PROJECTS: tuple[Project, ...] = (
    Project("ayuda-his-fuas", "Guía interactiva para llenar la Hoja HIS del MINSA y el FUA del SIS.", "TypeScript", BLUE, True),
    Project("nuxt-motion-icon-studio", "Paletas, tipografías, iconos y animaciones para interfaces modernas.", "Vue · Nuxt", EMERALD, True),
    Project("his-fua-academy", "Plataforma educativa de registro HIS y FUA, con catálogos y simuladores.", "Astro", CYAN),
    Project("dashboard-premium-template", "Plantilla de dashboard con modo oscuro, gráficos y tablas dinámicas.", "Tailwind CSS · Chart.js", CYAN),
    Project("django-modular-base-v2", "Base modular para empezar aplicaciones Django.", "Django", EMERALD),
    Project("combiner-csv-excel-pro", "Combina archivos CSV y Excel de forma automática.", "Python", BLUE),
)

BANNER_LAYERS = (
    ("Interfaz", "Nuxt · Vue", CYAN),
    ("API", "Go · Django", EMERALD),
    ("Datos", "PostgreSQL · Redis", BLUE),
)


def render_banner(theme: ChartTheme) -> str:
    box_x, box_width, box_height, step = 530, 280, 48, 62
    first_y = (BANNER_HEIGHT - box_height - step * 2) // 2
    rail_x = box_x + 25
    layers: list[str] = []
    for index, (name, tools, color) in enumerate(BANNER_LAYERS):
        y = first_y + index * step
        layers.append(
            f'<rect x="{box_x}.5" y="{y}.5" width="{box_width}" height="{box_height}" rx="10" '
            f'fill="{theme.panel}" stroke="{theme.border}"/>'
            f'<rect x="{rail_x - 6}" y="{y + 18}" width="12" height="12" rx="3" fill="{color}"/>'
            f'<text x="{box_x + 46}" y="{y + 30}" fill="{theme.title}" font-size="17" font-weight="600">{name}</text>'
            f'<text x="{box_x + box_width - 16}" y="{y + 30}" text-anchor="end" fill="{theme.muted}" '
            f'font-size="16">{tools}</text>'
        )
        if index:
            layers.append(
                f'<path d="M{rail_x} {y - step + box_height + 1}V{y}" stroke="{theme.other}" stroke-width="2"/>'
                f'<path class="flow" d="M{rail_x} {y - step + box_height + 1}V{y}" stroke="{color}" stroke-width="2"/>'
            )
    body = "\n  ".join(layers)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {BANNER_WIDTH} {BANNER_HEIGHT}" role="img" aria-labelledby="title" font-family="{FONT}">
  <title id="title">jimdev · Desarrollo Full-Stack y automatización</title>
  <style>
    .flow {{ stroke-dasharray: 6 22; animation: flow 1.8s linear infinite; }}
    .in {{ animation: in .7s ease-out both; }}
    @keyframes flow {{ from {{ stroke-dashoffset: 28; }} }}
    @keyframes in {{ from {{ opacity: 0; transform: translateY(8px); }} }}
    @media (prefers-reduced-motion: reduce) {{ .flow, .in {{ animation: none; }} }}
  </style>
  <defs>
    <radialGradient id="glow" cx="0.82" cy="0.5" r="0.55">
      <stop offset="0" stop-color="{CYAN}" stop-opacity="{theme.glow}"/>
      <stop offset="1" stop-color="{CYAN}" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect x="{CARD_GUTTER + 0.5}" y="0.5" width="{BANNER_WIDTH - 2 * CARD_GUTTER - 1}" height="{BANNER_HEIGHT - 1}" rx="16" fill="{theme.surface}" stroke="{theme.border}"/>
  <rect x="{CARD_GUTTER + 1}" y="1" width="{BANNER_WIDTH - 2 * CARD_GUTTER - 2}" height="{BANNER_HEIGHT - 2}" rx="15" fill="url(#glow)"/>
  <g class="in">
    <text x="46" y="106" fill="{theme.title}" font-size="76" font-weight="700" letter-spacing="-2.5">jimdev</text>
    <text x="42" y="160" fill="{theme.text}" font-size="23">Desarrollo Full-Stack y automatización</text>
    <text x="42" y="193" fill="{theme.muted}" font-size="17">JADK Software Development Factory</text>
  </g>
  {body}
</svg>
"""


def render_project(project: Project, theme: ChartTheme, root: Path) -> str:
    left = CARD_GUTTER
    width = CARD_WIDTH - 2 * CARD_GUTTER
    top = SHOT_HEIGHT if project.has_demo else 0
    lines = textwrap.wrap(project.summary, 50)
    height = top + 148
    parts = [
        f'<rect x="{left + 0.5}" y="0.5" width="{width - 1}" height="{height - 1}" rx="12" '
        f'fill="{theme.surface}" stroke="{theme.border}"/>'
    ]
    if project.has_demo:
        shot = base64.b64encode((root / f"assets/projects/{project.repo}.jpg").read_bytes()).decode("ascii")
        parts.append(
            f'<clipPath id="shot"><path d="M{left + 1} {top}V13a12 12 0 0 1 12-12H{left + width - 13}'
            f'a12 12 0 0 1 12 12V{top}z"/></clipPath>'
            f'<image clip-path="url(#shot)" x="{left}" y="0" width="{width}" height="{top}" '
            f'preserveAspectRatio="xMidYMid slice" href="data:image/jpeg;base64,{shot}"/>'
            f'<path d="M{left + 1} {top}.5H{left + width - 1}" stroke="{theme.border}"/>'
        )
    x = left + 20
    parts.append(
        f'<text x="{x}" y="{top + 36}" fill="{theme.title}" font-size="18" font-weight="600">{project.repo}</text>'
    )
    for index, line in enumerate(lines):
        parts.append(
            f'<text x="{x}" y="{top + 63 + index * 22}" fill="{theme.text}" font-size="15">{_xml_escape(line)}</text>'
        )
    parts.append(
        f'<circle cx="{x + 5}" cy="{top + 119}" r="5" fill="{project.color}"/>'
        f'<text x="{x + 17}" y="{top + 124}" fill="{theme.muted}" font-size="14">{project.stack}</text>'
        f'<text x="{left + width - 20}" y="{top + 124}" text-anchor="end" fill="{theme.link}" font-size="15" '
        f'font-weight="600">{"Ver demo" if project.has_demo else "Ver código"} →</text>'
    )
    body = "\n  ".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {CARD_WIDTH} {height + 2 * CARD_GUTTER}" role="img" '
        f'aria-labelledby="title" font-family="{FONT}">\n'
        f'  <title id="title">{project.repo}</title>\n  {body}\n</svg>\n'
    )


def main() -> None:
    root = repo_root()
    changed = 0
    for suffix, theme in (("dark", DARK_THEME), ("light", LIGHT_THEME)):
        changed += write_if_changed(root / f"assets/header-{suffix}.svg", render_banner(theme))
        for project in PROJECTS:
            path = root / f"assets/projects/{project.repo}-{suffix}.svg"
            changed += write_if_changed(path, render_project(project, theme, root))
    print(f"files changed: {changed}")


if __name__ == "__main__":
    main()
