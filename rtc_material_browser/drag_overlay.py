"""A Windows drag card composed independently of Blender's 3D viewport."""
import ctypes
from ctypes import wintypes as win
from functools import lru_cache
import os
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps


class BitmapHeader(ctypes.Structure):
    _fields_ = [("size", win.DWORD), ("width", win.LONG), ("height", win.LONG),
                ("planes", win.WORD), ("bits", win.WORD), ("compression", win.DWORD),
                ("image_size", win.DWORD), ("x_density", win.LONG), ("y_density", win.LONG),
                ("colors", win.DWORD), ("important_colors", win.DWORD)]


class Blend(ctypes.Structure):
    _fields_ = [("operation", win.BYTE), ("flags", win.BYTE),
                ("opacity", win.BYTE), ("format", win.BYTE)]


def function(library, name, result, *args):
    call = getattr(library, name)
    call.restype = result
    call.argtypes = args
    return call


class Windows:
    def __init__(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        pointer = ctypes.POINTER
        void = ctypes.c_void_p
        self.foreground = function(user, "GetForegroundWindow", win.HWND)
        self.cursor = function(user, "GetCursorPos", win.BOOL, pointer(win.POINT))
        self.key_state = function(user, "GetAsyncKeyState", win.SHORT, ctypes.c_int)
        self.window_at = function(user, "WindowFromPoint", win.HWND, win.POINT)
        self.metrics = function(user, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
        self.owner_pid = function(user, "GetWindowThreadProcessId", win.DWORD, win.HWND, pointer(win.DWORD))
        self.client = function(user, "GetClientRect", win.BOOL, win.HWND, pointer(win.RECT))
        self.client_to_screen = function(user, "ClientToScreen", win.BOOL, win.HWND, pointer(win.POINT))
        self.create = function(user, "CreateWindowExW", win.HWND, win.DWORD, win.LPCWSTR, win.LPCWSTR,
                               win.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                               win.HWND, win.HMENU, win.HINSTANCE, void)
        self.destroy = function(user, "DestroyWindow", win.BOOL, win.HWND)
        self.get_dc = function(user, "GetDC", win.HDC, win.HWND)
        self.release_dc = function(user, "ReleaseDC", ctypes.c_int, win.HWND, win.HDC)
        self.move = function(user, "SetWindowPos", win.BOOL, win.HWND, win.HWND,
                             ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, win.UINT)
        self.show = function(user, "ShowWindow", win.BOOL, win.HWND, ctypes.c_int)
        self.update = function(user, "UpdateLayeredWindow", win.BOOL, win.HWND, win.HDC,
                               pointer(win.POINT), pointer(win.SIZE), win.HDC, pointer(win.POINT),
                               win.DWORD, pointer(Blend), win.DWORD)
        self.make_dc = function(gdi, "CreateCompatibleDC", win.HDC, win.HDC)
        self.delete_dc = function(gdi, "DeleteDC", win.BOOL, win.HDC)
        self.select = function(gdi, "SelectObject", win.HGDIOBJ, win.HDC, win.HGDIOBJ)
        self.delete = function(gdi, "DeleteObject", win.BOOL, win.HGDIOBJ)
        self.bitmap = function(gdi, "CreateDIBSection", win.HBITMAP, win.HDC, pointer(BitmapHeader),
                               win.UINT, pointer(void), win.HANDLE, win.DWORD)


    def belongs_to_blender(self, handle):
        pid = win.DWORD()
        return bool(handle and self.owner_pid(handle, ctypes.byref(pid)) and pid.value == os.getpid())

    def primary_down(self):
        button = 2 if self.metrics(23) else 1  # SM_SWAPBUTTON
        return bool(self.key_state(button) & 0x8000)

    def client_geometry(self, handle):
        rect, origin = win.RECT(), win.POINT()
        if self.client(handle, ctypes.byref(rect)) and self.client_to_screen(handle, ctypes.byref(origin)):
            if rect.right > 0 and rect.bottom > 0:
                return origin.x, origin.y, rect.right, rect.bottom
        return None

    def drag_sample(self, window, source):
        desktop = win.POINT()
        geometry = self.client_geometry(source)
        if not geometry or not self.belongs_to_blender(self.foreground()) or not self.cursor(ctypes.byref(desktop)):
            return None
        left, top, width, height = geometry
        pointer = (round((desktop.x - left) * window.width / width),
                   round((top + height - 1 - desktop.y) * window.height / height))
        return desktop, pointer, self.primary_down()

    def drop_location(self, windows, desktop):
        handle = self.window_at(desktop)
        if not self.belongs_to_blender(handle) or not (geometry := self.client_geometry(handle)):
            return None
        left, top, width, height = geometry
        x, y = desktop.x - left, top + height - 1 - desktop.y
        if 0 <= x < width and 0 <= y < height:
            bottom = self.metrics(79) - top - height  # SM_CYVIRTUALSCREEN
            for window in windows:
                if (window.x, window.y, window.width, window.height) == (left, bottom, width, height):
                    return window, x, y
        return None


@lru_cache(maxsize=1)
def get_api():
    return Windows()


def frame(width, height, title, preview, accent, ui_scale=1.0):
    image = Image.new("RGBA", (width + 8, height + 10))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 5, width + 5, height + 8), 10, fill=(0, 0, 0, 115))
    outline = tuple(round(channel * 255) for channel in accent)
    draw.rounded_rectangle((0, 0, width, height), 9, fill=(29, 39, 42, 255), outline=outline, width=1)
    padding, caption = round(6 * ui_scale), round(32 * ui_scale)
    if preview and width > 2 * padding and height > caption:
        try:
            with Image.open(preview) as source:
                thumb = ImageOps.contain(source.convert("RGBA"), (width - 2 * padding, height - caption))
            image.alpha_composite(thumb, ((width - thumb.width) // 2, padding))
        except (OSError, ValueError):
            pass
    try:
        path = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts" / "segoeui.ttf"
        font = ImageFont.truetype(str(path), max(1, round(ui_scale * max(10, min(14, width / ui_scale / 9)))))
    except OSError:
        font = ImageFont.load_default()
    label = title
    while label and draw.textlength(label, font=font) > width - round(15 * ui_scale):
        label = label[:-2].rstrip("…") + "…" if len(label) > 2 else ""
    draw.text((round(7 * ui_scale), height - round(23 * ui_scale)), label, font=font, fill=(234, 245, 241, 255))
    return image


class DragOverlay:
    @classmethod
    def create(cls, window, bounds, title, preview, accent, ui_scale=1.0):
        api = get_api()
        owner = api.foreground()
        if not api.belongs_to_blender(owner):
            return None
        overlay = cls(api, owner)
        try:
            overlay.initialize(window, bounds, title, preview, accent, ui_scale)
        except (OSError, ValueError, TypeError):
            overlay.close()
            return None
        return overlay

    def __init__(self, api, owner):
        self.api = api
        self.owner = owner
        self.handle = None
        self.visible = False
        self.image = None
        self.card_size = None

    def position(self, window, bounds):
        api = self.api
        rect, point = win.RECT(), win.POINT()
        if not api.client(self.owner, ctypes.byref(rect)) or not api.client_to_screen(self.owner, ctypes.byref(point)):
            raise OSError("Unable to locate Blender client window")
        scale_x = rect.right / max(1, window.width)
        scale_y = rect.bottom / max(1, window.height)
        x, y, width, height = bounds
        point.x += round(x * scale_x)
        point.y += round((window.height - y - height) * scale_y)
        return point, max(48, round(width * scale_x)), max(40, round(height * scale_y))

    def initialize(self, window, bounds, title, preview, accent, ui_scale):
        api = self.api
        point, width, height = self.position(window, bounds)
        image = self.image = frame(width, height, title, preview, accent, ui_scale * width / max(1, bounds[2]))
        self.handle = api.create(0x080800A0, "STATIC", None, 0x80000000,
                                 point.x, point.y, image.width, image.height,
                                 self.owner, None, None, None)
        if not self.handle:
            raise OSError("Could not create the drag preview window")
        self.upload(point, image)
        self.card_size = width, height

    def upload(self, point, image):
        api = self.api
        dc = api.get_dc(None)
        memory = api.make_dc(dc)
        bitmap = old = None
        try:
            pixels = ctypes.c_void_p()
            header = BitmapHeader(ctypes.sizeof(BitmapHeader), image.width, -image.height, 1, 32)
            bitmap = api.bitmap(memory, ctypes.byref(header), 0, ctypes.byref(pixels), None, 0)
            if not bitmap or not pixels.value:
                raise OSError("Could not allocate the drag preview bitmap")
            old = api.select(memory, bitmap)
            red, green, blue, alpha = image.split()
            premultiplied = Image.merge("RGBA", (ImageChops.multiply(red, alpha), ImageChops.multiply(green, alpha),
                                                 ImageChops.multiply(blue, alpha), alpha))
            data = premultiplied.tobytes("raw", "BGRA")
            ctypes.memmove(pixels, data, len(data))
            size = win.SIZE(image.width, image.height)
            source = win.POINT()
            blend = Blend(0, 0, 255, 1)
            if not api.update(self.handle, dc, ctypes.byref(point), ctypes.byref(size), memory,
                              ctypes.byref(source), 0, ctypes.byref(blend), 2):
                raise OSError("Could not paint the drag preview window")
        finally:
            if old:
                api.select(memory, old)
            if bitmap:
                api.delete(bitmap)
            if memory:
                api.delete_dc(memory)
            if dc:
                api.release_dc(None, dc)

    def move(self, window, bounds, pointer, *, allow_outside=False):
        x, y = pointer
        inside = 0 <= x < window.width and 0 <= y < window.height
        if not self.api.belongs_to_blender(self.api.foreground()) or not (inside or allow_outside):
            if self.visible:
                self.api.show(self.handle, 0)
                self.visible = False
            return
        point, width, height = self.position(window, bounds)
        if self.card_size != (width, height):
            image = self.image.resize((width + 8, height + 10), Image.Resampling.BILINEAR)
            self.upload(point, image)
            self.card_size = width, height
        self.visible = bool(self.api.move(self.handle, None, point.x, point.y, 0, 0, 0x51))

    def close(self):
        if self.handle:
            self.api.destroy(self.handle)
            self.handle = None
            self.visible = False
        self.image = None
