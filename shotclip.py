#!/usr/bin/env python3
"""shotclip — a Lightshot-style screenshot tool for Ubuntu (GNOME, Wayland or X11).

Run it (ideally from a keyboard shortcut): the screen freezes, you drag a region,
annotate it with the toolbar, then copy (Ctrl+C) or save (Ctrl+S).
"""
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlparse

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("PangoCairo", "1.0")
gi.require_foreign("cairo")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango, PangoCairo  # noqa: E402
import cairo  # noqa: E402

APP_ID = "io.local.shotclip"
CONFIG_PATH = os.path.join(GLib.get_user_config_dir(), "shotclip", "config.json")
DEFAULT_CONFIG = {
    "color": [1.0, 0.0, 0.0],
    "width": 3,
    "save_dir": GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES) or os.path.expanduser("~"),
    "palette": [[1, 0, 0], [1, 0.84, 0], [0.13, 0.75, 0.2], [0.1, 0.45, 1], [1, 0, 1], [0, 0, 0], [1, 1, 1]],
}

BTN = 28          # toolbar button size (logical px)
PAD = 3           # toolbar inner padding
HANDLE = 7        # resize handle size
DIM = 0.45        # darkness outside the selection

V_TOOLS = ["pen", "line", "arrow", "rect", "marker", "text", "color", "undo"]
H_TOOLS = ["copy", "save", "close"]
TIPS = {
    "pen": "Pen", "line": "Line", "arrow": "Arrow", "rect": "Rectangle", "marker": "Marker",
    "text": "Text", "color": "Color", "undo": "Undo (Ctrl+Z)",
    "copy": "Copy (Ctrl+C)", "save": "Save (Ctrl+S)", "close": "Close (Esc)",
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


# --------------------------------------------------------------------------- capture

def capture_portal(done):
    """Ask xdg-desktop-portal for a full-desktop screenshot without UI. done(path|None)."""
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    token = "shotclip%d_%d" % (os.getpid(), int(time.time() * 1000) % 100000)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    req_path = "/org/freedesktop/portal/desktop/request/%s/%s" % (sender, token)
    state = {}

    def on_response(_conn, _sender, _path, _iface, _sig, params):
        bus.signal_unsubscribe(state["sub"])
        code, results = params.unpack()
        uri = results.get("uri") if code == 0 else None
        done(unquote(urlparse(uri).path) if uri else None)

    state["sub"] = bus.signal_subscribe(
        "org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request", "Response",
        req_path, None, Gio.DBusSignalFlags.NO_MATCH_RULE, on_response)
    try:
        bus.call_sync(
            "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.Screenshot", "Screenshot",
            GLib.Variant("(sa{sv})", ("", {
                "handle_token": GLib.Variant("s", token),
                "interactive": GLib.Variant("b", False),
            })),
            GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, -1, None)
    except GLib.Error as e:
        bus.signal_unsubscribe(state["sub"])
        print("portal screenshot failed:", e.message, file=sys.stderr)
        done(None)


def capture_x11():
    root = Gdk.get_default_root_window()
    return Gdk.pixbuf_get_from_window(root, 0, 0, root.get_width(), root.get_height())


def pixbuf_to_surface(pb):
    surf = cairo.ImageSurface(cairo.FORMAT_RGB24, pb.get_width(), pb.get_height())
    cr = cairo.Context(surf)
    Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
    cr.paint()
    return surf


# --------------------------------------------------------------------------- drawing helpers

def rounded_rect(cr, x, y, w, h, r):
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def arrow_path(cr, x0, y0, x1, y1, w):
    ang = math.atan2(y1 - y0, x1 - x0)
    head = max(14, w * 5)
    bx, by = x1 - head * 0.8 * math.cos(ang), y1 - head * 0.8 * math.sin(ang)
    cr.set_line_width(w)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.move_to(x0, y0)
    cr.line_to(bx, by)
    cr.stroke()
    spread = math.radians(25)
    cr.move_to(x1, y1)
    cr.line_to(x1 - head * math.cos(ang - spread), y1 - head * math.sin(ang - spread))
    cr.line_to(x1 - head * math.cos(ang + spread), y1 - head * math.sin(ang + spread))
    cr.close_path()
    cr.fill()


def text_layout(cr, text, width):
    layout = PangoCairo.create_layout(cr)
    layout.set_font_description(Pango.FontDescription("Sans Bold %d" % (10 + width * 2)))
    layout.set_text(text, -1)
    return layout


def draw_shape(cr, s, caret=False):
    r, g, b = s["color"]
    w = s["width"]
    k = s["kind"]
    pts = s["pts"]
    cr.save()
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    if k == "marker":
        cr.set_source_rgba(r, g, b, 0.4)
        cr.set_line_width(w * 5 + 6)
        cr.set_line_cap(cairo.LINE_CAP_SQUARE)
        cr.set_operator(cairo.OPERATOR_MULTIPLY)
    else:
        cr.set_source_rgb(r, g, b)
        cr.set_line_width(w)
    if k in ("pen", "marker") and pts:
        cr.move_to(*pts[0])
        for p in pts[1:]:
            cr.line_to(*p)
        if len(pts) == 1:
            cr.rel_line_to(0.1, 0)
        cr.stroke()
    elif k == "line":
        cr.move_to(*pts[0])
        cr.line_to(*pts[-1])
        cr.stroke()
    elif k == "arrow":
        (x0, y0), (x1, y1) = pts[0], pts[-1]
        if (x0, y0) != (x1, y1):
            arrow_path(cr, x0, y0, x1, y1, w)
    elif k == "rect":
        (x0, y0), (x1, y1) = pts[0], pts[-1]
        cr.set_line_join(cairo.LINE_JOIN_MITER)
        cr.rectangle(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        cr.stroke()
    elif k == "text":
        x, y = pts[0]
        layout = text_layout(cr, s["text"] or " ", w)
        tw, th = layout.get_pixel_size()
        if caret:
            cr.save()
            cr.set_source_rgba(1, 1, 1, 0.9)
            cr.set_line_width(1)
            cr.set_dash([4, 3])
            cr.rectangle(x - 3.5, y - 2.5, max(tw, 8) + 8, th + 5)
            cr.stroke()
            cr.restore()
        cr.move_to(x, y)
        PangoCairo.show_layout(cr, layout)
        if caret:
            line = layout.get_line_count() - 1
            last = s["text"].split("\n")[-1]
            lw = text_layout(cr, last, w).get_pixel_size()[0] if last else 0
            lh = th / max(1, layout.get_line_count())
            cr.rectangle(x + lw + 1, y + line * lh + 2, 2, lh - 4)
            cr.fill()
    cr.restore()


def draw_icon(cr, name, x, y, size, color):
    """Simple vector icons drawn in the button's box."""
    c = x + size / 2
    m = y + size / 2
    u = size / 28.0
    cr.save()
    cr.set_source_rgb(0.18, 0.18, 0.18)
    cr.set_line_width(1.8 * u)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    if name == "pen":
        cr.move_to(c - 7 * u, m + 7 * u); cr.line_to(c + 5 * u, m - 5 * u); cr.line_to(c + 7 * u, m - 3 * u)
        cr.line_to(c - 5 * u, m + 9 * u); cr.line_to(c - 8 * u, m + 9 * u); cr.close_path(); cr.stroke()
    elif name == "line":
        cr.move_to(c - 7 * u, m + 7 * u); cr.line_to(c + 7 * u, m - 7 * u); cr.stroke()
    elif name == "arrow":
        arrow_path(cr, c - 7 * u, m + 7 * u, c + 7 * u, m - 7 * u, 1.8 * u)
    elif name == "rect":
        cr.rectangle(c - 7 * u, m - 5 * u, 14 * u, 10 * u); cr.stroke()
    elif name == "marker":
        cr.set_source_rgba(1, 0.85, 0, 0.9); cr.rectangle(c - 8 * u, m + 2 * u, 16 * u, 5 * u); cr.fill()
        cr.set_source_rgb(0.18, 0.18, 0.18)
        cr.move_to(c - 3 * u, m + 1 * u); cr.line_to(c + 4 * u, m - 8 * u); cr.line_to(c + 7 * u, m - 5 * u)
        cr.line_to(c + 1 * u, m + 2 * u); cr.close_path(); cr.stroke()
    elif name == "text":
        cr.set_line_width(2.4 * u)
        cr.move_to(c - 7 * u, m - 7 * u); cr.line_to(c + 7 * u, m - 7 * u); cr.stroke()
        cr.move_to(c, m - 7 * u); cr.line_to(c, m + 8 * u); cr.stroke()
    elif name == "color":
        cr.set_source_rgb(*color); cr.arc(c, m, 7 * u, 0, 2 * math.pi); cr.fill_preserve()
        cr.set_source_rgb(0.3, 0.3, 0.3); cr.set_line_width(1 * u); cr.stroke()
    elif name == "undo":
        cr.arc(c + 1 * u, m + 1 * u, 6 * u, math.pi * 1.05, math.pi * 0.6); cr.stroke()
        cr.move_to(c - 9 * u, m - 3 * u); cr.line_to(c - 5 * u, m + 2 * u); cr.line_to(c - 1 * u, m - 3 * u); cr.stroke()
    elif name == "copy":
        cr.rectangle(c - 6 * u, m - 3 * u, 10 * u, 11 * u); cr.stroke()
        cr.move_to(c - 2 * u, m - 6 * u); cr.line_to(c - 2 * u, m - 8 * u); cr.line_to(c + 8 * u, m - 8 * u)
        cr.line_to(c + 8 * u, m + 4 * u); cr.line_to(c + 6 * u, m + 4 * u); cr.stroke()
    elif name == "save":
        cr.move_to(c - 7 * u, m - 8 * u); cr.line_to(c + 5 * u, m - 8 * u); cr.line_to(c + 8 * u, m - 5 * u)
        cr.line_to(c + 8 * u, m + 8 * u); cr.line_to(c - 7 * u, m + 8 * u); cr.close_path(); cr.stroke()
        cr.rectangle(c - 3 * u, m - 8 * u, 7 * u, 5 * u); cr.stroke()
        cr.rectangle(c - 4 * u, m + 2 * u, 9 * u, 6 * u); cr.stroke()
    elif name == "close":
        cr.set_line_width(2.2 * u)
        cr.move_to(c - 6 * u, m - 6 * u); cr.line_to(c + 6 * u, m + 6 * u)
        cr.move_to(c + 6 * u, m - 6 * u); cr.line_to(c - 6 * u, m + 6 * u); cr.stroke()
    cr.restore()


# --------------------------------------------------------------------------- overlay

class Overlay(Gtk.Window):
    """One fullscreen frozen-screen window per monitor."""

    def __init__(self, app, mon_index, geom):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.app = app
        self.geom = geom
        # output resolution: the monitor's real pixel density, never above the captured image's
        mon_scale = Gdk.Display.get_default().get_monitor(mon_index).get_scale_factor()
        self.out_scale = min(app.img_scale, float(mon_scale))
        self.set_application(app)
        self.set_title("shotclip")
        self.set_decorated(False)
        self.set_skip_taskbar_hint(True)
        self.set_keep_above(True)
        self.set_app_paintable(True)
        self.area = Gtk.DrawingArea()
        self.area.set_can_focus(True)
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                             | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.SCROLL_MASK
                             | Gdk.EventMask.SMOOTH_SCROLL_MASK | Gdk.EventMask.KEY_PRESS_MASK)
        self.add(self.area)
        self.area.connect("draw", self.on_draw)
        self.area.connect("button-press-event", self.on_press)
        self.area.connect("button-release-event", self.on_release)
        self.area.connect("motion-notify-event", self.on_motion)
        self.area.connect("scroll-event", self.on_scroll)
        self.connect("key-press-event", self.on_key)
        self.connect("delete-event", lambda *a: self.app.quit_all())

        self.sel = None           # (x0, y0, x1, y1), normalized, monitor-local logical px
        self.mode = None          # selecting | moving | resizing | drawing
        self.drag_from = None
        self.sel_at_drag = None
        self.handle = None
        self.shapes = []
        self.cur = None           # shape being drawn
        self.text = None          # text shape being edited
        self.mouse = (0, 0)
        self.hover = None
        self.width_hint_until = 0

        self.set_default_size(geom.width, geom.height)
        self.move(geom.x, geom.y)
        self.fullscreen_on_monitor(self.get_screen(), mon_index)
        self.realize()
        self._set_cursor("crosshair")

    # ---- geometry helpers
    def _set_cursor(self, name):
        win = self.get_window()
        if win:
            win.set_cursor(Gdk.Cursor.new_from_name(self.get_display(), name))

    def has_sel(self):
        return self.sel is not None and (self.sel[2] - self.sel[0]) >= 2 and (self.sel[3] - self.sel[1]) >= 2

    def handles(self):
        x0, y0, x1, y1 = self.sel
        xm, ym = (x0 + x1) / 2, (y0 + y1) / 2
        return {"nw": (x0, y0), "n": (xm, y0), "ne": (x1, y0), "e": (x1, ym),
                "se": (x1, y1), "s": (xm, y1), "sw": (x0, y1), "w": (x0, ym)}

    def toolbar_buttons(self):
        """[(name, x, y)] for both toolbars, positioned like Lightshot (right side + bottom)."""
        if not self.has_sel() or self.mode == "selecting":
            return []
        W, H = self.geom.width, self.geom.height
        x0, y0, x1, y1 = self.sel
        vh = len(V_TOOLS) * BTN + 2 * PAD
        hw = len(H_TOOLS) * BTN + 2 * PAD
        # vertical bar: right of selection, bottom-aligned; falls back to left / inside
        vx = x1 + 6
        if vx + BTN + 2 * PAD > W:
            vx = x0 - 6 - BTN - 2 * PAD
            if vx < 0:
                vx = x1 - BTN - 2 * PAD - 6
        vy = min(max(0, y1 - vh), H - vh)
        # horizontal bar: below selection, right-aligned; falls back to above / inside
        hx = max(0, x1 - hw)
        hy = y1 + 6
        if hy + BTN + 2 * PAD > H:
            hy = y0 - 6 - BTN - 2 * PAD
            if hy < 0:
                hy = y1 - BTN - 2 * PAD - 6
                hx = max(0, vx - hw - 6) if vx > x0 else hx
        out = [(n, vx + PAD, vy + PAD + i * BTN) for i, n in enumerate(V_TOOLS)]
        out += [(n, hx + PAD + i * BTN, hy + PAD) for i, n in enumerate(H_TOOLS)]
        return out

    def button_at(self, x, y):
        for n, bx, by in self.toolbar_buttons():
            if bx <= x < bx + BTN and by <= y < by + BTN:
                return n
        return None

    def handle_at(self, x, y):
        if not self.has_sel():
            return None
        for k, (hx, hy) in self.handles().items():
            if abs(x - hx) <= HANDLE and abs(y - hy) <= HANDLE:
                return k
        return None

    def inside_sel(self, x, y):
        return self.has_sel() and self.sel[0] <= x <= self.sel[2] and self.sel[1] <= y <= self.sel[3]

    def clamp(self, x, y):
        return (min(max(x, 0), self.geom.width), min(max(y, 0), self.geom.height))

    # ---- painting
    def paint_background(self, cr):
        s = self.app.img_scale
        cr.save()
        cr.scale(1 / s, 1 / s)
        cr.set_source_surface(self.app.image, -self.geom.x * s, -self.geom.y * s)
        cr.get_source().set_filter(cairo.FILTER_GOOD)
        cr.paint()
        cr.restore()

    def paint_shapes(self, cr, with_caret=False):
        for s in self.shapes:
            draw_shape(cr, s)
        if self.cur:
            draw_shape(cr, self.cur)
        if self.text:
            draw_shape(cr, self.text, caret=with_caret)

    def on_draw(self, _w, cr):
        W, H = self.geom.width, self.geom.height
        self.paint_background(cr)
        if not self.has_sel():
            cr.set_source_rgba(0, 0, 0, DIM)
            cr.paint()
            if self.app.active is self or self.app.active is None:
                self.draw_label(cr, "Select an area  ·  Esc to cancel", self.mouse[0] + 16, self.mouse[1] + 16)
            return
        x0, y0, x1, y1 = self.sel
        # dim outside
        cr.set_source_rgba(0, 0, 0, DIM)
        cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
        cr.rectangle(0, 0, W, H)
        cr.rectangle(x0, y0, x1 - x0, y1 - y0)
        cr.fill()
        cr.set_fill_rule(cairo.FILL_RULE_WINDING)
        # annotations, clipped to selection
        cr.save()
        cr.rectangle(x0, y0, x1 - x0, y1 - y0)
        cr.clip()
        self.paint_shapes(cr, with_caret=True)
        cr.restore()
        # dashed border
        cr.set_line_width(1)
        cr.set_source_rgb(1, 1, 1)
        cr.rectangle(x0 + 0.5, y0 + 0.5, x1 - x0 - 1, y1 - y0 - 1)
        cr.stroke()
        cr.set_source_rgb(0, 0, 0)
        cr.set_dash([4, 4])
        cr.rectangle(x0 + 0.5, y0 + 0.5, x1 - x0 - 1, y1 - y0 - 1)
        cr.stroke()
        cr.set_dash([])
        # handles
        if self.app.tool is None or self.mode in ("selecting", "resizing"):
            for hx, hy in self.handles().values():
                cr.rectangle(hx - 3, hy - 3, 6, 6)
                cr.set_source_rgb(1, 1, 1)
                cr.fill_preserve()
                cr.set_source_rgb(0, 0, 0)
                cr.set_line_width(1)
                cr.stroke()
        # size label (top-left, above selection)
        s = self.out_scale
        label = "%d × %d" % (round((x1 - x0) * s), round((y1 - y0) * s))
        ly = y0 - 24 if y0 >= 24 else y0 + 4
        self.draw_label(cr, label, x0, ly)
        # toolbars
        self.draw_toolbars(cr)
        if time.time() < self.width_hint_until and self.app.tool:
            self.draw_width_hint(cr)

    def draw_label(self, cr, text, x, y):
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription("Sans 9"))
        layout.set_text(text, -1)
        tw, th = layout.get_pixel_size()
        x = min(x, self.geom.width - tw - 10)
        y = min(y, self.geom.height - th - 6)
        rounded_rect(cr, x, y, tw + 10, th + 6, 3)
        cr.set_source_rgba(0, 0, 0, 0.75)
        cr.fill()
        cr.set_source_rgb(1, 1, 1)
        cr.move_to(x + 5, y + 3)
        PangoCairo.show_layout(cr, layout)

    def draw_toolbars(self, cr):
        btns = self.toolbar_buttons()
        if not btns:
            return
        # backgrounds: group by bar
        for group in (btns[:len(V_TOOLS)], btns[len(V_TOOLS):]):
            xs = [b[1] for b in group]
            ys = [b[2] for b in group]
            bx, by = min(xs) - PAD, min(ys) - PAD
            bw, bh = max(xs) + BTN + PAD - bx, max(ys) + BTN + PAD - by
            rounded_rect(cr, bx, by, bw, bh, 4)
            cr.set_source_rgba(0.96, 0.96, 0.96, 0.97)
            cr.fill_preserve()
            cr.set_source_rgba(0, 0, 0, 0.35)
            cr.set_line_width(1)
            cr.stroke()
        for name, bx, by in btns:
            if name == self.app.tool or name == self.hover:
                rounded_rect(cr, bx + 1, by + 1, BTN - 2, BTN - 2, 3)
                cr.set_source_rgba(0.2, 0.5, 1, 0.28 if name == self.app.tool else 0.14)
                cr.fill()
            draw_icon(cr, name, bx, by, BTN, self.app.color)
        if self.hover and self.mode is None:
            for name, bx, by in btns:
                if name == self.hover:
                    if name in H_TOOLS:   # under the horizontal bar, so it never hides a button
                        self.draw_label(cr, TIPS[name], bx, by + BTN + PAD + 4)
                    else:
                        self.draw_label(cr, TIPS[name], bx + BTN + PAD + 6, by + 4)

    def draw_width_hint(self, cr):
        x, y = self.mouse
        w = self.app.width * (5 if self.app.tool == "marker" else 1)
        cr.arc(x, y, max(1, w / 2), 0, 2 * math.pi)
        cr.set_source_rgba(*self.app.color, 0.8)
        cr.fill()
        self.draw_label(cr, "%d px" % self.app.width, x + 14, y + 10)

    # ---- export
    def render_selection(self):
        self.commit_text()
        x0, y0, x1, y1 = [round(v) for v in self.sel]
        s = self.out_scale
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, max(1, round((x1 - x0) * s)), max(1, round((y1 - y0) * s)))
        cr = cairo.Context(surf)
        cr.scale(s, s)
        cr.translate(-x0, -y0)
        self.paint_background(cr)
        self.paint_shapes(cr)
        return surf

    # ---- text tool
    def commit_text(self):
        if self.text:
            if self.text["text"].strip():
                self.shapes.append(self.text)
            self.text = None
            self.queue_draw()

    # ---- events
    def on_press(self, _w, ev):
        if ev.type != Gdk.EventType.BUTTON_PRESS:
            return True
        x, y = ev.x, ev.y
        self.app.claim(self)
        if ev.button == 3:            # right click: drop tool / cancel
            if self.text:
                self.text = None
            elif self.app.tool:
                self.app.tool = None
            else:
                self.app.quit_all()
            self.queue_draw()
            return True
        if ev.button != 1:
            return True
        btn = self.button_at(x, y)
        if btn:
            self.app.on_button(self, btn)
            return True
        if self.text:
            self.commit_text()
            if self.app.tool == "text" and self.inside_sel(x, y):
                pass  # fall through: start a new text box
            else:
                return True
        tool = self.app.tool
        if not self.has_sel():
            self.mode = "selecting"
            self.drag_from = (x, y)
            self.sel = (x, y, x, y)
        elif tool and self.inside_sel(x, y):
            col = tuple(self.app.color)
            if tool == "text":
                self.text = {"kind": "text", "pts": [(x, y)], "color": col, "width": self.app.width, "text": ""}
            else:
                self.cur = {"kind": tool, "pts": [(x, y)], "color": col, "width": self.app.width}
                self.mode = "drawing"
        elif self.handle_at(x, y):
            self.mode = "resizing"
            self.handle = self.handle_at(x, y)
            self.sel_at_drag = self.sel
            self.drag_from = (x, y)
        elif self.inside_sel(x, y):
            self.mode = "moving"
            self.sel_at_drag = self.sel
            self.drag_from = (x, y)
        else:
            self.mode = "selecting"
            self.drag_from = (x, y)
            self.sel = (x, y, x, y)
        self.queue_draw()
        return True

    def on_motion(self, _w, ev):
        x, y = self.clamp(ev.x, ev.y)
        self.mouse = (x, y)
        if self.mode == "selecting":
            fx, fy = self.drag_from
            self.sel = (min(fx, x), min(fy, y), max(fx, x), max(fy, y))
        elif self.mode == "moving":
            sx0, sy0, sx1, sy1 = self.sel_at_drag
            dx = min(max(x - self.drag_from[0], -sx0), self.geom.width - sx1)
            dy = min(max(y - self.drag_from[1], -sy0), self.geom.height - sy1)
            self.sel = (sx0 + dx, sy0 + dy, sx1 + dx, sy1 + dy)
        elif self.mode == "resizing":
            x0, y0, x1, y1 = self.sel_at_drag
            h = self.handle
            if "w" in h:
                x0 = x
            if "e" in h:
                x1 = x
            if "n" in h:
                y0 = y
            if "s" in h:
                y1 = y
            self.sel = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        elif self.mode == "drawing":
            if self.cur["kind"] in ("pen", "marker"):
                self.cur["pts"].append((x, y))
            else:
                if ev.state & Gdk.ModifierType.SHIFT_MASK and self.cur["kind"] in ("line", "arrow"):
                    x, y = self._snap45(self.cur["pts"][0], (x, y))
                self.cur["pts"][1:] = [(x, y)]
        else:
            self.hover = self.button_at(x, y)
            self._update_cursor(x, y)
        self.queue_draw()
        return True

    @staticmethod
    def _snap45(p0, p1):
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        ang = round(math.atan2(dy, dx) / (math.pi / 4)) * (math.pi / 4)
        d = math.hypot(dx, dy)
        return p0[0] + d * math.cos(ang), p0[1] + d * math.sin(ang)

    def _update_cursor(self, x, y):
        if self.hover:
            name = "default"
        elif not self.has_sel():
            name = "crosshair"
        elif self.app.tool and self.inside_sel(x, y):
            name = "text" if self.app.tool == "text" else "crosshair"
        else:
            h = self.handle_at(x, y)
            if h:
                name = {"nw": "nw-resize", "se": "se-resize", "ne": "ne-resize", "sw": "sw-resize",
                        "n": "n-resize", "s": "s-resize", "e": "e-resize", "w": "w-resize"}[h]
            elif self.inside_sel(x, y):
                name = "move"
            else:
                name = "crosshair"
        self._set_cursor(name)

    def on_release(self, _w, ev):
        if ev.button != 1:
            return True
        if self.mode == "drawing" and self.cur:
            self.shapes.append(self.cur)
            self.cur = None
        if self.mode == "selecting" and not self.has_sel():
            self.sel = None
        self.mode = None
        self.area.grab_focus()
        self.queue_draw()
        return True

    def on_scroll(self, _w, ev):
        if not self.app.tool:
            return False
        ok, dx, dy = ev.get_scroll_deltas()
        if ev.direction == Gdk.ScrollDirection.UP or (ok and dy < 0):
            step = 1
        elif ev.direction == Gdk.ScrollDirection.DOWN or (ok and dy > 0):
            step = -1
        else:
            return True
        self.app.width = min(30, max(1, self.app.width + step))
        if self.text:
            self.text["width"] = self.app.width
        self.width_hint_until = time.time() + 1.0
        GLib.timeout_add(1050, lambda: (self.queue_draw(), False)[1])
        self.queue_draw()
        return True

    def on_key(self, _w, ev):
        ctrl = ev.state & Gdk.ModifierType.CONTROL_MASK
        kv = Gdk.keyval_to_lower(ev.keyval)
        if self.text:
            if kv == Gdk.KEY_Escape or (ctrl and kv == Gdk.KEY_Return):
                self.commit_text()
            elif kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                self.text["text"] += "\n"
            elif kv == Gdk.KEY_BackSpace:
                self.text["text"] = self.text["text"][:-1]
            elif ctrl and kv == Gdk.KEY_v:
                cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                t = cb.wait_for_text()
                if t:
                    self.text["text"] += t
            else:
                ch = Gdk.keyval_to_unicode(ev.keyval)
                if ch and not ctrl and ch >= 32:
                    self.text["text"] += chr(ch)
            self.queue_draw()
            return True
        if kv == Gdk.KEY_Escape:
            self.app.quit_all()
        elif ctrl and kv in (Gdk.KEY_c, Gdk.KEY_Cyrillic_es) and self.has_sel():
            self.app.on_button(self, "copy")
        elif ctrl and kv in (Gdk.KEY_s, Gdk.KEY_Cyrillic_yeru) and self.has_sel():
            self.app.on_button(self, "save")
        elif ctrl and kv in (Gdk.KEY_z, Gdk.KEY_Cyrillic_ya):
            self.app.on_button(self, "undo")
        elif ctrl and kv in (Gdk.KEY_a, Gdk.KEY_Cyrillic_ef):
            self.app.claim(self)
            self.sel = (0, 0, self.geom.width, self.geom.height)
        elif kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and self.has_sel():
            self.app.on_button(self, "copy")
        self.queue_draw()
        return True


# --------------------------------------------------------------------------- app

class ShotClip(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.cfg = load_config()
        self.color = tuple(self.cfg["color"])
        self.width = int(self.cfg["width"])
        self.tool = None
        self.overlays = []
        self.active = None
        self.image = None
        self.img_scale = 1.0
        self.busy = False

    def do_command_line(self, cmdline):
        args = cmdline.get_arguments()[1:]
        if "--help" in args or "-h" in args:
            cmdline.print_literal("usage: shotclip   (select an area, annotate, Ctrl+C copy / Ctrl+S save)\n")
            return 0
        if self.busy:          # already open: a second hotkey press does nothing
            return 0
        self.busy = True
        self.hold()
        if os.environ.get("XDG_SESSION_TYPE") == "x11" and not os.environ.get("SHOTCLIP_FORCE_PORTAL"):
            pb = capture_x11()
            GLib.idle_add(self.start_overlays, pixbuf_to_surface(pb))
        else:
            capture_portal(self.on_captured)
        return 0

    def on_captured(self, path):
        if not path:
            self.notify("Screenshot failed", "The desktop portal refused or failed to take a screenshot.")
            self.release()
            self.quit()
            return
        try:
            surf = pixbuf_to_surface(GdkPixbuf.Pixbuf.new_from_file(path))
        finally:
            try:
                os.unlink(path)   # the portal saved a temp copy for us; we don't keep it
            except OSError:
                pass
        self.start_overlays(surf)

    def start_overlays(self, surface):
        self.image = surface
        disp = Gdk.Display.get_default()
        geoms = [disp.get_monitor(i).get_geometry() for i in range(disp.get_n_monitors())]
        total_w = max(g.x + g.width for g in geoms) - min(g.x for g in geoms)
        self.img_scale = surface.get_width() / float(total_w)
        for i, g in enumerate(geoms):
            ov = Overlay(self, i, g)
            ov.show_all()
            self.overlays.append(ov)
        self.release()
        if self.overlays:
            self.overlays[0].present()
            self.overlays[0].area.grab_focus()
        return False

    def claim(self, ov):
        """Only one monitor holds a selection at a time."""
        if self.active is not ov:
            for o in self.overlays:
                if o is not ov:
                    o.sel, o.shapes, o.cur, o.text, o.mode = None, [], None, None, None
                    o.queue_draw()
            self.active = ov
        ov.area.grab_focus()

    def on_button(self, ov, name):
        if name in ("pen", "line", "arrow", "rect", "marker", "text"):
            ov.commit_text()
            self.tool = None if self.tool == name else name
        elif name == "color":
            self.pick_color(ov)
        elif name == "undo":
            if ov.text:
                ov.text = None
            elif ov.shapes:
                ov.shapes.pop()
        elif name == "copy":
            self.copy(ov)
        elif name == "save":
            self.save(ov)
        elif name == "close":
            self.quit_all()
        ov.queue_draw()

    def pick_color(self, ov):
        dlg = Gtk.ColorChooserDialog(title="Color", transient_for=ov, modal=True)
        dlg.set_use_alpha(False)
        rgba = Gdk.RGBA()
        rgba.red, rgba.green, rgba.blue, rgba.alpha = (*self.color, 1)
        dlg.set_rgba(rgba)
        dlg.add_palette(Gtk.Orientation.HORIZONTAL, len(self.cfg["palette"]),
                        [self._rgba(c) for c in self.cfg["palette"]])
        if dlg.run() == Gtk.ResponseType.OK:
            c = dlg.get_rgba()
            self.color = (c.red, c.green, c.blue)
            if ov.text:
                ov.text["color"] = self.color
        dlg.destroy()
        ov.present()
        ov.area.grab_focus()

    @staticmethod
    def _rgba(c):
        r = Gdk.RGBA()
        r.red, r.green, r.blue, r.alpha = c[0], c[1], c[2], 1
        return r

    def copy(self, ov):
        surf = ov.render_selection()
        fd, tmp = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        surf.write_to_png(tmp)
        ok = False
        try:
            with open(tmp, "rb") as f:
                if os.environ.get("WAYLAND_DISPLAY"):
                    # wl-copy forks and keeps serving the clipboard after we exit
                    ok = subprocess.run(["wl-copy", "--type", "image/png"], stdin=f, timeout=5).returncode == 0
                else:
                    subprocess.Popen(["xclip", "-selection", "clipboard", "-t", "image/png", "-i"],
                                     stdin=f, start_new_session=True)
                    ok = True
        except (OSError, subprocess.SubprocessError) as e:
            print("copy failed:", e, file=sys.stderr)
        finally:
            os.unlink(tmp)
        if not ok:
            self.notify("Copy failed", "Install wl-clipboard (Wayland) or xclip (X11).")
            return
        self.quit_all()

    def save(self, ov):
        surf = ov.render_selection()
        for o in self.overlays:
            o.hide()
        dlg = Gtk.FileChooserDialog(title="Save screenshot", action=Gtk.FileChooserAction.SAVE)
        dlg.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Save", Gtk.ResponseType.ACCEPT)
        dlg.set_default_response(Gtk.ResponseType.ACCEPT)
        dlg.set_do_overwrite_confirmation(True)
        save_dir = self.cfg.get("save_dir") or os.path.expanduser("~")
        if os.path.isdir(save_dir):
            dlg.set_current_folder(save_dir)
        dlg.set_current_name(time.strftime("Screenshot_%Y-%m-%d_%H-%M-%S.png"))
        for pat, title in (("*.png", "PNG image"), ("*.jpg", "JPEG image")):
            flt = Gtk.FileFilter()
            flt.set_name(title)
            flt.add_pattern(pat)
            dlg.add_filter(flt)
        resp = dlg.run()
        path = dlg.get_filename()
        dlg.destroy()
        if resp != Gtk.ResponseType.ACCEPT or not path:
            for o in self.overlays:
                o.show_all()
                o.fullscreen()
            ov.present()
            return
        if not os.path.splitext(path)[1]:
            path += ".png"
        if path.lower().endswith((".jpg", ".jpeg")):
            pb = Gdk.pixbuf_get_from_surface(surf, 0, 0, surf.get_width(), surf.get_height())
            pb.savev(path, "jpeg", ["quality"], ["92"])
        else:
            surf.write_to_png(path)
        self.cfg["save_dir"] = os.path.dirname(path)
        self.quit_all()

    def notify(self, title, body):
        try:
            subprocess.Popen(["notify-send", "-a", "shotclip", title, body])
        except OSError:
            print(title + ": " + body, file=sys.stderr)

    def quit_all(self):
        self.cfg["color"] = list(self.color)
        self.cfg["width"] = self.width
        save_config(self.cfg)
        for o in self.overlays:
            o.destroy()
        self.overlays = []
        self.quit()


def main():
    return ShotClip().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
