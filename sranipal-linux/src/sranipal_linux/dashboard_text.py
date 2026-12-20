"""Shape, wrap and paint dashboard text into top-origin RGBA textures on Linux."""
from contextlib import ExitStack
import ctypes as C
from functools import lru_cache
from pathlib import Path


class _Rect(C.Structure):
    _fields_ = [(field, C.c_int) for field in ('x', 'y', 'width', 'height')]


class _Fonts:
    def __init__(self):
        self.pc = C.CDLL('libpangocairo-1.0.so.0')
        pf = C.CDLL('libpangoft2-1.0.so.0')
        ptr, number = C.c_void_p, C.c_int

        def bind(lib, name, result, *args):
            fn = getattr(lib, name)
            fn.argtypes = args
            fn.restype = result
            setattr(self, name, fn)

        for name, result, args in (
            ('pango_cairo_font_map_new', ptr, ()),
            ('pango_font_map_create_context', ptr, (ptr,)),
            ('pango_language_from_string', ptr, (C.c_char_p,)),
            ('pango_context_set_language', None, (ptr, ptr)),
            ('pango_layout_new', ptr, (ptr,)),
            ('pango_layout_set_text', None, (ptr, C.c_char_p, number)),
            ('pango_layout_set_font_description', None, (ptr, ptr)),
            ('pango_layout_set_width', None, (ptr, number)),
            ('pango_layout_set_height', None, (ptr, number)),
            ('pango_layout_set_wrap', None, (ptr, number)),
            ('pango_layout_set_alignment', None, (ptr, number)),
            ('pango_layout_set_ellipsize', None, (ptr, number)),
            ('pango_layout_get_pixel_extents', None, (ptr, C.POINTER(_Rect), C.POINTER(_Rect))),
            ('pango_layout_get_unknown_glyphs_count', number, (ptr,)),
            ('pango_font_description_from_string', ptr, (C.c_char_p,)),
            ('pango_font_description_set_absolute_size', None, (ptr, C.c_double)),
            ('pango_font_description_free', None, (ptr,)),
            ('cairo_format_stride_for_width', number, (number, number)),
            ('cairo_image_surface_create_for_data', ptr, (ptr, number, number, number, number)),
            ('cairo_surface_destroy', None, (ptr,)),
            ('cairo_surface_flush', None, (ptr,)),
            ('cairo_create', ptr, (ptr,)),
            ('cairo_destroy', None, (ptr,)),
            ('cairo_set_source_rgba', None, (ptr, *(C.c_double,)*4)),
            ('cairo_move_to', None, (ptr, C.c_double, C.c_double)),
            ('pango_cairo_show_layout', None, (ptr, ptr)),
            ('g_object_unref', None, (ptr,)),
        ):
            bind(self.pc, name, result, *args)

        # Use a private font map. Some Linux desktops ship a CJK font with
        # Ghostscript without exposing it to Fontconfig's system font set.
        self.map = self.pango_cairo_font_map_new()
        fallback = Path('/usr/share/ghostscript/Resource/CIDFSubst/DroidSansFallback.ttf')
        if fallback.is_file():
            bind(pf, 'FcInitLoadConfigAndFonts', ptr)
            bind(pf, 'FcConfigAppFontAddFile', number, ptr, C.c_char_p)
            bind(pf, 'FcConfigDestroy', None, ptr)
            bind(pf, 'pango_fc_font_map_set_config', None, ptr, ptr)
            config = self.FcInitLoadConfigAndFonts()
            if config:
                try:
                    if self.FcConfigAppFontAddFile(config, bytes(fallback)):
                        self.pango_fc_font_map_set_config(self.map, config)
                finally:
                    self.FcConfigDestroy(config)


@lru_cache(maxsize=1)
def _fonts():
    try:
        return _Fonts()
    except (OSError, AttributeError):
        # An image-capable installation can still paint the English controls
        # using OpenCV's built-in Hershey font when system libraries are absent.
        return None


def has_text_shaping():
    return _fonts() is not None


def _english_mask(text, width, height, size, bold, center, elide):
    import cv2
    import numpy as np

    # The English catalog and imported captions can use typographic punctuation.
    text = text.translate(str.maketrans({'’': "'", '‘': "'", '“': '"', '”': '"', '–': '-', '—': '-'}))
    words = ' '.join(text.split()).encode('ascii', 'replace').decode().split()
    face = cv2.FONT_HERSHEY_SIMPLEX
    stroke = 2 if bold else 1
    for px in range(size, 9, -1):
        scale = cv2.getFontScaleFromHeight(face, max(7, round(px * .74)), stroke)
        def measure(line):
            return cv2.getTextSize(line, face, scale, stroke)[0][0]
        (_, cap), descent = cv2.getTextSize('Ag', face, scale, stroke)
        line_height = cap + descent + 2
        lines = []
        for word in words:
            if lines and measure(lines[-1] + ' ' + word) <= width - 2:
                lines[-1] += ' ' + word
            else:
                lines.append(word)
        if len(lines) * line_height <= height and all(measure(line) <= width - 2 for line in lines):
            break
    else:
        if not elide:
            raise ValueError(f'English dashboard text does not fit its {width} × {height} control')
        visible = max(1, height // line_height)
        if len(lines) > visible:
            lines = lines[:visible]
            lines[-1] += '...'
        for i, line in enumerate(lines):
            if measure(line) > width - 2:
                while line and measure(line + '...') > width - 2:
                    line = line[:-1]
                lines[i] = line + '...'

    mask = np.zeros((height, width), dtype=np.uint8)
    y = (height - len(lines) * line_height) // 2 + cap + 1
    for line in lines:
        x = (width - measure(line)) // 2 if center else 1
        cv2.putText(mask, line, (x, y), face, scale, 255, stroke, cv2.LINE_AA)
        y += line_height
    return mask


@lru_cache(maxsize=256)
def _mask(text, locale, width, height, size, bold, center, elide):
    import numpy as np

    fonts = _fonts()
    if fonts is None:
        return _english_mask(text, width, height, size, bold, center, elide)
    with ExitStack() as cleanup:
        context = fonts.pango_font_map_create_context(fonts.map)
        cleanup.callback(fonts.g_object_unref, context)
        fonts.pango_context_set_language(context, fonts.pango_language_from_string(locale.encode()))
        layout = fonts.pango_layout_new(context)
        cleanup.callback(fonts.g_object_unref, layout)
        description = fonts.pango_font_description_from_string(b'Sans Bold' if bold else b'Sans')
        cleanup.callback(fonts.pango_font_description_free, description)
        raw = text.encode('utf-8')
        fonts.pango_layout_set_text(layout, raw, len(raw))
        fonts.pango_layout_set_width(layout, (width-2)*1024)
        fonts.pango_layout_set_wrap(layout, 2)  # PANGO_WRAP_WORD_CHAR
        fonts.pango_layout_set_alignment(layout, int(center))
        ink, logical = _Rect(), _Rect()
        for px in range(size, 9, -1):
            fonts.pango_font_description_set_absolute_size(description, px*1024)
            fonts.pango_layout_set_font_description(layout, description)
            fonts.pango_layout_get_pixel_extents(layout, C.byref(ink), C.byref(logical))
            top = min(0, ink.y, logical.y)
            bottom = max(ink.y+ink.height, logical.y+logical.height)
            if bottom-top <= height and ink.width <= width:
                break
        else:
            if not elide:
                raise ValueError(f'Dashboard text does not fit its {width} × {height} control')
            fonts.pango_layout_set_height(layout, height*1024)
            fonts.pango_layout_set_ellipsize(layout, 3)  # PANGO_ELLIPSIZE_END
            fonts.pango_layout_get_pixel_extents(layout, C.byref(ink), C.byref(logical))
            top, bottom = logical.y, logical.y+logical.height
        # Diagnostics may include arbitrary file names in another script. Keep
        # the localized diagnostic visible even when a name needs a placeholder.
        if not elide and fonts.pango_layout_get_unknown_glyphs_count(layout):
            raise RuntimeError(f'The dashboard needs a font covering {locale}; install a font for this script.')
        # Cairo's A8 format supplies coverage only. Composite into the RGBA
        # image ourselves, independent of Cairo's native ARGB32 byte order.
        stride = fonts.cairo_format_stride_for_width(2, width)
        pixels = np.zeros((height, stride), dtype='uint8')
        surface = fonts.cairo_image_surface_create_for_data(pixels.ctypes.data, 2, width, height, stride)
        cleanup.callback(fonts.cairo_surface_destroy, surface)
        cr = fonts.cairo_create(surface)
        cleanup.callback(fonts.cairo_destroy, cr)
        fonts.cairo_set_source_rgba(cr, 1, 1, 1, 1)
        offset_x = min(max(1, -ink.x), width - ink.x - ink.width)
        fonts.cairo_move_to(cr, offset_x, (height - bottom + top) // 2 - top)
        fonts.pango_cairo_show_layout(cr, layout)
        fonts.cairo_surface_flush(surface)
        return pixels[:, :width]


def draw_text(image, text, box, *, locale='en', size=22, bold=False, center=False,
              color=(225,235,243,255), elide=False):
    import numpy as np

    if not text:
        return
    left, top, right, bottom = box
    coverage = _mask(text, locale, right-left, bottom-top, size, bold, center, elide)
    region = image[top:bottom, left:right]
    alpha = coverage.astype(np.uint16)[:, :, None]
    region[:] = ((region * (255-alpha) + np.asarray(color, dtype=np.uint16)*alpha + 127) // 255)
