"""Keep nearby PDF strips on the Tk canvas and scroll its native viewport."""
from bisect import bisect_right
from collections import OrderedDict
from functools import lru_cache
from tkinter import PhotoImage


@lru_cache(maxsize=2)
def _tint_tables(rgb):
    return tuple(bytes((v * channel + 127) // 255 for v in range(256)) for channel in rgb)


def _tinted_patch(canvas, photo, box, rgb):
    # Read at the tile's native resolution. Multiplication keeps black ink
    # black and preserves the coverage of its antialiased edges.
    x0, y0, x1, y1 = box
    ppm = photo.tk.call(str(photo), "data", "-format", "ppm", "-from", x0, y0, x1, y1)
    size = 3 * (x1 - x0) * (y1 - y0)
    pixels = bytearray(ppm[-size:])
    for channel, table in enumerate(_tint_tables(rgb)):
        pixels[channel::3] = pixels[channel::3].translate(table)
    return PhotoImage(master=canvas, data=ppm[:-size] + pixels, format="PPM")


class TileView:
    def __init__(self, canvas, band=448):
        self.canvas, self.band = canvas, band
        self.default_band = band
        canvas.configure(xscrollincrement=1, yscrollincrement=1)
        self.cache = OrderedDict()
        self.staged = {}
        self.staging_keys = ()
        self.visible = {}
        self.pages, self.images, self.wanted = {}, {}, {}
        self.highlights = {}
        self.paper_width = self.x = self.top = 0
        self.direction, self.limit = 1, 0
        self.region = self.view = None
        self.tops, self.heights, self.sheet_heights = (), (), ()

    def reset(self):
        self.clear_highlights()
        self.canvas.delete("tile-view")
        self.pages.clear()
        self.images.clear()
        self.visible.clear()
        self.wanted.clear()
        self.cache.clear()
        self.staged.clear()
        self.staging_keys = ()
        self.paper_width = self.x = self.top = 0
        self.region = self.view = None
        self.tops, self.heights, self.sheet_heights = (), (), ()
        self.canvas.configure(scrollregion=(0, 0, 1, 1))
        self.canvas.xview_moveto(0)
        self.canvas.yview_moveto(0)

    def _strips(self, tops, heights, width, top, bottom, columns):
        first = max(0, bisect_right(tops, top) - 1)
        for i in range(first, len(tops)):
            y, h = tops[i], heights[i]
            if y >= bottom:
                break
            start = max(0, top - y) // self.band * self.band
            for at in range(start, min(h, bottom - y), self.band):
                for cx, cw in columns:
                    yield (i, width, at, self.band, cx, cw), y, y + min(h, at + self.band)

    def show(self, tops, heights, paper_width, width, height, left, top, gap=16, *,
             sheet_heights=None, max_y=None):
        if sheet_heights is None:
            sheet_heights = heights
        x = max(gap, (width - paper_width) // 2)
        # At high zoom, avoid rasterizing and uploading the invisible half of
        # every page. The first column covers the whole initial viewport.
        strip_width = min(paper_width, ((width + 127) // 128) * 128)
        self.band = min(320, self.default_band) if strip_width >= 1280 else self.default_band
        columns = [(at, min(strip_width, paper_width - at)) for at in range(0, paper_width, strip_width)
                   if at < left + width - x and at + strip_width > left - x]
        if paper_width != self.paper_width:
            # Keep the readable viewport until all visible strips at the new zoom
            # are ready. Resizing again immediately discards superseded requests.
            if self.images:
                self.staging_keys = tuple(key for key, _, _ in
                                          self._strips(tops, heights, paper_width, top, top + height, columns))
                for key in self.staged.keys() - self.staging_keys:
                    del self.staged[key]
                for key in self.staging_keys:
                    if key not in self.staged:
                        return key
            prepared, self.staged = self.staged, {}
            self.reset()
            self.paper_width = paper_width
            self.cache.update(prepared)
        elif self.staging_keys:
            self.staging_keys = ()
            self.staged.clear()
        old_tops, old_sheets = self.tops, self.sheet_heights
        reflow = tops is not old_tops or sheet_heights is not old_sheets
        self.tops, self.heights, self.sheet_heights = tops, heights, sheet_heights
        if x != self.x:
            self.canvas.move("tile-view", x - self.x, 0)
            self.x = x
        total_w = max(width, paper_width + 2 * gap)
        total_h = (max_y + height if max_y is not None else
                   max(tops[-1] - gap + height, tops[-1] + sheet_heights[-1] + gap))
        region = (0, 0, total_w, total_h)
        if self.region != region:
            self.canvas.configure(scrollregion=region)
            self.region, self.view = region, None
        if self.view != (left, top):
            if self.view is None or self.view[0] != left:
                self.canvas.xview_moveto(left / total_w)
            if self.view is None or self.view[1] != top:
                self.canvas.yview_moveto(top / total_h)
            self.view = left, top
        if self.top != top:
            self.direction = 1 if top > self.top else -1
            self.top = top

        # Choose visible strips first, then the nearest ones just beyond either edge.
        bottom = top + height
        pad = max(2 * self.band, min(height, 4 * self.band))
        self.visible.clear()
        nearby = []
        for key, y, end in self._strips(tops, heights, paper_width, top - pad, bottom + pad, columns):
            begin = y + key[2]
            if begin < bottom and end > top:
                self.visible[key] = y
            else:
                below = begin >= bottom
                distance = begin - bottom if below else top - end
                if below != (self.direction > 0):
                    distance += self.band
                nearby.append((distance, key, y))
        self.limit = max(len(self.visible) + 2, min(48, 8_000_000 // (strip_width * self.band)))
        self.wanted = dict(self.visible)
        for _, key, y in sorted(nearby)[:self.limit - len(self.visible)]:
            self.wanted[key] = y

        active_pages = {k[0] for k in self.wanted}
        # The viewport can be entirely inside the white padding of a short
        # page. Its paper still needs a frame even if no PDF strip is visible.
        first = max(0, bisect_right(tops, top) - 1)
        active_pages.update(i for i in range(first, bisect_right(tops, bottom))
                            if tops[i] + sheet_heights[i] >= top)
        for i in self.pages.keys() - active_pages:
            self.canvas.delete(self.pages.pop(i))
        for i in active_pages:
            y = tops[i]
            if i in self.pages:
                if reflow and (old_tops[i] != y or old_sheets[i] != sheet_heights[i]):
                    self.canvas.coords(self.pages[i], x-1, y-1, x+paper_width+1, y+sheet_heights[i]+1)
                continue
            item = self.canvas.create_rectangle(x-1, y-1, x+paper_width+1, y+sheet_heights[i]+1,
                                                fill="white", outline="#ccd6d6", tags="tile-view")
            self.canvas.tag_lower(item)
            self.pages[i] = item
        for key in self.images.keys() - self.wanted.keys():
            self.canvas.delete(self.images.pop(key))
        for key in self.wanted:
            if key in self.cache:
                self.cache.move_to_end(key)
                if key not in self.images:
                    self._attach(key)
                elif reflow:
                    delta = tops[key[0]] - old_tops[key[0]]
                    if delta:
                        self.canvas.move(self.images[key], 0, delta)
        self._trim()
        return next((key for key in self.wanted if key not in self.cache), None)

    def _attach(self, key):
        (dx, dy), photo = self.cache[key]
        self.images[key] = self.canvas.create_image(self.x + dx, self.wanted[key] + dy,
                                image=photo, anchor="nw", tags="tile-view")
        self.canvas.tag_raise("selection")

    def clear_highlights(self):
        if self.highlights:
            self.canvas.delete("selection")
            self.highlights.clear()

    def highlight(self, boxes, keys, rgb):
        """Show native-resolution crops from the pristine tiles under selected lines."""
        active = set()
        for key in keys:
            page, _, top, band, left, width = key
            (dx, dy), photo = self.cache[key]
            right = min(left + width, dx + photo.width())
            bottom = min(top + band, dy + photo.height())
            for x0, y0, x1, y1 in boxes[page]:
                x0, y0 = max(left, dx, x0), max(top, dy, y0)
                x1, y1 = min(right, x1), min(bottom, y1)
                if x0 >= x1 or y0 >= y1:
                    continue
                crop = (x0 - dx, y0 - dy, x1 - dx, y1 - dy)
                x, y = self.x + x0, self.tops[page] + y0
                token = (key, crop, x, y, rgb)
                active.add(token)
                if token not in self.highlights:
                    patch = _tinted_patch(self.canvas, photo, crop, rgb)
                    item = self.canvas.create_image(x, y, image=patch, anchor="nw", tags="selection")
                    self.highlights[token] = item, patch
        for token in self.highlights.keys() - active:
            item, _ = self.highlights.pop(token)
            self.canvas.delete(item)

    def _trim(self):
        # show() touches the wanted entries last, so only history is evicted.
        while len(self.cache) > self.limit:
            self.cache.popitem(last=False)

    def requests(self, first):
        # For a cold viewport let the renderer start its next visible strip as
        # soon as the pipe is drained. Avoid a queue of off-screen prefetch work.
        keys, ready = (self.staging_keys, self.staged) if self.staging_keys else (self.visible, self.cache)
        if first not in keys:
            return (first,)
        return [key for key in keys if key not in ready][:3]

    def put(self, key, offset, data):
        if key in self.staging_keys:
            self.staged[key] = offset, PhotoImage(master=self.canvas, data=data, format="PPM")
            return
        if key not in self.wanted or key in self.cache:
            return
        photo = PhotoImage(master=self.canvas, data=data, format="PPM")
        self.cache[key] = offset, photo
        self._attach(key)
        self._trim()
