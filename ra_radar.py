#!/usr/bin/env python3
"""AI-assisted Tkinter minimap derived from the ra_reveal.py console probes.

Run python ra_radar.py on Windows alongside a campaign mission or local skirmish.
The shared reader supplies vehicles, infantry, and buildings.
The interface shows a grid minimap, map symbols, and per-house totals.
"""

from collections import Counter
import threading
import tkinter as tk
from tkinter import messagebox

from ra_reveal import SessionUnavailable, SinglePlayerReader

# ---------------------------------------------------------------------------
# PlayerColorType → RGB mapping (matches in-game palette)
# ---------------------------------------------------------------------------
_PLAYER_COLOR_RGB = {
    0:  '#FFE500',   # Yellow
    1:  '#00BFFF',   # LtBlue
    2:  '#FF2020',   # Red
    3:  '#00CC00',   # Green
    4:  '#FF8C00',   # Orange
    5:  '#4040FF',   # Blue
    6:  '#9040D0',   # Purple
    7:  '#FF40FF',   # Pink
    8:  '#00C8C8',   # Teal
    9:  '#2060FF',   # ReallyBlue
    10: '#4080C0',   # DialogBlue
}
_DEFAULT_COLOR = '#b0b0b0'

# ---------------------------------------------------------------------------
# Building footprint sizes (width × height in cells) from BDATA.CPP / BSizeType enum.
# Default for unknown types is (1, 1).
# ---------------------------------------------------------------------------
_BUILDING_CELLS: dict = {
    # Core Allied / Soviet structures
    'ATEK': (2, 2), 'IRON': (2, 2), 'WEAP': (3, 2), 'PDOX': (2, 2),
    'PBOX': (1, 1), 'HBOX': (1, 1), 'DOME': (2, 2), 'GAP':  (1, 2),
    'GUN':  (1, 1), 'AGUN': (1, 2), 'FTUR': (1, 1), 'FACT': (3, 3),
    'PROC': (3, 3), 'SILO': (1, 1), 'HPAD': (2, 2), 'SAM':  (2, 1),
    'AFLD': (3, 2), 'POWR': (2, 2), 'APWR': (3, 3), 'STEK': (3, 3),
    'HOSP': (2, 2), 'BARR': (2, 2), 'TENT': (2, 2), 'KENN': (1, 1),
    'FIX':  (3, 3), 'BIO':  (2, 2), 'MISS': (3, 2), 'SYRD': (3, 3),
    'SPEN': (3, 3), 'MSLO': (2, 1), 'FCOM': (2, 2), 'TSLA': (1, 2),
    # Fakes
    'WEAF': (3, 2), 'FACF': (3, 3), 'SYRF': (3, 3), 'SPEF': (3, 3),
    'DOMF': (2, 2),
    # Walls / mines / barrels — all 1×1
    'SBAG': (1, 1), 'CYCL': (1, 1), 'BRIK': (1, 1), 'BARB': (1, 1),
    'WOOD': (1, 1), 'FENC': (1, 1), 'MINV': (1, 1), 'MINP': (1, 1),
    'BARL': (1, 1), 'BRL3': (1, 1),
    # Ant mission
    'QUEE': (2, 1), 'LAR1': (1, 1), 'LAR2': (1, 1),
}

# IniNames to skip on the minimap (too small / too numerous to be useful)
_BUILDING_SKIP = {'SBAG', 'CYCL', 'BRIK', 'BARB', 'WOOD', 'FENC',
                  'MINV', 'MINP', 'BARL', 'BRL3'}

# ---------------------------------------------------------------------------
# Map / canvas constants
# ---------------------------------------------------------------------------
MAP_CELLS = 128
MAX_CANVAS = 720
MIN_VIEW = 48
VIEWPORT_PAD = 4
_PANEL = '#0b0b16'
_BG = '#05050c'
_ACCENT = '#ff5050'
_TEXT = '#c8c8c8'
_MUTED = '#a0a0c0'
_FONT = 'Consolas'

# Canvas symbols adapted from the radar's vehicle and structure artwork.
_AIRFIELD_PLANE = (
    (467, 18), (456, 20), (447, 26), (323, 136), (127, 66),
    (114, 62), (102, 62), (90, 66), (80, 74), (74, 84),
    (73, 95), (77, 106), (85, 115), (227, 227), (116, 336),
    (34, 319), (27, 318), (21, 321), (18, 328), (20, 335),
    (105, 403), (171, 487), (177, 493), (184, 494), (191, 490),
    (196, 483), (174, 395), (281, 282), (392, 426), (402, 435),
    (413, 439), (424, 438), (435, 431), (443, 421), (449, 410),
    (450, 398), (448, 385), (376, 192), (486, 73), (492, 64),
    (495, 54), (495, 44), (492, 34), (485, 26), (477, 20),
)

def _dish_curve(start, control1, control2, end, steps=24):
    """Sample the rounded half-bowl once; closing the polygon forms its open rim."""
    return tuple(tuple((1-t)**3 * start[j] + 3*(1-t)**2*t * control1[j]
                       + 3*(1-t)*t*t * control2[j] + t**3 * end[j]
                       for j in (0, 1)) for t in (i / steps for i in range(steps + 1)))


# Vector radar-dish silhouette based on the supplied reference.
_SATELLITE_DISHES = {
    'DOME': {                         # Just the rounded dish and northeast signal bars
        'bowl': _dish_curve((.18, .17), (-.31, .69), (.27, 1.24), (.79, .74)),
        'signal': (.50, .45), 'waves': (.18, .33), 'start': 0, 'extent': 90,
    },
}


def _map_markers(snapshot):
    """Convert decoded engine objects to the markers drawn by the canvas."""
    markers = {}
    for category, objects in snapshot.items():
        markers[category] = []
        for obj in objects or ():
            if obj.cell is None:
                continue
            cx, cy = obj.cell
            if category == 'buildings':
                if obj.ini_name in _BUILDING_SKIP or not (0 <= cx < MAP_CELLS and 0 <= cy < MAP_CELLS):
                    continue
            elif not (1 <= cx < MAP_CELLS - 1 and 1 <= cy < MAP_CELLS - 1):
                continue

            marker = {
                'cx': cx, 'cy': cy,
                'ini_name': obj.ini_name,
                'type_name': obj.type_name,
                'house_name': obj.house_name,
                'color_rgb': _PLAYER_COLOR_RGB.get(obj.house_color, _DEFAULT_COLOR),
            }
            if category == 'infantry':
                marker['lx'], marker['ly'] = obj.subcell
            if category == 'buildings':
                marker['w'], marker['h'] = _BUILDING_CELLS.get(obj.ini_name, (1, 1))
            markers[category].append(marker)
    return markers


class GameScanner:
    """Run the shared reader off the Tk thread and publish complete frames."""

    def __init__(self):
        self._condition = threading.Condition()
        self._stopping = False
        self._reset_id = 0
        self.frame = ([], [], [], "Waiting for the game...", None, 0)

    @property
    def status(self):
        return self.frame[3]

    def poll_loop(self):
        reader = SinglePlayerReader()
        applied_reset = 0
        try:
            while True:
                with self._condition:
                    if self._stopping:
                        break
                    reset_id = self._reset_id
                if reset_id != applied_reset:
                    reader.close()
                    applied_reset = reset_id

                try:
                    snapshot = reader.snapshot()
                    markers = _map_markers(snapshot)
                    vehicles, infantry, buildings = (
                        markers[category] for category in ('units', 'infantry', 'buildings'))
                    counts = (
                        f"{len(markers[category])} {label}"
                        for category, label in (('units', 'vehicles'), ('infantry', 'infantry'),
                                                ('buildings', 'buildings'))
                        if snapshot[category] is not None
                    )
                    status = '  '.join(counts) or "Waiting for object pools..."
                    frame = (vehicles, infantry, buildings, status, None, reader.generation)
                except SessionUnavailable as exc:
                    frame = ([], [], [], str(exc), None, reader.generation)
                except Exception as exc:
                    frame = ([], [], [], "Reader error", str(exc), reader.generation)

                with self._condition:
                    if self._stopping:
                        break
                    if reset_id != self._reset_id:
                        continue
                    self.frame = frame
                    delay = 0.5 if frame[4] is None else None
                    self._condition.wait_for(
                        lambda: self._stopping or reset_id != self._reset_id, timeout=delay)
        finally:
            reader.close()

    def request_reset(self):
        """Clear the published frame and have the worker reattach on its next scan."""
        with self._condition:
            self._reset_id += 1
            self.frame = ([], [], [], "Resetting scan...", None, self.frame[5])
            self._condition.notify()
            return self.frame

    def stop(self):
        with self._condition:
            self._stopping = True
            self._condition.notify()


# ---------------------------------------------------------------------------
# Radar GUI
# ---------------------------------------------------------------------------
class RadarWindow:
    REFRESH_MS = 500

    def __init__(self, root: tk.Tk):
        self.root = root
        self.scanner = GameScanner()
        self._size = min(MAX_CANVAS, max(360, root.winfo_screenheight() - 240),
                         max(360, root.winfo_screenwidth() - 36))
        self._extent = None
        self._viewport = None
        self._scan_gen = -1
        self._drawn_frame = None
        self._counts = {}
        self._count_widgets = {}
        self._marker_details = {}
        self._hover_position = None

        root.title("RA Radar (Single Player) | Read Only")
        root.resizable(False, False)
        root.configure(bg=_PANEL)
        self._build_ui()
        self._start_scanner()
        self._schedule_refresh()

    def _build_ui(self):
        top = tk.Frame(self.root, bg=_PANEL)
        top.pack(fill='x', padx=6, pady=3)
        tk.Label(top, text="RA Radar", font=(_FONT, 14, 'bold'),
                 fg=_ACCENT, bg=_PANEL).pack(side='left')
        tk.Button(top, text="Reset", command=self._reset,
                  font=(_FONT, 9, 'bold'), fg=_PANEL, bg=_ACCENT,
                  activebackground='#ff8080', relief='raised', padx=6).pack(side='right')
        self._status_var = tk.StringVar(value="Waiting for the game...")
        tk.Label(top, textvariable=self._status_var, font=(_FONT, 9),
                 fg=_TEXT, bg=_PANEL, anchor='w', justify='left',
                 wraplength=self._size - 210).pack(side='right', fill='x', expand=True, padx=8)

        self._counts_frame = tk.Frame(self.root, bg=_PANEL)
        self._counts_frame.pack(fill='x', padx=6, pady=(0, 2))
        for column in range(4):
            self._counts_frame.grid_columnconfigure(column, weight=1, uniform='houses')

        self.canvas = tk.Canvas(self.root, width=self._size, height=self._size,
                                bg=_BG, highlightthickness=1, highlightbackground='#303060')
        self.canvas.pack(padx=6, pady=4)
        self.canvas.bind('<Motion>', self._hover_marker)
        self.canvas.bind('<Leave>', self._leave_marker)
        self._draw_grid((0, 0, self._size / MAP_CELLS))

        legend = tk.Frame(self.root, bg=_PANEL)
        legend.pack(fill='x', padx=6, pady=(0, 4))
        tk.Label(legend, text="House colors  ■ vehicle  • infantry  □ building\n"
                 "Red dot = ore truck   Green dot = MCV   + = construction yard\n"
                 "Cross = refinery   Ring = war factory   Plane = airfield\n"
                 "Dish = radar dome   Satellite = Allied tech   Rocket = missile silo",
                 justify='left', wraplength=self._size, font=(_FONT, 9),
                 fg=_MUTED, bg=_PANEL).pack(side='left')

    def _start_scanner(self):
        threading.Thread(target=self.scanner.poll_loop, daemon=True, name='RAScanner').start()

    def _schedule_refresh(self):
        self.root.after(self.REFRESH_MS, self._refresh)

    def _refresh(self):
        frame = self.scanner.frame
        error = frame[4]
        if error:
            messagebox.showerror("Scanner error", error)
            self.on_close()
            return

        self._render_frame(frame)
        self._schedule_refresh()

    def _render_frame(self, frame):
        units, infantry, buildings, _, _, generation = frame
        mission_changed = generation != self._scan_gen
        if mission_changed:
            self._scan_gen = generation
            self._extent = None
        if mission_changed or self._drawn_frame is None or frame[:3] != self._drawn_frame[:3]:
            self._draw_map(units, infantry, buildings)
            self._update_counts(units, infantry, buildings)
        self._drawn_frame = frame
        self._show_status()

    def _reset(self):
        frame = self.scanner.request_reset()
        self._extent = None
        self._drawn_frame = None
        self._hover_position = None
        self._render_frame(frame)
        self._status_var.set(frame[3])

    def _fit_viewport(self, markers):
        if not markers:
            if self._extent is None:
                return 0, 0, self._size / MAP_CELLS
        else:
            bounds = (
                min(obj['cx'] for obj in markers), min(obj['cy'] for obj in markers),
                max(obj['cx'] + obj.get('w', 1) for obj in markers),
                max(obj['cy'] + obj.get('h', 1) for obj in markers),
            )
            if self._extent is not None:
                x0, y0, x1, y1 = self._extent
                bounds = (min(x0, bounds[0]), min(y0, bounds[1]),
                          max(x1, bounds[2]), max(y1, bounds[3]))
            self._extent = bounds

        x0, y0, x1, y1 = self._extent
        span = min(MAP_CELLS, max(MIN_VIEW, x1 - x0 + 2 * VIEWPORT_PAD,
                                  y1 - y0 + 2 * VIEWPORT_PAD))
        x = max(0, min(MAP_CELLS - span, (x0 + x1 - span) / 2))
        y = max(0, min(MAP_CELLS - span, (y0 + y1 - span) / 2))
        return x, y, self._size / span

    def _draw_grid(self, viewport):
        if viewport == self._viewport:
            return
        self._viewport = viewport
        vx, vy, scale = viewport
        self.canvas.delete('grid')
        for cell in range(0, MAP_CELLS + 1, 16):
            x, y = (cell - vx) * scale, (cell - vy) * scale
            if 0 <= x <= self._size:
                self.canvas.create_line(x, 0, x, self._size, fill='#15152e', tags='grid')
            if 0 <= y <= self._size:
                self.canvas.create_line(0, y, self._size, y, fill='#15152e', tags='grid')
        self.canvas.tag_lower('grid')

    def _draw_map(self, units, infantry, buildings):
        viewport = self._fit_viewport(units + infantry + buildings)
        self._draw_grid(viewport)
        self.canvas.delete('marker')
        self._marker_details.clear()
        vx, vy, scale = viewport
        building_symbols = {
            'FACT': self._draw_conyard, 'PROC': self._draw_refinery,
            'WEAP': self._draw_warfactory, 'AFLD': self._draw_airfield,
            'DOME': self._draw_radardome, 'ATEK': self._draw_allied_tech,
            'MSLO': self._draw_missile_silo,
        }

        for category, objects in (('building', buildings), ('vehicle', units), ('infantry', infantry)):
            for obj in objects:
                key = f"detail{len(self._marker_details)}"
                tags = ('marker', category, key)
                self._marker_details[key] = (
                    f"{obj['type_name']} | {obj['house_name']} | ({obj['cx']}, {obj['cy']})")
                x, y = (obj['cx'] - vx) * scale, (obj['cy'] - vy) * scale
                color, code = obj['color_rgb'], obj['ini_name']
                if category == 'building':
                    x1, y1 = x + obj['w'] * scale, y + obj['h'] * scale
                    symbol = building_symbols.get(code)
                    if symbol:
                        symbol(x, y, x1, y1, color, color, tags)
                    else:
                        self.canvas.create_rectangle(x, y, x1, y1, fill=color, outline=color,
                                                     stipple='gray50', tags=tags)
                        if x1 - x >= 17 and code != '?':
                            self.canvas.create_text(x + 1, y + 1, text=code, anchor='nw',
                                                    fill='#ffffff', font=(_FONT, 6), tags=tags)
                elif category == 'vehicle':
                    self._draw_vehicle(x + scale / 2, y + scale / 2, scale, color, code, tags)
                else:
                    r = max(1.5, scale * .4)
                    x += obj['lx'] * scale / 256
                    y += obj['ly'] * scale / 256
                    self.canvas.create_oval(x - r, y - r, x + r, y + r,
                                            fill=color, outline=color, tags=tags)

    def _draw_vehicle(self, x, y, scale, color, code, tags):
        half = scale * .55
        self.canvas.create_rectangle(x - half, y - half, x + half, y + half,
                                     fill=color, outline=color, tags=tags)
        dot = {'HARV': '#ff0000', 'MCV': '#00ff00'}.get(code)
        if dot:
            radius = max(2, scale * .3)
            self.canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                                    fill=dot, outline='#ffffff', tags=tags)

    def _update_counts(self, units, infantry, buildings):
        counts = {}
        for category, objects in (('vehicle', units), ('infantry', infantry), ('building', buildings)):
            for obj in objects:
                group = obj['house_name'], obj['color_rgb']
                kind = 'truck' if category == 'vehicle' and obj['ini_name'] == 'HARV' else category
                counts.setdefault(group, Counter())[kind] += 1
        if counts == self._counts:
            return
        for group in self._count_widgets.keys() - counts.keys():
            self._count_widgets.pop(group)[0].destroy()

        for index, (group, totals) in enumerate(sorted(counts.items())):
            name, color = group
            text = (f"{totals['truck']}  ■{totals['vehicle']}  "
                    f"•{totals['infantry']}  □{totals['building']}")
            if group not in self._count_widgets:
                card = tk.Frame(self._counts_frame, bg=_PANEL)
                tk.Label(card, text=name, anchor='w', bg=_PANEL, fg=color,
                         font=(_FONT, 9, 'bold'), wraplength=self._size // 4 - 8,
                         justify='left').pack(fill='x')
                line = tk.Frame(card, bg=_PANEL)
                line.pack(anchor='w')
                icon = tk.Canvas(line, width=14, height=16, bg=_PANEL, highlightthickness=0)
                icon.pack(side='left')
                icon.create_rectangle(2, 3, 12, 13, fill=color, outline=color)
                icon.create_oval(5, 6, 9, 10, fill='#ff0000', outline='#ffffff')
                label = tk.Label(line, bg=_PANEL, fg=color, font=(_FONT, 9, 'bold'))
                label.pack(side='left')
                self._count_widgets[group] = card, label
            card, label = self._count_widgets[group]
            label.configure(text=text)
            row, column = divmod(index, 4)
            card.grid(row=row, column=column, sticky='nw', padx=(0, 4), pady=(0, 2))
        self._counts = counts

    def _hover_marker(self, event):
        self._hover_position = event.x, event.y
        self._show_status()

    def _leave_marker(self, _event):
        self._hover_position = None
        self._show_status()

    def _show_status(self):
        if self._hover_position is not None:
            x, y = self._hover_position
            for item in reversed(self.canvas.find_overlapping(x, y, x + 1, y + 1)):
                for tag in self.canvas.gettags(item):
                    if tag in self._marker_details:
                        self._status_var.set(self._marker_details[tag])
                        return
        self._status_var.set(self.scanner.status)

    def _draw_refinery(self, x0, y0, x1, y1, col, outline, tags):
        """Left-shifted cross — solid outer boundary, shaded fill, no internal lines:
            .#.   top arm = center column
            ###   middle arm = full width
            #..   bottom arm = LEFT column"""
        t, u = (x1 - x0) / 3.0, (y1 - y0) / 3.0
        pts = [x0 + t, y0,  x0 + 2 * t, y0,  x0 + 2 * t, y0 + u,  x1, y0 + u,
               x1, y0 + 2 * u,  x0 + t, y0 + 2 * u,  x0 + t, y1,  x0, y1,
               x0, y0 + u,  x0 + t, y0 + u]
        self.canvas.create_polygon(pts, fill=col, stipple="gray50", outline=outline,
                                   width=1, tags=tags)

    def _draw_warfactory(self, x0, y0, x1, y1, col, outline, tags):
        """Ring ###/#.#/### — shaded band, solid outer + center-hole boundaries, hollow center."""
        t, u = (x1 - x0) / 3.0, (y1 - y0) / 3.0
        self.canvas.create_rectangle(x0, y0, x1, y1, fill=col, stipple="gray50",
                                     outline=outline, width=1, tags=tags)
        self.canvas.create_rectangle(x0 + t, y0 + u, x1 - t, y1 - u, fill=_BG,
                                     outline=outline, width=1, tags=tags)

    def _draw_conyard(self, x0, y0, x1, y1, col, outline, tags):
        """Construction Yard — a symmetric cross (+) filling the 3x3 footprint, shaded
        like the other buildings so the most important building is easy to spot."""
        t, u = (x1 - x0) / 3.0, (y1 - y0) / 3.0
        pts = [x0 + t, y0, x0 + 2 * t, y0, x0 + 2 * t, y0 + u, x1, y0 + u,
               x1, y0 + 2 * u, x0 + 2 * t, y0 + 2 * u, x0 + 2 * t, y1, x0 + t, y1,
               x0 + t, y0 + 2 * u, x0, y0 + 2 * u, x0, y0 + u, x0 + t, y0 + u]
        self.canvas.create_polygon(pts, fill=col, stipple="gray50", outline=outline,
                                   width=1, tags=tags)

    def _draw_airfield(self, x0, y0, x1, y1, col, outline, tags):
        """Airfield with the supplied northeast-facing outlined plane icon."""
        self.canvas.create_rectangle(x0, y0, x1, y1, fill=col, stipple="gray50",
                                     outline=outline, width=1, tags=tags)
        w, h = x1 - x0, y1 - y0
        size = min(w, h) * 0.86       # keep the square icon's aspect ratio in a 3x2 footprint
        left, top = x0 + (w - size) / 2, y0 + (h - size) / 2
        plane = [value for px, py in _AIRFIELD_PLANE
                 for value in (left + px * size / 512, top + py * size / 512)]
        self.canvas.create_polygon(plane, fill="#f0f0f5", outline="#101018",
                                   width=max(1, size * 36 / 512),
                                   joinstyle="round", tags=tags)

    def _draw_radardome(self, x0, y0, x1, y1, col, outline, tags):
        """Radar dome: only the dish and curved signal bars from the reference."""
        self._draw_satellite_dish(x0, y0, x1, y1, col, outline, tags, 'DOME')

    def _draw_missile_silo(self, x0, y0, x1, y1, col, outline, tags):
        """Missile silo: northeast-facing rocket with swept fins and exhaust."""
        self.canvas.create_rectangle(x0, y0, x1, y1, fill=col, stipple='gray50',
                                     outline=outline, width=1, tags=tags)
        w, h = x1 - x0, y1 - y0
        size = min(w, h) * .86
        left, top = x0 + (w - size) / 2, y0 + (h - size) / 2
        light, dark = '#f0f0f5', '#101018'
        stroke = max(1, size * .045)

        def points(vertices):
            return [value for x, y in vertices
                    for value in (left + x * size, top + y * size)]

        # Exhaust and fins sit behind the pointed body; broad shapes survive zoom-out.
        for vertices in (
                ((.25, .64), (.36, .75), (.29, .85), (.08, .94), (.16, .73)),
                ((.47, .32), (.26, .37), (.10, .58), (.32, .57)),
                ((.68, .53), (.63, .74), (.42, .90), (.43, .68)),
                ((.27, .54), (.46, .73), (.39, .80), (.20, .61)),
                ((.26, .53), (.61, .18), (.70, .12), (.80, .09), (.92, .08),
                 (.91, .20), (.88, .30), (.82, .39), (.47, .74))):
            self.canvas.create_polygon(points(vertices), fill=light, outline=dark,
                                       width=stroke, joinstyle='round', tags=tags)
        if size >= 18:               # omit the window when only a few pixels wide
            cx, cy = points(((.66, .34),))
            radius = size * .085
            self.canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                                    fill=col, outline=dark, width=stroke, tags=tags)

    def _draw_allied_tech(self, x0, y0, x1, y1, col, outline, tags):
        """Allied tech center: satellite body, two solar-panel wings, and antenna."""
        self.canvas.create_rectangle(x0, y0, x1, y1, fill=col, stipple='gray50',
                                     outline=outline, width=1, tags=tags)
        w, h = x1 - x0, y1 - y0
        size = min(w, h) * .86
        left, top = x0 + (w - size) / 2, y0 + (h - size) / 2
        light, dark = '#f0f0f5', '#101018'
        stroke = max(1, size * .035)

        def points(vertices):
            return [value for x, y in vertices
                    for value in (left + x * size, top + y * size)]

        # Connecting struts are behind the body and the two separate solar arrays.
        for vertices in (((.18, .53), (.82, .53)), ((.50, .35), (.64, .22))):
            self.canvas.create_line(points(vertices), fill=dark, width=stroke * 3,
                                    capstyle='round', tags=tags)
            self.canvas.create_line(points(vertices), fill=light, width=stroke,
                                    capstyle='round', tags=tags)
        for xa, xb in ((.04, .32), (.68, .96)):
            self.canvas.create_polygon(points(((xa, .38), (xb, .38), (xb, .71), (xa, .71))),
                                       fill=light, outline=dark, width=stroke, tags=tags)
            if size >= 18:           # one panel divider; omit fine detail when zoomed out
                self.canvas.create_line(points((((xa + xb) / 2, .38), ((xa + xb) / 2, .71))),
                                        fill=dark, width=stroke, tags=tags)
        self.canvas.create_polygon(points(((.44, .67), (.56, .67), (.58, .79), (.42, .79))),
                                   fill=light, outline=dark, width=stroke, tags=tags)
        body = ((.42, .33), (.58, .33), (.62, .38), (.62, .64),
                (.58, .69), (.42, .69), (.38, .64), (.38, .38))
        self.canvas.create_polygon(points(body), fill=light, outline=dark,
                                   width=stroke, joinstyle='round', tags=tags)
        fx, fy = points(((.64, .22),))
        radius = max(1, size * .045)
        self.canvas.create_oval(fx - radius, fy - radius, fx + radius, fy + radius,
                                fill=light, outline=dark, width=stroke, tags=tags)
        for fraction in ((.11, .18) if size >= 18 else (.16,)):
            radius = size * fraction
            self.canvas.create_arc(fx - radius, fy - radius, fx + radius, fy + radius,
                                   start=0, extent=90, style='arc', outline=light,
                                   width=stroke, tags=tags)

    def _draw_satellite_dish(self, x0, y0, x1, y1, col, outline, tags, code):
        """Draw the bowl and signal bars without a stand or receiver hardware."""
        self.canvas.create_rectangle(x0, y0, x1, y1, fill=col, stipple='gray50',
                                     outline=outline, width=1, tags=tags)
        w, h = x1 - x0, y1 - y0
        size = min(w, h) * .86
        left, top = x0 + (w - size) / 2, y0 + (h - size) / 2
        shape = _SATELLITE_DISHES[code]
        light, dark = '#f0f0f5', '#101018'
        stroke = max(1, size * .035)

        def points(vertices):
            return [value for x, y in vertices
                    for value in (left + x * size, top + y * size)]

        self.canvas.create_polygon(points(shape['bowl']), fill=light, outline=dark,
                                   width=stroke, joinstyle='round', tags=tags)
        fx, fy = points((shape['signal'],))
        waves = shape['waves'] if size >= 18 else shape['waves'][-1:]
        for fraction in waves:
            radius = fraction * size
            self.canvas.create_arc(fx - radius, fy - radius, fx + radius, fy + radius,
                                   start=shape['start'], extent=shape['extent'], style='arc',
                                   outline=light, width=stroke, tags=tags)


    def on_close(self):
        self.scanner.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    app  = RadarWindow(root)
    root.protocol('WM_DELETE_WINDOW', app.on_close)
    root.mainloop()


if __name__ == '__main__':
    main()
