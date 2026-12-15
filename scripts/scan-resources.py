# scan-resources.py
# Records what a Windows build's files hold besides code, so builds can be compared by their icons, UI text, APIs, policies and so on.
# It only reads files: it runs against a Windows installation that isn't running, such as the VM's disk mounted on the runner after
# the scan.
#
# What it records, for each version of a file it hasn't seen in an earlier build (files are identified by their SHA-256):
#   Executables (DLL, EXE, SYS, the .mun files in SystemResources that hold system binaries' resources, en-US .mui files, visual
#   styles): the PE timestamp and image size (what the symbol server files a binary under), the file version, the exports, and a
#   hash of every resource. From the resources: icons, cursors, bitmaps and images (converted to PNG where they aren't PNG already,
#   and named by the hash of the original data), string tables, message tables, and dialog and menu text.
#   WinRT metadata (.winmd): its types and their members.
#   Fonts (Segoe Fluent Icons, Segoe MDL2 Assets, Segoe UI Emoji, Segoe UI Variable): the files, and a hash of each character's glyph.
#   Cursors (Windows\Cursors): each frame as PNG, with hotspots and timing.
#   The shell's package resource indexes (.pri), which hold the UI resources of the shell and the system apps: the English and
#   language-neutral strings, the images (stored like an executable's), the string table of each compiled XAML page (.xbf) in them,
#   and the other files they hold (sounds, videos and Lottie animations stored whole, of the others their hash and size). Not the
#   other languages' strings, nor the .pri files themselves.
#   Images, stored whole: the shell's (SystemApps, ShellExperiences, ImmersiveControlPanel, ShellComponents, SystemResources) and the
#   wallpapers. Sounds, videos and Lottie animations, stored whole: Windows\Media's sounds and the shell's.
#   Other files, of which the size is kept and what's read from them, not the files: the shell's UI files (JSON, web app files,
#   compiled XAML, ...: the English .resw and JSON files' strings, the string tables of compiled XAML pages, the app packages'
#   manifests; not the other languages' files), Group Policy templates (their policies, with the English text), themes (their
#   settings), PowerShell's inbox modules (their commands), servicing package manifests (their release type), scheduled tasks (what
#   they run, when and as whom) and Settings' search index (its entries, with their text from the Settings app's .pri files).
#   Registry (the SOFTWARE and SYSTEM hives): MDM/CSP policy definitions, services, ETW providers and WinRT activatable classes.
#
# Everything goes into a folder laid out like the repository's assets branch, where everything is stored once, by hash:
#   icons/<W>x<H>/<h>/<hash>.png, cursors/..., bitmaps/..., images/<W>x<H>/<h>/<hash>.<ext> (images/svg/... for SVGs),
#   files/<kind>/<h>/<hash><ext> (fonts, sounds, videos and Lottie animations), parts/<hh>/<hash>.json (a part of what was read from a
#   file version: its strings, its exports, ...; and of what was read from several files together: a Group Policy template's
#   policies, a PowerShell module's commands, a Settings page's search entries), registry/<hh>/<hash>.json,
#   builds/<build>/files.csv.gz (every file of the build: path, size, hash) and builds/<build>/index.json.gz (each file this script
#   reads, with the hashes of what it found in it, which is what comparing two builds starts from, and the rest of what was read from
#   it, such as an executable's timestamp and version; and the hashes of the build's Group Policy, PowerShell and Settings search parts).
# <hash> is the first 20 hex digits (80 bits) of the SHA-256 of the original data, or the first 16 (64 bits) for what the branch has had
# since before November 2026, when everything was named that way: something that hasn't changed keeps its name (Store.name). <h> is its
# first digit and <hh> its first two. What's only compared, where nothing is stored under it (each file in the index and in
# files.csv.gz, each resource in an executable's resource table, each font glyph), has 16 digits.
#
#   python scripts/scan-resources.py --root F:\ --build 26300.10075-AMD64 --out <folder> [--inventory files.csv.gz] [--known known.txt]
#     --inventory   the file list the VM's check wrote (verify-windows-files.py --inventory), for builds/<build>/files.csv.gz
#     --known       the paths the assets branch has already (git ls-tree -r --name-only), which aren't written again

import argparse
import collections
import csv
import datetime
import fnmatch
import gzip
import hashlib
import io
import json
import mmap
import os
import re
import struct
import sys
import time
import xml.etree.ElementTree as ET
import zlib

def log(msg):
    print('[resources %s] %s' % (time.strftime('%H:%M:%S'), msg), flush=True)

def h16(data):
    """The first 16 hex digits of data's SHA-256: what tells two versions of something apart where nothing is stored under it (the
    resources in an executable's resource table, font glyphs, the build's list of every file)"""
    return hashlib.sha256(data).hexdigest()[:16]

def sha(data):
    """data's SHA-256 in hex, which what's stored is named by (Store.name)"""
    return hashlib.sha256(data).hexdigest()

def digest(obj):
    """The SHA-256 of a JSON value, for comparing what two versions of a file hold"""
    return sha(json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))

def file_sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()

# ---------------------------------------------------------------------------
# The output: new objects in the assets branch's layout
# ---------------------------------------------------------------------------

class Store:
    def __init__(self, out_dir, known):
        self.root = os.path.join(out_dir, 'assets')
        self.known = known  # Paths the assets branch has already
        self.written = set()
        self.counts = collections.Counter()
        self.bytes = collections.Counter()

    def has(self, path):
        return path in self.known or path in self.written

    def name(self, full, *paths):
        """The name of something to store whose SHA-256 is full: its first 20 hex digits (80 bits), or its first 16 (64 bits, as
        everything was named until November 2026) if the branch has it under that name at one of paths (functions of a name), so that
        something unchanged keeps its name"""
        old = full[:16]
        return old if any(self.has(path(old)) for path in paths) else full[:20]

    def put(self, path, data, replace=False):
        """Writes data at path unless the branch has it already (or replace: a build's own files, which a rescan replaces). Returns
        the path."""
        if replace or not self.has(path):
            full = os.path.join(self.root, *path.split('/'))
            os.makedirs(os.path.dirname(full), exist_ok=True)
            # Written under a name of its own, then renamed: worker processes can find the same new image at the same time
            temp = '%s.%d.tmp' % (full, os.getpid())
            with open(temp, 'wb') as f:
                f.write(data)
            try:
                os.replace(temp, full)
            except PermissionError:
                # Windows refuses while another process replaces the same file, whose content is the same (it's named by it)
                if not os.path.exists(full) or replace:
                    raise
                os.remove(temp)
                return path
            self.written.add(path)
            kind = path.split('/', 1)[0]
            self.counts[kind] += 1
            self.bytes[kind] += len(data)
        return path

    def put_json(self, path, obj):
        if self.has(path):
            return path
        return self.put(path, json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))

def part_path(hash_):
    return 'parts/%s/%s.json' % (hash_[:2], hash_)

def record(store, info, parts, **entry):
    """The index entry of a file version: each of its parts (exports, icons, strings, ...) is stored on its own, named by its hash, so
    a part that a new version of the file has unchanged isn't stored again, and the entry has the parts' hashes ('d') and the rest of
    what was read (timestamp, version, ...: 'info')"""
    header, digests = {}, {}
    for key, value in info.items():
        if key in parts:
            if value:
                digests[key] = store.name(digest(value), part_path)
                store.put_json(part_path(digests[key]), value)
        elif key not in ('kind', 'name'):  # (The index has the file's paths)
            header[key] = value
    return dict(entry, kind=info['kind'], info=header, d=digests)

def image_path(kind, width, height, hash_, ext):
    return '%s/%dx%d/%s/%s.%s' % (kind, width, height, hash_[0], hash_, ext)

# ---------------------------------------------------------------------------
# Images: PNG writing, and Windows bitmaps (DIBs) to RGBA
# ---------------------------------------------------------------------------

PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'

def png_from_rows(width, height, rows):
    """A PNG (8-bit RGBA) from top-down rows of RGBA bytes"""
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b''.join(b'\x00' + bytes(row) for row in rows)
    return (PNG_SIGNATURE + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0)) +
            chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))

def image_info(data):
    """(extension, width, height) of a PNG, GIF or JPEG, or None"""
    if data[:8] == PNG_SIGNATURE and len(data) >= 24:
        w, h = struct.unpack_from('>II', data, 16)
        return 'png', w, h
    if data[:6] in (b'GIF87a', b'GIF89a') and len(data) >= 10:
        w, h = struct.unpack_from('<HH', data, 6)
        return 'gif', w, h
    if data[:3] == b'\xFF\xD8\xFF':
        p = 2
        while p + 9 < len(data):
            if data[p] != 0xFF:
                p += 1
                continue
            marker = data[p + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                p += 2
                continue
            length = struct.unpack_from('>H', data, p + 2)[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack_from('>HH', data, p + 5)
                return 'jpg', w, h
            p += 2 + length
        return 'jpg', 0, 0
    return None

def png_rgba_size(data):
    """Width, height and bits per pixel of a PNG"""
    w, h, depth, color = struct.unpack_from('>IIBB', data, 16)
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color, 4)
    return w, h, depth * channels

def _rows_from_dib(data, width, height, bits, compression, palette, masks, pixel_offset, top_down):
    """Top-down RGBA rows (bytearrays) of a DIB's color data, with alpha 255 except for 32-bit pixels"""
    rows = []
    stride = ((width * bits + 31) // 32) * 4
    if compression in (1, 2):  # BI_RLE8, BI_RLE4: decode into 8-bit indices first
        indices = _decode_rle(data[pixel_offset:], width, height, 8 if compression == 1 else 4)
        stride, bits, source = width, 8, indices
        src_offset = 0
    else:
        source, src_offset = data, pixel_offset
    if bits <= 8:
        table_r = bytes(p[0] for p in palette) + bytes(256 - len(palette))
        table_g = bytes(p[1] for p in palette) + bytes(256 - len(palette))
        table_b = bytes(p[2] for p in palette) + bytes(256 - len(palette))
    for y in range(height):
        row_index = y if top_down else height - 1 - y
        start = src_offset + row_index * stride
        raw = source[start:start + stride]
        if len(raw) < stride:
            raw = bytes(raw) + bytes(stride - len(raw))
        out = bytearray(width * 4)
        if bits == 32:
            if masks and masks[:3] != (0xFF0000, 0xFF00, 0xFF):
                px = struct.unpack_from('<%dI' % width, raw)
                for x, v in enumerate(px):
                    out[4 * x:4 * x + 4] = bytes((_mask_value(v, masks[0]), _mask_value(v, masks[1]), _mask_value(v, masks[2]),
                                                  _mask_value(v, masks[3]) if len(masks) > 3 and masks[3] else 255))
            else:
                out[0::4] = raw[2:width * 4:4]
                out[1::4] = raw[1:width * 4:4]
                out[2::4] = raw[0:width * 4:4]
                out[3::4] = raw[3:width * 4:4]
        elif bits == 24:
            out[0::4] = raw[2:width * 3:3]
            out[1::4] = raw[1:width * 3:3]
            out[2::4] = raw[0:width * 3:3]
            out[3::4] = b'\xFF' * width
        elif bits == 16:
            m = masks or (0x7C00, 0x03E0, 0x001F)
            px = struct.unpack_from('<%dH' % width, raw)
            for x, v in enumerate(px):
                out[4 * x:4 * x + 4] = bytes((_mask_value(v, m[0]), _mask_value(v, m[1]), _mask_value(v, m[2]), 255))
        elif bits == 8:
            line = bytes(raw[:width])
            out[0::4] = line.translate(table_r)
            out[1::4] = line.translate(table_g)
            out[2::4] = line.translate(table_b)
            out[3::4] = b'\xFF' * width
        elif bits in (4, 2, 1):
            per_byte = 8 // bits
            mask = (1 << bits) - 1
            indices = bytearray(width)
            for x in range(width):
                byte = raw[x // per_byte]
                shift = 8 - bits * (x % per_byte + 1)
                indices[x] = (byte >> shift) & mask
            line = bytes(indices)
            out[0::4] = line.translate(table_r)
            out[1::4] = line.translate(table_g)
            out[2::4] = line.translate(table_b)
            out[3::4] = b'\xFF' * width
        else:
            raise ValueError('%d bits per pixel' % bits)
        rows.append(out)
    return rows

def _mask_value(value, mask):
    if not mask:
        return 0
    shift = (mask & -mask).bit_length() - 1
    top = mask >> shift
    return ((value & mask) >> shift) * 255 // top if top else 0

def _decode_rle(data, width, height, bits):
    """BI_RLE8/BI_RLE4 to bottom-up rows of 8-bit indices"""
    out = bytearray(width * height)
    x = y = p = 0
    while p + 1 < len(data) and y < height:
        count, value = data[p], data[p + 1]
        p += 2
        if count:
            for i in range(count):
                if x < width:
                    out[y * width + x] = value if bits == 8 else ((value >> 4) if i % 2 == 0 else (value & 0x0F))
                x += 1
        elif value == 0:
            x, y = 0, y + 1
        elif value == 1:
            break
        elif value == 2:
            if p + 1 >= len(data):
                break
            x += data[p]
            y += data[p + 1]
            p += 2
        else:
            for i in range(value):
                if bits == 8:
                    v = data[p + i] if p + i < len(data) else 0
                else:
                    b = data[p + i // 2] if p + i // 2 < len(data) else 0
                    v = (b >> 4) if i % 2 == 0 else (b & 0x0F)
                if x < width:
                    out[y * width + x] = v
                x += 1
            used = value if bits == 8 else (value + 1) // 2
            p += used + (used % 2)
    return bytes(out)

def dib_to_png(data, icon=False):
    """A DIB (an icon or cursor image, or a bitmap resource) as (png, width, height, bits per pixel). Icon images are twice as high as
    they are, for the AND mask that follows the colors, which gives transparency unless 32-bit colors have alpha of their own."""
    header_size = struct.unpack_from('<I', data, 0)[0]
    if header_size == 12:
        width, height, _, bits = struct.unpack_from('<HHHH', data, 4)
        compression, colors_used, palette_entry = 0, 0, 3
    else:
        width, height, _, bits, compression = struct.unpack_from('<iiHHI', data, 4)
        colors_used = struct.unpack_from('<I', data, 32)[0] if header_size >= 36 else 0
        palette_entry = 4
    top_down = height < 0
    height = abs(height)
    if icon:
        height //= 2
    if width <= 0 or height <= 0 or width > 16384 or height > 16384:
        raise ValueError('bad size %dx%d' % (width, height))
    offset = header_size
    masks = None
    if compression == 3 or compression == 6:  # BI_BITFIELDS, BI_ALPHABITFIELDS
        if header_size >= 52:
            masks = struct.unpack_from('<IIII' if header_size >= 56 else '<III', data, 40)
        else:
            count = 4 if compression == 6 else 3
            masks = struct.unpack_from('<%dI' % count, data, offset)
            offset += 4 * count
    elif compression not in (0, 1, 2):
        raise ValueError('compression %d' % compression)
    palette = []
    if bits <= 8:
        count = colors_used or (1 << bits)
        for i in range(count):
            b, g, r = data[offset + i * palette_entry:offset + i * palette_entry + 3]
            palette.append((r, g, b))
        offset += count * palette_entry
    rows = _rows_from_dib(data, width, height, bits, compression, palette, masks, offset, top_down)
    # 32-bit pixels whose alpha is all zero don't use it (older images): they're opaque, as other bit depths are
    alpha_used = bits == 32 and any(row[3::4].strip(b'\x00') for row in rows)
    if bits == 32 and not alpha_used:
        for row in rows:
            row[3::4] = b'\xFF' * width
    if icon and not alpha_used and compression == 0:
        # The AND mask: 1 bit per pixel, bottom-up, set where the image is transparent
        mask_offset = offset + ((width * bits + 31) // 32) * 4 * height
        mask_stride = ((width + 31) // 32) * 4
        for y in range(height):
            start = mask_offset + (height - 1 - y) * mask_stride
            line = data[start:start + mask_stride]
            if not line.strip(b'\x00'):
                continue
            row = rows[y]
            for x in range(min(width, len(line) * 8)):
                if line[x // 8] & (0x80 >> (x % 8)):
                    row[4 * x + 3] = 0
    return png_from_rows(width, height, rows), width, height, bits

# ---------------------------------------------------------------------------
# PE files
# ---------------------------------------------------------------------------

MACHINES = {0x14C: 'x86', 0x8664: 'AMD64', 0xAA64: 'ARM64', 0x1C4: 'ARM', 0xA641: 'ARM64EC', 0xA64E: 'ARM64X', 0: 'none'}
RT = {1: 'cursor', 2: 'bitmap', 3: 'icon', 4: 'menu', 5: 'dialog', 6: 'string', 7: 'fontdir', 8: 'font', 9: 'accelerator', 10: 'rcdata',
      11: 'messagetable', 12: 'groupcursor', 14: 'groupicon', 16: 'version', 17: 'dlginclude', 19: 'plugplay', 20: 'vxd',
      21: 'anicursor', 22: 'aniicon', 23: 'html', 24: 'manifest'}

class NotPe(ValueError):
    pass

class Pe:
    def __init__(self, data):
        self.data = data
        if data[:2] != b'MZ' or len(data) < 0x40:
            raise NotPe('not an MZ file')
        pe = struct.unpack_from('<I', data, 0x3C)[0]
        if data[pe:pe + 4] != b'PE\0\0':
            raise NotPe('not a PE file (16-bit, or not an executable)')
        self.machine, sections, self.timestamp = struct.unpack_from('<HHI', data, pe + 4)
        opt_size = struct.unpack_from('<H', data, pe + 20)[0]
        opt = pe + 24
        magic = struct.unpack_from('<H', data, opt)[0]
        if magic == 0x20B:
            dirs = opt + 112
        elif magic == 0x10B:
            dirs = opt + 96
        else:
            raise ValueError('optional header magic %#x' % magic)
        self.image_size = struct.unpack_from('<I', data, opt + 56)[0]
        count = struct.unpack_from('<I', data, dirs - 4)[0]
        self.dirs = [struct.unpack_from('<II', data, dirs + 8 * i) for i in range(min(count, 16))]
        self.sections = []
        for i in range(sections):
            vsize, va, raw_size, raw_ptr = struct.unpack_from('<IIII', data, opt + opt_size + 40 * i + 8)
            self.sections.append((va, max(vsize, raw_size), raw_size, raw_ptr))

    def offset(self, rva):
        for va, vsize, raw_size, raw_ptr in self.sections:
            if va <= rva < va + vsize:
                return raw_ptr + (rva - va) if rva - va < raw_size else None
        return rva if not self.sections and rva < len(self.data) else None

    def read(self, rva, size):
        off = self.offset(rva)
        if off is None:
            return b''
        return self.data[off:off + size]

    def directory(self, index):
        return self.dirs[index] if index < len(self.dirs) else (0, 0)

    def cstring(self, rva, limit=1024):
        off = self.offset(rva)
        if off is None:
            return ''
        end = self.data.find(b'\0', off, off + limit)
        return bytes(self.data[off:end if end >= 0 else off + limit]).decode('latin-1')

    def exports(self):
        rva, size = self.directory(0)
        if not rva or not size:
            return [], 0
        head = self.read(rva, 40)
        if len(head) < 40:
            return [], 0
        functions, names, functions_rva, names_rva, ordinals_rva = struct.unpack_from('<IIIII', head, 20)
        names = min(names, 65536)
        name_list = []
        named = set()
        name_rvas = self.read(names_rva, 4 * names)
        ordinals = self.read(ordinals_rva, 2 * names)
        for i in range(min(len(name_rvas) // 4, len(ordinals) // 2)):
            name_list.append(self.cstring(struct.unpack_from('<I', name_rvas, 4 * i)[0]))
            named.add(struct.unpack_from('<H', ordinals, 2 * i)[0])
        addresses = self.read(functions_rva, 4 * min(functions, 65536))
        unnamed = sum(1 for i in range(len(addresses) // 4) if i not in named and struct.unpack_from('<I', addresses, 4 * i)[0])
        return sorted(name_list), unnamed

    def resources(self):
        """Every resource: (type, name, language, data rva, size); type and name are ints or strings"""
        rva, size = self.directory(2)
        base = self.offset(rva) if rva else None
        if base is None:
            return []
        data = self.data
        out = []

        def entries(off):
            if off + 16 > len(data):
                return []
            named, ids = struct.unpack_from('<HH', data, off + 12)
            result = []
            for i in range(min(named + ids, 65536)):
                p = off + 16 + 8 * i
                if p + 8 > len(data):
                    break
                name, target = struct.unpack_from('<II', data, p)
                if name & 0x80000000:
                    q = base + (name & 0x7FFFFFFF)
                    length = struct.unpack_from('<H', data, q)[0]
                    name = bytes(data[q + 2:q + 2 + 2 * length]).decode('utf-16-le', 'replace')
                else:
                    name &= 0xFFFF
                result.append((name, target))
            return result

        for type_, t in entries(base):
            if not t & 0x80000000:
                continue
            for name, n in entries(base + (t & 0x7FFFFFFF)):
                if not n & 0x80000000:
                    continue
                for lang, leaf in entries(base + (n & 0x7FFFFFFF)):
                    if leaf & 0x80000000:
                        continue
                    p = base + leaf
                    if p + 8 > len(data):
                        continue
                    data_rva, data_size = struct.unpack_from('<II', data, p)
                    out.append((type_, name, lang, data_rva, data_size))
        return out

    def winmd(self):
        rva, size = self.directory(14)
        return bool(rva and size)

def key_of(value):
    return str(value)

# ---------------------------------------------------------------------------
# Resource formats
# ---------------------------------------------------------------------------

def read_sz(data, p):
    """A null-terminated UTF-16 string and the offset after it"""
    end = p
    while end + 1 < len(data) and (data[end] or data[end + 1]):
        end += 2
    return bytes(data[p:end]).decode('utf-16-le', 'replace'), end + 2

def read_sz_or_ord(data, p):
    first = struct.unpack_from('<H', data, p)[0] if p + 2 <= len(data) else 0
    if first == 0:
        return None, p + 2
    if first == 0xFFFF:
        return '#%d' % struct.unpack_from('<H', data, p + 2)[0], p + 4
    return read_sz(data, p)

def align4(p):
    return (p + 3) & ~3

def string_table(block, data):
    out = {}
    p = 0
    for i in range(16):
        if p + 2 > len(data):
            break
        length = struct.unpack_from('<H', data, p)[0]
        p += 2
        if length:
            out[(block - 1) * 16 + i] = bytes(data[p:p + 2 * length]).decode('utf-16-le', 'replace')
            p += 2 * length
    return out

def message_table(data):
    out = {}
    blocks = struct.unpack_from('<I', data, 0)[0]
    for b in range(min(blocks, 65536)):
        low, high, offset = struct.unpack_from('<III', data, 4 + 12 * b)
        p = offset
        for message in range(low, min(high, low + 100000) + 1):
            if p + 4 > len(data):
                break
            length, flags = struct.unpack_from('<HH', data, p)
            if length < 4:
                break
            raw = bytes(data[p + 4:p + length])
            text = raw.decode('utf-16-le', 'replace') if flags & 1 else raw.decode('cp1252', 'replace')
            out[message] = text.rstrip('\x00').rstrip('\r\n')
            p += length
    return out

CONTROL_CLASSES = {'#128': 'Button', '#129': 'Edit', '#130': 'Static', '#131': 'ListBox', '#132': 'ScrollBar', '#133': 'ComboBox'}

def dialog(data):
    extended = struct.unpack_from('<HH', data, 0) == (1, 0xFFFF)
    if extended:
        style = struct.unpack_from('<I', data, 12)[0]
        count = struct.unpack_from('<H', data, 16)[0]
        cx, cy = struct.unpack_from('<hh', data, 22)
        p = 26
    else:
        style = struct.unpack_from('<I', data, 0)[0]
        count = struct.unpack_from('<H', data, 8)[0]
        cx, cy = struct.unpack_from('<hh', data, 14)
        p = 18
    _, p = read_sz_or_ord(data, p)  # Menu
    _, p = read_sz_or_ord(data, p)  # Class
    title, p = read_sz(data, p)
    font = None
    if style & 0x40:  # DS_SETFONT (DS_SHELLFONT includes it)
        p += 6 if extended else 2
        font, p = read_sz(data, p)
    controls = []
    for _ in range(min(count, 4096)):
        p = align4(p)
        if p + (24 if extended else 18) > len(data):
            break
        if extended:
            control_id = struct.unpack_from('<i', data, p + 20)[0]
            p += 24
        else:
            control_id = struct.unpack_from('<H', data, p + 16)[0]
            p += 18
        cls, p = read_sz_or_ord(data, p)
        text, p = read_sz_or_ord(data, p)
        extra = struct.unpack_from('<H', data, p)[0] if p + 2 <= len(data) else 0
        p += 2 + extra
        controls.append([CONTROL_CLASSES.get(cls, cls), control_id, text])
    return {'title': title, 'size': [cx, cy], 'font': font, 'controls': controls}

def menu(data):
    """A menu's items as [path, id] (path: the texts of the item and the menus above it, joined by ' > ')"""
    items = []
    version = struct.unpack_from('<H', data, 0)[0]
    if version == 0:
        def walk(p, path, depth):
            while p + 2 <= len(data) and depth < 16:
                flags = struct.unpack_from('<H', data, p)[0]
                p += 2
                item_id = None
                if not flags & 0x10:
                    item_id = struct.unpack_from('<H', data, p)[0]
                    p += 2
                text, p = read_sz(data, p)
                separator = not text and not item_id and not flags & 0x10
                items.append([' > '.join(path + ['-' if separator else text]), item_id])
                if flags & 0x10:
                    p = walk(p, path + [text], depth + 1)
                if flags & 0x80:
                    break
            return p
        walk(4 + struct.unpack_from('<H', data, 2)[0], [], 0)
    elif version == 1:
        def walk_ex(p, path, depth):
            while p + 14 <= len(data) and depth < 16:
                item_type, _, item_id, flags = struct.unpack_from('<IIIH', data, p)
                p += 14
                text, p = read_sz(data, p)
                p = align4(p)
                items.append([' > '.join(path + ['-' if item_type & 0x800 else text]), item_id - (1 << 32) if item_id >= 1 << 31 else item_id])
                if flags & 0x01:
                    p = walk_ex(p + 4, path + [text], depth + 1)
                if flags & 0x80:
                    break
            return p
        walk_ex(4 + struct.unpack_from('<H', data, 2)[0], [], 0)
    return items

def file_version(data):
    i = bytes(data).find(struct.pack('<I', 0xFEEF04BD))
    if i < 0 or i + 16 > len(data):
        return None
    ms, ls = struct.unpack_from('<II', data, i + 8)
    return '%d.%d.%d.%d' % (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)

def icon_directory(data, cursor=False):
    """The entries of a group icon or group cursor resource: [(width, height, bits, image id)]"""
    _, kind, count = struct.unpack_from('<HHH', data, 0)
    entries = []
    for i in range(min(count, 256)):
        p = 6 + 14 * i
        if p + 14 > len(data):
            break
        if cursor:
            w, h, _, bits, _, image_id = struct.unpack_from('<HHHHIH', data, p)
            h //= 2
        else:
            w, h, _, _, _, bits, _, image_id = struct.unpack_from('<BBBBHHIH', data, p)
        entries.append((w or 256, h or 256, bits, image_id))
    return entries

def store_image(store, kind, data, cursor=False):
    """Stores an icon or cursor image (the data of an RT_ICON or RT_CURSOR resource, or an image of a .ico or .cur file) and returns
    [width, height, bits, hash], plus the hotspot for a cursor image"""
    hotspot = []
    if cursor:
        hotspot = list(struct.unpack_from('<HH', data, 0))
        data = data[4:]
    full = sha(data)
    if data[:8] == PNG_SIGNATURE:
        w, h, bits = png_rgba_size(data)
        hash_ = store.name(full, lambda x: image_path(kind, w, h, x, 'png'))
        store.put(image_path(kind, w, h, hash_, 'png'), bytes(data))
    else:
        header_size, w, h = struct.unpack_from('<Iii', data, 0)
        bits = struct.unpack_from('<H', data, 14)[0] if header_size >= 40 else struct.unpack_from('<H', data, 10)[0]
        if header_size == 12:
            w, h = struct.unpack_from('<HH', data, 4)
        h = abs(h) // 2
        hash_ = store.name(full, lambda x: image_path(kind, w, h, x, 'png'))
        path = image_path(kind, w, h, hash_, 'png')
        if not store.has(path):
            png, w, h, bits = dib_to_png(data, icon=True)
            store.put(path, png)
    return [w, h, bits, hash_] + hotspot

def store_bitmap(store, data):
    header_size = struct.unpack_from('<I', data, 0)[0]
    if header_size == 12:
        w, h = struct.unpack_from('<HH', data, 4)
    else:
        w, h = struct.unpack_from('<ii', data, 4)
    w, h = abs(w), abs(h)
    hash_ = store.name(sha(data), lambda x: image_path('bitmaps', w, h, x, 'png'), lambda x: image_path('bitmaps', w, h, x, 'bmp'))
    path = image_path('bitmaps', w, h, hash_, 'png')
    if not store.has(path):
        try:
            png, w, h, _ = dib_to_png(data)
            store.put(path, png)
        except (ValueError, struct.error, IndexError):
            # Not one this script decodes: kept as a .bmp file, which browsers show too
            header = b'BM' + struct.pack('<IHHI', 14 + len(data), 0, 0, 14 + header_size)
            store.put(image_path('bitmaps', w, h, hash_, 'bmp'), header + bytes(data))
            return [w, h, hash_, 'bmp']
    return [w, h, hash_]

def read_pe(store, data, name):
    """What an executable holds, as the JSON stored for its version"""
    pe = Pe(data)
    info = {'kind': 'pe', 'name': name, 'machine': MACHINES.get(pe.machine, '%#x' % pe.machine), 'timestamp': pe.timestamp,
            'imageSize': pe.image_size}
    exports, unnamed = pe.exports()
    if exports or unnamed:
        info['exports'] = exports
        if unnamed:
            info['exportsByOrdinal'] = unnamed
    resources = pe.resources()
    by_type = collections.defaultdict(list)
    table = []
    for type_, res_name, lang, rva, size in resources:
        content = pe.read(rva, size)
        if type_ != 16:
            table.append([type_, res_name, lang, size, h16(content)])
        by_type[type_].append((res_name, lang, content))
    if table:
        info['resources'] = sorted(table, key=lambda r: (str(r[0]), str(r[1]), r[2]))
    for _, _, content in by_type.get(16, [])[:1]:
        info['version'] = file_version(content)

    def preferred(items):
        """One language of each resource: en-US, neutral, or else the first"""
        chosen = {}
        for res_name, lang, content in items:
            rank = 0 if lang == 0x409 else 1 if lang in (0, 0x400, 0x800) else 2
            key = key_of(res_name)
            if key not in chosen or rank < chosen[key][0]:
                chosen[key] = (rank, res_name, content)
        return {k: (v[1], v[2]) for k, v in chosen.items()}

    errors = []
    for group_type, image_type, kind, cursor in ((14, 3, 'icons', False), (12, 1, 'cursors', True)):
        if group_type not in by_type:
            continue
        images = {}
        for res_name, lang, content in by_type.get(image_type, []):
            if res_name not in images or lang == 0x409:
                images[res_name] = content
        groups = {}
        for key, (res_name, content) in preferred(by_type[group_type]).items():
            entries = []
            try:
                for w, h, bits, image_id in icon_directory(content, cursor):
                    image = images.get(image_id)
                    if image is None:
                        continue
                    try:
                        entries.append(store_image(store, kind, image, cursor))
                    except (ValueError, struct.error, IndexError) as e:
                        errors.append('%s %s image %s: %s' % (kind, key, image_id, e))
            except (ValueError, struct.error) as e:
                errors.append('%s %s: %s' % (kind, key, e))
            groups[key] = entries
        info[kind] = groups
    if 2 in by_type:
        bitmaps = {}
        for key, (_, content) in preferred(by_type[2]).items():
            try:
                bitmaps[key] = store_bitmap(store, content)
            except (ValueError, struct.error, IndexError) as e:
                errors.append('bitmap %s: %s' % (key, e))
        info['bitmaps'] = bitmaps
    images = {}
    for type_, items in by_type.items():
        if type_ in (1, 2, 3, 12, 14):
            continue
        for key, (_, content) in preferred(items).items():
            found = image_info(content[:4096]) if len(content) >= 16 else None
            if found:
                ext, w, h = found
                hash_ = store.name(sha(content), lambda x: image_path('images', w, h, x, ext))
                store.put(image_path('images', w, h, hash_, ext), bytes(content))
                images['%s/%s' % (key_of(type_), key)] = [w, h, hash_, ext]
            elif content[:5] == b'<svg ' or content[:5] == b'<?xml' and b'<svg' in content[:512]:
                hash_ = store.name(sha(content), lambda x: 'images/svg/%s/%s.svg' % (x[0], x))
                store.put('images/svg/%s/%s.svg' % (hash_[0], hash_), bytes(content))
                images['%s/%s' % (key_of(type_), key)] = [0, 0, hash_, 'svg']
    if images:
        info['images'] = images
    if 6 in by_type:
        strings = {}
        for _, (res_name, content) in sorted(preferred(by_type[6]).items(), key=lambda kv: str(kv[0])):
            if isinstance(res_name, int):
                strings.update(string_table(res_name, content))
        info['strings'] = {str(k): v for k, v in sorted(strings.items())}
    if 11 in by_type:
        messages = {}
        for _, (_, content) in preferred(by_type[11]).items():
            try:
                messages.update(message_table(content))
            except struct.error as e:
                errors.append('message table: %s' % e)
        info['messages'] = {str(k): v for k, v in sorted(messages.items())}
    for type_, kind, reader in ((5, 'dialogs', dialog), (4, 'menus', menu)):
        if type_ in by_type:
            found = {}
            for key, (_, content) in preferred(by_type[type_]).items():
                try:
                    found[key] = reader(content)
                except (struct.error, IndexError) as e:
                    errors.append('%s %s: %s' % (kind, key, e))
            info[kind] = found
    if errors:
        info['errors'] = errors[:50]
    return info

# Parts of a file's record that are compared on their own
PE_PARTS = ('exports', 'icons', 'cursors', 'bitmaps', 'images', 'strings', 'messages', 'dialogs', 'menus', 'resources', 'types')

# ---------------------------------------------------------------------------
# WinRT metadata (.winmd): ECMA-335 tables
# ---------------------------------------------------------------------------

# Coded indexes: (tag bits, the tables they point into, by tag)
CODED = {
    'TypeDefOrRef': (2, [2, 1, 27]), 'HasConstant': (2, [4, 8, 23]),
    'HasCustomAttribute': (5, [6, 4, 1, 2, 8, 9, 10, 0, 14, 23, 20, 17, 26, 27, 32, 35, 38, 39, 40, 42, 44, 43]),
    'HasFieldMarshal': (1, [4, 8]), 'HasDeclSecurity': (2, [2, 6, 32]), 'MemberRefParent': (3, [2, 1, 26, 6, 27]),
    'HasSemantics': (1, [20, 23]), 'MethodDefOrRef': (1, [6, 10]), 'MemberForwarded': (1, [4, 6]), 'Implementation': (2, [38, 35, 39]),
    'CustomAttributeType': (3, [None, None, 6, 10, None]), 'ResolutionScope': (2, [0, 26, 35, 1]), 'TypeOrMethodDef': (1, [2, 6]),
}
# Each table's columns: a byte count, 's'/'g'/'b' (an index into the string, GUID or blob heap), a table number (an index into it) or a
# coded index
TABLES = {
    0x00: [2, 's', 'g', 'g', 'g'], 0x01: ['ResolutionScope', 's', 's'], 0x02: [4, 's', 's', 'TypeDefOrRef', 0x04, 0x06], 0x03: [0x04],
    0x04: [2, 's', 'b'], 0x05: [0x06], 0x06: [4, 2, 2, 's', 'b', 0x08], 0x07: [0x08], 0x08: [2, 2, 's'], 0x09: [0x02, 'TypeDefOrRef'],
    0x0A: ['MemberRefParent', 's', 'b'], 0x0B: [2, 'HasConstant', 'b'], 0x0C: ['HasCustomAttribute', 'CustomAttributeType', 'b'],
    0x0D: ['HasFieldMarshal', 'b'], 0x0E: [2, 'HasDeclSecurity', 'b'], 0x0F: [2, 4, 0x02], 0x10: [4, 0x04], 0x11: ['b'],
    0x12: [0x02, 0x14], 0x13: [0x14], 0x14: [2, 's', 'TypeDefOrRef'], 0x15: [0x02, 0x17], 0x16: [0x17], 0x17: [2, 's', 'b'],
    0x18: [2, 0x06, 'HasSemantics'], 0x19: [0x02, 'MethodDefOrRef', 'MethodDefOrRef'], 0x1A: ['s'], 0x1B: ['b'],
    0x1C: [2, 'MemberForwarded', 's', 0x1A], 0x1D: [4, 0x04], 0x1E: [4, 4], 0x1F: [4], 0x20: [4, 2, 2, 2, 2, 4, 'b', 's', 's'],
    0x21: [4], 0x22: [4, 4, 4], 0x23: [2, 2, 2, 2, 4, 'b', 's', 's', 'b'], 0x24: [4, 0x23], 0x25: [4, 4, 4, 0x23], 0x26: [4, 's', 'b'],
    0x27: [4, 4, 's', 's', 'Implementation'], 0x28: [4, 4, 's', 'Implementation'], 0x29: [0x02, 0x02], 0x2A: [2, 2, 'TypeOrMethodDef', 's'],
    0x2B: ['MethodDefOrRef', 'b'], 0x2C: [0x2A, 'TypeDefOrRef'],
}
BASE_KINDS = {'System.Enum': 'enum', 'System.ValueType': 'struct', 'System.MulticastDelegate': 'delegate', 'System.Attribute': 'attribute'}

def read_winmd(pe, name):
    """The types a .winmd file defines, with the names of their members"""
    rva, size = pe.directory(14)
    cli = pe.read(rva, 72)
    md_rva, md_size = struct.unpack_from('<II', cli, 8)
    md = pe.read(md_rva, md_size)
    if md[:4] != b'BSJB':
        raise ValueError('no metadata')
    p = 16 + struct.unpack_from('<I', md, 12)[0]
    count = struct.unpack_from('<H', md, p + 2)[0]
    p += 4
    streams = {}
    for _ in range(count):
        offset, length = struct.unpack_from('<II', md, p)
        end = md.index(b'\0', p + 8)
        streams[md[p + 8:end].decode('latin-1')] = md[offset:offset + length]
        p = align4(end + 1)
    tables = streams.get('#~') or streams.get('#-')
    strings = streams.get('#Strings', b'')
    heap_sizes = tables[6]
    valid = struct.unpack_from('<Q', tables, 8)[0]
    p = 24
    rows = {}
    for t in range(64):
        if valid >> t & 1:
            rows[t] = struct.unpack_from('<I', tables, p)[0]
            p += 4
    sizes = {'s': 4 if heap_sizes & 1 else 2, 'g': 4 if heap_sizes & 2 else 2, 'b': 4 if heap_sizes & 4 else 2}

    def column_size(column):
        if isinstance(column, str) and column in sizes:
            return sizes[column]
        if isinstance(column, str):
            bits, targets = CODED[column]
            biggest = max(rows.get(t, 0) for t in targets if t is not None)
            return 2 if biggest < (1 << (16 - bits)) else 4
        return 2 if rows.get(column, 0) < 0x10000 else 4

    # Numbers in the schema are byte counts, except in these columns, where they're the table the column indexes
    INDEX_COLUMNS = {0x02: (4, 5), 0x03: (0,), 0x05: (0,), 0x06: (5,), 0x07: (0,), 0x09: (0,), 0x0F: (2,), 0x10: (1,), 0x12: (0, 1),
                     0x13: (0,), 0x15: (0, 1), 0x16: (0,), 0x18: (1,), 0x19: (0,), 0x1C: (3,), 0x1D: (1,), 0x24: (1,), 0x25: (3,),
                     0x29: (0, 1), 0x2C: (0,)}
    parsed = {}
    for t in sorted(rows):
        if t not in TABLES:
            raise ValueError('metadata table %#x' % t)
        widths = []
        for i, c in enumerate(TABLES[t]):
            if i in INDEX_COLUMNS.get(t, ()):
                widths.append(2 if rows.get(c, 0) < 0x10000 else 4)
            elif isinstance(c, int):
                widths.append(c)
            else:
                widths.append(column_size(c))
        row_size = sum(widths)
        fmt = '<' + ''.join({1: 'B', 2: 'H', 4: 'I'}[w] for w in widths)
        parsed[t] = [struct.unpack_from(fmt, tables, p + r * row_size) for r in range(rows[t])]
        p += row_size * rows[t]

    def string(index):
        end = strings.find(b'\0', index)
        return strings[index:end if end >= 0 else len(strings)].decode('utf-8', 'replace')

    typedefs = parsed.get(0x02, [])
    typerefs = parsed.get(0x01, [])

    def ranges(rows_, column, total):
        starts = [r[column] for r in rows_]
        return [(s, (starts[i + 1] if i + 1 < len(starts) else total + 1)) for i, s in enumerate(starts)]

    fields = parsed.get(0x04, [])
    methods = parsed.get(0x06, [])
    field_ranges = ranges(typedefs, 4, len(fields))
    method_ranges = ranges(typedefs, 5, len(methods))
    owned = collections.defaultdict(lambda: collections.defaultdict(list))
    for map_table, list_table, kind in ((0x15, 0x17, 'properties'), (0x12, 0x14, 'events')):
        maps = parsed.get(map_table, [])
        members = parsed.get(list_table, [])
        for (parent, *_), (start, end) in zip(maps, ranges(maps, 1, len(members))):
            for i in range(start, end):
                if 1 <= i <= len(members):
                    owned[parent][kind].append(string(members[i - 1][1]))
    enclosing = {nested: outer for nested, outer in parsed.get(0x29, [])}

    def full_name(index, depth=0):
        flags, type_name, namespace = typedefs[index - 1][:3]
        if index in enclosing and depth < 8:
            return full_name(enclosing[index], depth + 1) + '/' + string(type_name)
        ns = string(namespace)
        return (ns + '.' if ns else '') + string(type_name)

    def base_name(coded):
        tag, index = coded & 3, coded >> 2
        if tag == 1 and 1 <= index <= len(typerefs):
            ns = string(typerefs[index - 1][2])
            return (ns + '.' if ns else '') + string(typerefs[index - 1][1])
        if tag == 0 and 1 <= index <= len(typedefs):
            return full_name(index)
        return None

    types = {}
    for i, row in enumerate(typedefs, 1):
        flags, type_name, namespace, extends = row[:4]
        if string(type_name) == '<Module>':
            continue
        kind = 'interface' if flags & 0x20 else BASE_KINDS.get(base_name(extends), 'class')
        entry = {'kind': kind}
        start, end = method_ranges[i - 1]
        names = [string(methods[m - 1][3]) for m in range(start, end) if 1 <= m <= len(methods)
                 and (not methods[m - 1][2] & 0x800 or string(methods[m - 1][3]) == '.ctor')]
        if names:
            entry['methods'] = sorted(names)
        start, end = field_ranges[i - 1]
        names = [string(fields[f - 1][1]) for f in range(start, end) if 1 <= f <= len(fields) and string(fields[f - 1][1]) != 'value__']
        if names:
            entry['fields'] = names if kind == 'enum' else sorted(names)
        for kind_ in ('properties', 'events'):
            if owned[i][kind_]:
                entry[kind_] = sorted(owned[i][kind_])
        types[full_name(i)] = entry
    return {'kind': 'winmd', 'name': name, 'types': types}

# ---------------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------------

FONT_FILES = {'segoeicons.ttf', 'segmdl2.ttf', 'seguiemj.ttf', 'seguivar.ttf'}

def read_font(data, name):
    """A hash of each character's glyph (its outline, its variations and its color layers), and of each named glyph (emoji sequences
    have no character of their own, only a glyph name)"""
    tables = {}
    for i in range(struct.unpack_from('>H', data, 4)[0]):
        tag, _, offset, length = struct.unpack_from('>4sIII', data, 12 + 16 * i)
        tables[tag.decode('latin-1')] = data[offset:offset + length]
    num_glyphs = struct.unpack_from('>H', tables['maxp'], 4)[0]
    cmap = read_cmap(tables['cmap'])
    outlines = [b''] * num_glyphs
    if 'glyf' in tables and 'loca' in tables:
        long_offsets = struct.unpack_from('>h', tables['head'], 50)[0]
        loca = tables['loca']
        offsets = (struct.unpack_from('>%dI' % (num_glyphs + 1), loca) if long_offsets else
                   [2 * x for x in struct.unpack_from('>%dH' % (num_glyphs + 1), loca)])
        glyf = tables['glyf']
        outlines = [glyf[offsets[g]:offsets[g + 1]] for g in range(num_glyphs)]
    variations = [b''] * num_glyphs
    if 'gvar' in tables:
        gvar = tables['gvar']
        count, flags, array = struct.unpack_from('>HHI', gvar, 12)
        offsets = (struct.unpack_from('>%dI' % (count + 1), gvar, 20) if flags & 1 else
                   [2 * x for x in struct.unpack_from('>%dH' % (count + 1), gvar, 20)])
        for g in range(min(count, num_glyphs)):
            variations[g] = gvar[array + offsets[g]:array + offsets[g + 1]]
    layers = collections.defaultdict(list)
    if 'COLR' in tables:
        colr = tables['COLR']
        version, base_count, base_offset, layer_offset, layer_count = struct.unpack_from('>HHIIH', colr, 0)
        for i in range(base_count):
            glyph, first, count = struct.unpack_from('>HHH', colr, base_offset + 6 * i)
            for j in range(first, min(first + count, layer_count)):
                layer_glyph, palette = struct.unpack_from('>HH', colr, layer_offset + 4 * j)
                layers[glyph].append(struct.pack('>H', palette) + bytes(outlines[layer_glyph] if layer_glyph < num_glyphs else b''))
        if version >= 1:
            list_offset = struct.unpack_from('>I', colr, 14)[0]
            if list_offset:
                count = struct.unpack_from('>I', colr, list_offset)[0]
                records = [struct.unpack_from('>HI', colr, list_offset + 4 + 6 * i) for i in range(count)]
                bounds = sorted({offset for _, offset in records}) + [len(colr) - list_offset]
                for glyph, offset in records:
                    end = bounds[bounds.index(offset) + 1]
                    layers[glyph].append(colr[list_offset + offset:list_offset + end])

    def glyph_hash(g):
        if g >= num_glyphs:
            return None
        return h16(bytes(outlines[g]) + b'|' + bytes(variations[g]) + b'|' + b'|'.join(bytes(x) for x in layers.get(g, [])))

    # Sequences of characters drawn as one glyph (emoji with skin tones, ZWJ sequences, flags): GSUB's ligatures
    first_codepoint = {}
    for c, g in sorted(cmap.items(), reverse=True):
        first_codepoint[g] = c
    sequences = {}
    for components, glyph in gsub_ligatures(tables.get('GSUB', b'')):
        if all(g in first_codepoint for g in components):
            key = ' '.join('%04X' % first_codepoint[g] for g in components)
            sequences.setdefault(key, glyph_hash(glyph))
    names = {}
    post = tables.get('post', b'')
    if len(post) >= 34 and struct.unpack_from('>I', post, 0)[0] == 0x00020000:
        count = struct.unpack_from('>H', post, 32)[0]
        indexes = struct.unpack_from('>%dH' % count, post, 34)
        p = 34 + 2 * count
        custom = []
        while p < len(post):
            length = post[p]
            custom.append(bytes(post[p + 1:p + 1 + length]).decode('latin-1'))
            p += 1 + length
        for g, index in enumerate(indexes):
            if index >= 258 and index - 258 < len(custom):
                names[custom[index - 258]] = glyph_hash(g)
    return {'kind': 'font', 'name': name, 'family': font_name(tables.get('name', b'')), 'glyphs': num_glyphs,
            'codepoints': {'%04X' % c: glyph_hash(g) for c, g in sorted(cmap.items())}, 'sequences': dict(sorted(sequences.items())),
            'names': dict(sorted(names.items()))}

def gsub_ligatures(gsub):
    """(component glyphs, ligature glyph) of every ligature substitution in a GSUB table"""
    if len(gsub) < 10:
        return []
    lookups = struct.unpack_from('>H', gsub, 8)[0]
    count = struct.unpack_from('>H', gsub, lookups)[0]
    found = []

    def coverage(offset):
        fmt, n = struct.unpack_from('>HH', gsub, offset)
        if fmt == 1:
            return list(struct.unpack_from('>%dH' % n, gsub, offset + 4))
        glyphs = []
        for i in range(n):
            start, end, _ = struct.unpack_from('>HHH', gsub, offset + 4 + 6 * i)
            glyphs.extend(range(start, end + 1))
        return glyphs

    def ligature_subtable(offset):
        fmt, cover, sets = struct.unpack_from('>HHH', gsub, offset)
        if fmt != 1:
            return
        firsts = coverage(offset + cover)
        for i in range(min(sets, len(firsts))):
            set_offset = offset + struct.unpack_from('>H', gsub, offset + 6 + 2 * i)[0]
            for j in range(struct.unpack_from('>H', gsub, set_offset)[0]):
                lig = set_offset + struct.unpack_from('>H', gsub, set_offset + 2 + 2 * j)[0]
                glyph, components = struct.unpack_from('>HH', gsub, lig)
                found.append(((firsts[i],) + struct.unpack_from('>%dH' % (components - 1), gsub, lig + 4), glyph))

    for i in range(count):
        lookup = lookups + struct.unpack_from('>H', gsub, lookups + 2 + 2 * i)[0]
        kind, _, subtables = struct.unpack_from('>HHH', gsub, lookup)
        for j in range(subtables):
            sub = lookup + struct.unpack_from('>H', gsub, lookup + 6 + 2 * j)[0]
            sub_kind = kind
            if kind == 7:  # Extension: the subtable is further on
                sub_kind, extension = struct.unpack_from('>HI', gsub, sub + 2)
                sub += extension
            if sub_kind == 4:
                ligature_subtable(sub)
    return found

def read_cmap(table):
    subtables = {}
    for i in range(struct.unpack_from('>H', table, 2)[0]):
        platform, encoding, offset = struct.unpack_from('>HHI', table, 4 + 8 * i)
        subtables[(platform, encoding, struct.unpack_from('>H', table, offset)[0])] = offset
    for choice in ((3, 10, 12), (0, 6, 12), (0, 4, 12), (3, 1, 4), (0, 3, 4), (0, 1, 4), (0, 0, 4), (3, 0, 4)):
        if choice in subtables:
            offset = subtables[choice]
            mapping = {}
            if choice[2] == 12:
                for i in range(struct.unpack_from('>I', table, offset + 12)[0]):
                    start, end, glyph = struct.unpack_from('>III', table, offset + 16 + 12 * i)
                    for c in range(start, min(end, start + 0x10000) + 1):
                        mapping[c] = glyph + c - start
            else:
                segments = struct.unpack_from('>H', table, offset + 6)[0] // 2
                ends = offset + 14
                starts = ends + 2 * segments + 2
                deltas = starts + 2 * segments
                range_offsets = deltas + 2 * segments
                for i in range(segments):
                    end, start = struct.unpack_from('>H', table, ends + 2 * i)[0], struct.unpack_from('>H', table, starts + 2 * i)[0]
                    delta = struct.unpack_from('>h', table, deltas + 2 * i)[0]
                    range_offset = struct.unpack_from('>H', table, range_offsets + 2 * i)[0]
                    for c in range(start, end + 1):
                        if c == 0xFFFF:
                            continue
                        if range_offset:
                            at = range_offsets + 2 * i + range_offset + 2 * (c - start)
                            g = struct.unpack_from('>H', table, at)[0] if at + 2 <= len(table) else 0
                            g = (g + delta) & 0xFFFF if g else 0
                        else:
                            g = (c + delta) & 0xFFFF
                        if g:
                            mapping[c] = g
            return mapping
    return {}

def font_name(table):
    if len(table) < 6:
        return None
    count, strings = struct.unpack_from('>HH', table, 2)
    for i in range(count):
        platform, encoding, language, name_id, length, offset = struct.unpack_from('>HHHHHH', table, 6 + 12 * i)
        if name_id == 4 and platform == 3 and language == 0x409:
            return bytes(table[strings + offset:strings + offset + length]).decode('utf-16-be', 'replace')
    return None

# ---------------------------------------------------------------------------
# Icon and cursor files (.ico, .cur, .ani)
# ---------------------------------------------------------------------------

def read_icon_file(store, data):
    """The images of an .ico or .cur file, stored with the icons or cursors"""
    _, kind, count = struct.unpack_from('<HHH', data, 0)
    frames = []
    for i in range(min(count, 256)):
        _, _, _, _, a, b, size, offset = struct.unpack_from('<BBBBHHII', data, 6 + 16 * i)
        image = data[offset:offset + size]
        if kind == 2:
            frames.append(store_image(store, 'cursors', struct.pack('<HH', a, b) + bytes(image), cursor=True))
        else:
            frames.append(store_image(store, 'icons', image))
    return kind, frames

def read_ani(store, data, name):
    if data[:4] != b'RIFF' or data[8:12] != b'ACON':
        raise ValueError('not an animated cursor')
    info = {'kind': 'ani', 'name': name, 'frames': []}
    p = 12
    while p + 8 <= len(data):
        tag, length = data[p:p + 4], struct.unpack_from('<I', data, p + 4)[0]
        body = data[p + 8:p + 8 + length]
        if tag == b'anih' and len(body) >= 36:
            _, frames, steps, _, _, _, _, rate, flags = struct.unpack_from('<9I', body, 0)
            info.update({'steps': steps, 'rate': rate, 'flags': flags})
        elif tag == b'rate':
            info['rates'] = list(struct.unpack_from('<%dI' % (len(body) // 4), body))
        elif tag == b'seq ':
            info['sequence'] = list(struct.unpack_from('<%dI' % (len(body) // 4), body))
        elif tag == b'LIST' and body[:4] == b'fram':
            q = 4
            while q + 8 <= len(body):
                inner, size = body[q:q + 4], struct.unpack_from('<I', body, q + 4)[0]
                if inner == b'icon':
                    info['frames'].append(read_icon_file(store, body[q + 8:q + 8 + size])[1])
                q += 8 + size + (size & 1)
        p += 8 + length + (length & 1)
    return info

# ---------------------------------------------------------------------------
# Package resource indexes (.pri): the resources of the shell's and system apps' UI (strings in every language, images, compiled XAML)
# ---------------------------------------------------------------------------

PRI_VALUE_TYPES = {0: 'string', 1: 'path', 2: 'data', 3: 'asciiString', 4: 'utf8String', 5: 'asciiPath', 6: 'utf8Path'}
PRI_QUALIFIERS = {0: 'Language', 1: 'Contrast', 2: 'Scale', 3: 'HomeRegion', 4: 'TargetSize', 5: 'LayoutDirection', 6: 'Theme',
                  7: 'AlternateForm', 8: 'DXFeatureLevel', 9: 'Configuration', 10: 'DeviceFamily', 11: 'Custom'}
PRI_LEFT_OUT = {'MicrosoftInternalMetadata/ContentChecksumValue'}  # A checksum of the file's resources, different in every build

def _pri_string(b, pos):
    """A null-terminated UTF-16 string"""
    end = pos
    while end + 1 < len(b) and (b[end] or b[end + 1]):
        end += 2
    return bytes(b[pos:end]).decode('utf-16-le', 'replace')

def pri_sections(data):
    """[(name, content)] of a .pri file's sections"""
    if bytes(data[:8]) not in (b'mrm_pri0', b'mrm_pri1', b'mrm_pri2', b'mrm_pri3', b'mrm_prif'):
        raise ValueError('not a .pri file')
    size, toc, start = struct.unpack_from('<III', data, 12)
    count = struct.unpack_from('<H', data, 24)[0]
    if size != len(data):
        raise ValueError('a .pri file of %d bytes, %d here' % (size, len(data)))
    sections = []
    for i in range(count):
        name = bytes(data[toc + 32 * i:toc + 32 * i + 16]).rstrip(b'\0 ').decode('latin-1')
        offset, length = struct.unpack_from('<II', data, toc + 32 * i + 24)
        p = start + offset
        if bytes(data[p:p + 16]).rstrip(b'\0 ').decode('latin-1') != name or struct.unpack_from('<I', data, p + length - 8)[0] != 0xDEF5FADE:
            raise ValueError('section %d (%s) of the .pri file is damaged' % (i, name))
        sections.append((name, data[p + 32:p + length - 8]))  # (Without the section's header and trailer)
    return sections

def pri_schema(b, extended):
    """The full names of a hierarchical schema's items ('Resources/Name', 'Files/Assets/Logo.png'), by their index, and its name"""
    b = bytes(b)
    _, unique_length, name_length, _ = struct.unpack_from('<HHHH', b, 0)
    p = 8
    wide_names = False
    if extended:
        tag = bytes(b[p:p + 16]).rstrip(b'\0 ').decode('latin-1')
        if tag not in ('[def_hnamesx]', '[def_hnames]'):
            raise ValueError('schema names: %r' % tag)
        wide_names = tag == '[def_hnamesx]'
        p += 16
    _, _, _, _, scopes, items = struct.unpack_from('<HHIIII', b, p)
    p += 20
    unique = _pri_string(b, p)
    p += (unique_length + name_length) * 2
    _, _, _, total, scopes2, items2, unicode_length, _ = struct.unpack_from('<HHHIIIII', b, p)
    p += 26 + (4 if wide_names else 0)
    if (total, scopes2, items2) != (scopes + items, scopes, items):
        raise ValueError("the schema's counts don't agree")
    nodes = []
    for _ in range(scopes + items):
        parent, _, _, _, flags, name_offset, index = struct.unpack_from('<HHHBBHH', b, p)
        nodes.append((parent, bool(flags & 0x10), bool(flags & 0x20), name_offset | ((flags & 0xF) << 16), index))
        p += 12
    p += scopes * 8 + items * 2  # (Each scope's children, and the items by index)
    unicode_at, ascii_at = p, p + unicode_length * 2
    names = [b[ascii_at + offset:b.index(b'\0', ascii_at + offset)].decode('latin-1') if ascii else _pri_string(b, unicode_at + offset * 2)
             for _, _, ascii, offset, _ in nodes]

    def full(i):
        parts = []
        while i and nodes[i][0] != i:  # (Up to the root scope, whose name isn't part of the resources' names)
            parts.append(names[i])
            i = nodes[i][0]
        return '/'.join(reversed(parts))
    return unique, {index: full(i) for i, (_, is_scope, _, _, index) in enumerate(nodes) if not is_scope}

def pri_decisions(b):
    """Each decision's qualifier sets: [[((qualifier, value), ...), ...], ...]"""
    n_distinct, n_qualifiers, n_sets, n_decisions, n_index, _ = struct.unpack_from('<6H', b, 0)
    p = 12
    decisions = [struct.unpack_from('<HH', b, p + 4 * i) for i in range(n_decisions)]
    p += 4 * n_decisions
    sets = [struct.unpack_from('<HH', b, p + 4 * i) for i in range(n_sets)]
    p += 4 * n_sets
    qualifiers = [struct.unpack_from('<H', b, p + 8 * i)[0] for i in range(n_qualifiers)]
    p += 8 * n_qualifiers
    distinct = [struct.unpack_from('<HHHHI', b, p + 12 * i) for i in range(n_distinct)]
    p += 12 * n_distinct
    index = struct.unpack_from('<%dH' % n_index, b, p)
    p += 2 * n_index
    values = [(PRI_QUALIFIERS.get(d[1], str(d[1])), _pri_string(b, p + d[4] * 2)) for d in distinct]
    qualifier_sets = [tuple(values[qualifiers[index[first + j]]] for j in range(count)) for first, count in sets]
    return [[qualifier_sets[index[first + j]] for j in range(count)] for first, count in decisions]

def pri_data_items(b):
    _, n_strings, n_blobs, _ = struct.unpack_from('<IHHI', b, 0)
    at = 12 + n_strings * 4 + n_blobs * 8
    items = []
    for i in range(n_strings):
        offset, length = struct.unpack_from('<HH', b, 12 + 4 * i)
        items.append(b[at + offset:at + offset + length])
    for i in range(n_blobs):
        offset, length = struct.unpack_from('<II', b, 12 + n_strings * 4 + 8 * i)
        items.append(b[at + offset:at + offset + length])
    return items

def pri_resources(data):
    """The names of a .pri file's resource maps (its package and those it was merged with), and its resources: [(name, [(qualifiers,
    value type, value), ...]), ...]"""
    sections = pri_sections(data)
    read = {}

    def section(i, reader):
        if i not in read:
            read[i] = reader(sections[i][1])
        return read[i]
    maps, resources = [], []
    for name, b in sections:
        if name not in ('[mrm_res_map__]', '[mrm_res_map2_]'):
            continue
        environment_length, _, schema_i, schema_ref_length, decisions_i, n_types, n_item_groups, n_groups, n_infos, n_candidates, _, large_length = \
            struct.unpack_from('<8HIIII', b, 0)
        p = 32 + environment_length + schema_ref_length
        types = [struct.unpack_from('<I', b, p + 8 * i + 4)[0] for i in range(n_types)]
        p += 8 * n_types
        item_groups = [struct.unpack_from('<HH', b, p + 4 * i) for i in range(n_item_groups)]
        p += 4 * n_item_groups
        groups = [struct.unpack_from('<HH', b, p + 4 * i) for i in range(n_groups)]
        p += 4 * n_groups
        infos = [struct.unpack_from('<HH', b, p + 4 * i) for i in range(n_infos)]
        p += 4 * n_infos
        if large_length:  # The same tables with 32-bit numbers, for a map too big for 16-bit ones
            n_item_groups, n_groups, n_infos = struct.unpack_from('<III', b, p)
            q = p + 12
            item_groups += [struct.unpack_from('<II', b, q + 8 * i) for i in range(n_item_groups)]
            q += 8 * n_item_groups
            groups += [struct.unpack_from('<II', b, q + 8 * i) for i in range(n_groups)]
            q += 8 * n_groups
            infos += [struct.unpack_from('<II', b, q + 8 * i) for i in range(n_infos)]
            p += large_length
        candidates = []
        for _ in range(n_candidates):
            kind, value_type = b[p], types[b[p + 1]]
            if kind == 1:  # In a data item section
                item, data_section = struct.unpack_from('<HH', b, p + 4)
                candidates.append((value_type, data_section, item))
            elif kind == 0:  # In this section, after the candidates
                length, offset = struct.unpack_from('<HI', b, p + 2)
                candidates.append((value_type, None, (offset, length)))
            else:
                raise ValueError('candidate kind %d' % kind)
            p += 8
        strings_at = p
        package, names = section(schema_i, lambda x: pri_schema(x, sections[schema_i][0] == '[mrm_hschemaex]'))
        decisions = section(decisions_i, pri_decisions)
        maps.append(package)
        for first_item, group in item_groups:
            size, first_info = groups[group] if group < len(groups) else (1, group - len(groups))
            for k in range(size):
                decision, first_candidate = infos[first_info + k]
                values = []
                for j, qualifiers in enumerate(decisions[decision]):
                    value_type, data_section, where = candidates[first_candidate + j]
                    if data_section is None:
                        value = b[strings_at + where[0]:strings_at + where[0] + where[1]]
                    else:
                        value = section(data_section, pri_data_items)[where]
                    values.append((qualifiers, PRI_VALUE_TYPES.get(value_type, str(value_type)), value))
                resources.append((names.get(first_item + k, '#%d' % (first_item + k)), values))
    return maps, resources

def xbf_strings(data):
    """The strings of a compiled XAML file's (XBF version 2) string table, which has the names of its elements, properties, resources
    and x:Uid and x:Name values, and its literal text, and the hash its header has of the XAML it was compiled from; None if it isn't one"""
    if len(data) < 136 or bytes(data[:4]) != b'XBF\0' or struct.unpack_from('<I', data, 12)[0] != 2:
        return None
    p = struct.unpack_from('<Q', data, 20)[0] + 12  # (The tables' offsets count from the end of the first three numbers)
    strings = []
    for _ in range(struct.unpack_from('<I', data, p)[0]):
        length = struct.unpack_from('<I', data, p + 4)[0]
        strings.append(bytes(data[p + 8:p + 8 + 2 * length]).decode('utf-16-le', 'replace'))
        p += 4 + 2 * length + 2  # (Each string ends with a null character)
    return sorted(set(strings)), bytes(data[68:84]).decode('ascii', 'replace')

def pri_english(resources):
    """The English and language-neutral values of a .pri file's resources (pri_resources()): {key: (rank, value type, value, resource
    name)}, the key being the resource's name with its qualifiers other than the language, and the languages it has values in"""
    languages = set()
    chosen = {}  # key -> ((0) for en-US, (1) for neutral, (2, ...) for another English, value type, value, the resource's name)
    for res_name, values in resources:
        if res_name in PRI_LEFT_OUT:
            continue
        for qualifiers, value_type, value in values:
            language = next((v for q, v in qualifiers if q == 'Language'), None)
            language = language and language.lower()
            if language:
                languages.add(language)
                if language != 'en' and not language.startswith('en-'):
                    continue
            if 'path' in value_type.lower():
                continue  # (A path to one of the package's files, which are read on their own)
            other = ', '.join('%s=%s' % qv for qv in sorted(qualifiers) if qv[0] != 'Language')
            key = '%s (%s)' % (res_name, other) if other else res_name
            rank = (0,) if language == 'en-us' else (1,) if not language else (2, language != 'en-gb', language)
            if key not in chosen or rank < chosen[key][0]:
                chosen[key] = (rank, value_type, value, res_name)
    return chosen, languages

def pri_text(value_type, value):
    """A .pri string's text, or None for a value that isn't a string"""
    if value_type not in ('string', 'asciiString', 'utf8String'):
        return None
    encoding = {'string': 'utf-16-le', 'asciiString': 'latin-1'}.get(value_type, 'utf-8')
    return bytes(value).decode(encoding, 'replace').rstrip('\0')

def pri_strings(data):
    """A .pri file's English and language-neutral strings, as read_pri() keeps them"""
    chosen, _ = pri_english(pri_resources(data)[1])
    found = {key: pri_text(value_type, value) for key, (_, value_type, value, _) in chosen.items()}
    return {key: text for key, text in sorted(found.items()) if text is not None}

def read_pri(store, data, name):
    """What a .pri file holds that's kept: its English and language-neutral strings, its images (stored like an executable's), the string
    table of each compiled XAML page, and the other files it holds (sounds, videos and Lottie animations stored whole, of the others
    their hash and size). Resources for other languages are left out, as only the English .mui files are read, and so is the file
    itself. English is en-US, else another English (en-GB first) where a resource has neither an en-US nor a language-neutral value:
    all the Take a Test app's strings are en-GB."""
    maps, resources = pri_resources(data)
    info = {'kind': 'pri', 'name': name, 'resourceMaps': maps, 'resources': len(resources)}
    chosen, languages = pri_english(resources)
    info['languages'] = sorted(languages)
    strings, images, icons, xaml, files, errors = {}, {}, {}, {}, {}, []
    for key, (_, value_type, value, res_name) in sorted(chosen.items()):
        text = pri_text(value_type, value)
        if text is not None:
            strings[key] = text
            continue
        value = bytes(value)
        ext = os.path.splitext(res_name)[1].lower()
        found = image_info(value[:1 << 20]) if len(value) >= 16 else None
        if found:
            image_ext, w, h = found
            hash_ = store.name(sha(value), lambda x: image_path('images', w, h, x, image_ext))
            store.put(image_path('images', w, h, hash_, image_ext), value)
            images[key] = [w, h, hash_, image_ext]
        elif value[:5] == b'<svg ' or (value.lstrip()[:5] == b'<?xml' and b'<svg' in value[:512]):
            hash_ = store.name(sha(value), lambda x: 'images/svg/%s/%s.svg' % (x[0], x))
            store.put('images/svg/%s/%s.svg' % (hash_[0], hash_), value)
            images[key] = [0, 0, hash_, 'svg']
        elif ext == '.xbf':
            found = None
            try:
                found = xbf_strings(value)
            except (struct.error, IndexError) as e:
                errors.append('%s: %s' % (key, e))
            xaml[key] = [h16(value)] + (list(found[::-1]) if found else [None, []])
        else:
            if ext == '.ico' and value[:4] == b'\0\0\1\0':
                try:
                    icons[key] = read_icon_file(store, value)[1]
                    continue
                except (ValueError, struct.error, IndexError) as e:
                    errors.append('%s: %s' % (key, e))
            if ext == '.svgz':
                # A compressed SVG: stored as an SVG, so that a browser shows it
                try:
                    svg = gzip.decompress(value)
                except (OSError, EOFError, zlib.error) as e:
                    svg = None
                    errors.append('%s: %s' % (key, e))
                if svg is not None:
                    hash_ = store.name(sha(svg), lambda x: 'images/svg/%s/%s.svg' % (x[0], x))
                    store.put('images/svg/%s/%s.svg' % (hash_[0], hash_), svg)
                    images[key] = [0, 0, hash_, 'svg']
                    continue
            if ext in KEPT_EXTENSIONS or (ext == '.json' and is_lottie(value)):
                hash_ = store.name(sha(value), lambda x: 'files/shell/%s/%s%s' % (x[0], x, ext))
                files[key] = [hash_, len(value), store.put('files/shell/%s/%s%s' % (hash_[0], hash_, ext), value)]
            else:
                files[key] = [h16(value), len(value)]  # (Not stored: a script, a web page, ...)
    for part, value in (('strings', strings), ('images', images), ('icons', icons), ('xaml', xaml), ('files', files)):
        if value:
            info[part] = value
    if errors:
        info['errors'] = errors[:50]
    return info

# Parts of a .pri file's record that are compared on their own
PRI_PARTS = ('strings', 'images', 'icons', 'xaml', 'files')

# ---------------------------------------------------------------------------
# Registry hives (regf)
# ---------------------------------------------------------------------------

class Hive:
    def __init__(self, path):
        with open(path, 'rb') as f:
            self.data = f.read()
        if self.data[:4] != b'regf':
            raise ValueError('not a registry hive')
        self.root = struct.unpack_from('<I', self.data, 36)[0]

    def cell(self, offset):
        return 0x1000 + offset + 4

    def key(self, offset):
        d = self.data
        p = self.cell(offset)
        if d[p:p + 2] != b'nk':
            raise ValueError('not a key')
        flags = struct.unpack_from('<H', d, p + 2)[0]
        subkeys, subkey_list, values, value_list = struct.unpack_from('<I4xI4xII', d, p + 20)
        length = struct.unpack_from('<H', d, p + 72)[0]
        raw = d[p + 76:p + 76 + length]
        name = raw.decode('latin-1') if flags & 0x20 else raw.decode('utf-16-le', 'replace')
        return name, subkeys, subkey_list, values, value_list

    def children(self, offset):
        _, count, subkey_list, _, _ = self.key(offset)
        if not count or subkey_list == 0xFFFFFFFF:
            return []
        out = []

        def walk(list_offset, depth):
            p = self.cell(list_offset)
            sig, n = self.data[p:p + 2], struct.unpack_from('<H', self.data, p + 2)[0]
            if sig in (b'lf', b'lh'):
                out.extend(struct.unpack_from('<I', self.data, p + 4 + 8 * i)[0] for i in range(n))
            elif sig == b'li':
                out.extend(struct.unpack_from('<I', self.data, p + 4 + 4 * i)[0] for i in range(n))
            elif sig == b'ri' and depth < 4:
                for i in range(n):
                    walk(struct.unpack_from('<I', self.data, p + 4 + 4 * i)[0], depth + 1)
        walk(subkey_list, 0)
        return out

    def values(self, offset):
        _, _, _, count, value_list = self.key(offset)
        if not count or value_list == 0xFFFFFFFF:
            return {}
        d = self.data
        out = {}
        p = self.cell(value_list)
        for i in range(min(count, 100000)):
            q = self.cell(struct.unpack_from('<I', d, p + 4 * i)[0])
            if d[q:q + 2] != b'vk':
                continue
            length, size, data_offset, value_type, flags = struct.unpack_from('<HIIIH', d, q + 2)
            raw_name = d[q + 20:q + 20 + length]
            name = raw_name.decode('latin-1') if flags & 1 else raw_name.decode('utf-16-le', 'replace')
            if size & 0x80000000:
                raw = struct.pack('<I', data_offset)[:size & 0x7FFFFFFF]
            else:
                r = self.cell(data_offset)
                if size > 16344 and d[r:r + 2] == b'db':
                    segments, segment_list = struct.unpack_from('<HI', d, r + 2)
                    s = self.cell(segment_list)
                    raw = b''.join(d[self.cell(struct.unpack_from('<I', d, s + 4 * j)[0]):][:16344] for j in range(segments))[:size]
                else:
                    raw = d[r:r + size]
            out[name] = registry_value(value_type, raw)
        return out

    def find(self, path):
        offset = self.root
        for part in path.split('\\'):
            for child in self.children(offset):
                if self.key(child)[0].lower() == part.lower():
                    offset = child
                    break
            else:
                return None
        return offset

    def export(self, offset, depth):
        node = {}
        values = self.values(offset)
        if values:
            node['values'] = dict(sorted(values.items()))
        if depth > 0:
            keys = {}
            for child in self.children(offset):
                keys[self.key(child)[0]] = self.export(child, depth - 1)
            if keys:
                node['keys'] = dict(sorted(keys.items(), key=lambda kv: kv[0].lower()))
        return node

def registry_value(value_type, raw):
    if value_type in (1, 2):
        return raw.decode('utf-16-le', 'replace').split('\x00', 1)[0]
    if value_type == 7:
        return [s for s in raw.decode('utf-16-le', 'replace').split('\x00') if s]
    if value_type == 4 and len(raw) >= 4:
        return struct.unpack_from('<I', raw)[0]
    if value_type == 11 and len(raw) >= 8:
        return struct.unpack_from('<Q', raw)[0]
    return raw.hex() if len(raw) <= 64 else 'binary, %d bytes, %s' % (len(raw), h16(raw))

# The registry keys recorded: (hive, key, how many levels of subkeys)
REGISTRY_KEYS = {
    'policyManager': ('SOFTWARE', r'Microsoft\PolicyManager\default', 8),          # MDM/CSP policy definitions
    'etwProviders': ('SOFTWARE', r'Microsoft\Windows\CurrentVersion\WINEVT\Publishers', 1),
    'activatableClasses': ('SOFTWARE', r'Microsoft\WindowsRuntime\ActivatableClassId', 1),
    'services': ('SYSTEM', r'{controlset}\Services', 2),
}

def read_registry(config_dir, store):
    """The registry keys above, each stored by hash; returns {name: hash}"""
    found = {}
    hives = {}
    for name in ('SOFTWARE', 'SYSTEM'):
        path = os.path.join(config_dir, name)
        try:
            hives[name] = Hive(path)
        except (OSError, ValueError) as e:
            log('Registry hive %s: %s' % (name, e))
    if 'SYSTEM' in hives:
        select = hives['SYSTEM'].find('Select')
        current = hives['SYSTEM'].values(select).get('Current', 1) if select is not None else 1
        control_set = 'ControlSet%03d' % current
    for label, (hive_name, key, depth) in REGISTRY_KEYS.items():
        hive = hives.get(hive_name)
        if not hive:
            continue
        offset = hive.find(key.replace('{controlset}', control_set) if '{controlset}' in key else key)
        if offset is None:
            log('Registry: no %s\\%s' % (hive_name, key))
            continue
        tree = hive.export(offset, depth)
        hash_ = store.name(digest(tree), lambda x: 'registry/%s/%s.json' % (x[:2], x))
        store.put_json('registry/%s/%s.json' % (hash_[:2], hash_), tree)
        found[label] = hash_
    return found

# ---------------------------------------------------------------------------
# Text files, which aren't stored: what's read from them instead
# ---------------------------------------------------------------------------

def local(tag):
    """An XML element's name without its namespace"""
    return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else ''

def xml_root(data):
    """An XML file's root element (UTF-8 or UTF-16), its elements named without their namespaces"""
    data = bytes(data)
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError, ValueError):
        # (Its declaration names another encoding than it has, or one Python doesn't know, such as "unicode": read again from its text,
        # without the declaration)
        text = decode_text(data)
        root = ET.fromstring(re.sub(r'^\s*<\?xml[^>]*\?>', '', text))
    for el in root.iter():
        el.tag = local(el.tag)
    return root

def decode_text(data):
    """A text file's text: UTF-16 with a byte order mark, else UTF-8 (with or without one), else Windows-1252"""
    data = bytes(data)
    if data[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return data.decode('utf-16', 'replace')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('cp1252', 'replace')

def child_text(el, path):
    """The text of el's first element at path, stripped, or None"""
    found = el.find(path) if el is not None else None
    return found.text.strip() if found is not None and found.text and found.text.strip() else None

# Group Policy templates (Windows\PolicyDefinitions: the .admx files and the English .adml files with their text)

def parse_admx(data):
    """A Group Policy template's namespace, the prefixes it uses for others', and its categories, Windows versions (supportedOn
    definitions) and policies"""
    root = xml_root(data)
    t = {'namespace': None, 'prefixes': {}, 'categories': {}, 'supported': {}, 'policies': []}
    for el in root.iterfind('policyNamespaces/*'):
        t['prefixes'][el.get('prefix')] = el.get('namespace')
        if el.tag == 'target':
            t['namespace'] = el.get('namespace')
    for el in root.iterfind('categories/category'):
        parent = el.find('parentCategory')
        t['categories'][el.get('name')] = (el.get('displayName'), parent.get('ref') if parent is not None else None)
    for el in root.iterfind('supportedOn/definitions/definition'):
        t['supported'][el.get('name')] = el.get('displayName')
    t['policies'] = root.findall('policies/policy')
    return t

def parse_adml(data):
    """A Group Policy template's text (.adml): its strings and its presentations (the controls of policies' settings), by ID"""
    root = xml_root(data)
    strings = {el.get('id'): (el.text or '').strip() for el in root.iterfind('resources/stringTable/string')}
    presentations = {el.get('id'): el for el in root.iterfind('resources/presentationTable/presentation')}
    return strings, presentations

def gp_value(el):
    """A value of a Group Policy setting (an enabledValue, an item's value, ...): 'decimal 1', 'string ...', 'delete'"""
    for c in (el if el is not None else []):
        if c.tag in ('decimal', 'longDecimal'):
            return '%s %s' % (c.tag, c.get('value'))
        if c.tag == 'string':
            return 'string %s' % (c.text or '')
        if c.tag == 'delete':
            return 'delete'
    return ''

GP_ELEMENT_ATTRIBUTES = ('key', 'valueName', 'required', 'minValue', 'maxValue', 'maxLength', 'maxStrings', 'expandable', 'valuePrefix',
                         'additive', 'explicitValue', 'storeAsText', 'soft', 'clientExtension')

def group_policy(files):
    """The policies of a build's Group Policy templates, files being {path: data} of its .admx files and English .adml files: for each
    template, {policy name: what it is}, with the text of its .adml file and the names of the categories and Windows versions other
    templates define. Returns ({template name (lower case): {'file': file name, 'policies': {...}}}, errors)."""
    admx, adml, errors = {}, {}, []
    for rel, data in files.items():
        name = rel.rsplit('\\', 1)[-1]
        base, ext = os.path.splitext(name.lower())
        try:
            if ext == '.admx':
                admx[base] = dict(parse_admx(data), file=name)
            elif ext == '.adml':
                adml[base] = parse_adml(data)
        except (ET.ParseError, ValueError) as e:
            errors.append('%s: %s' % (rel, e))
    by_namespace = {}
    for base, t in admx.items():
        t['strings'], t['presentations'] = adml.get(base, ({}, {}))
        if t['namespace']:
            by_namespace.setdefault(t['namespace'], t)

    def text(t, ref):
        m = re.fullmatch(r'\$\(string\.(.*)\)', ref or '')
        return t['strings'].get(m.group(1), ref) if m else ref

    def find(t, ref, table):
        prefix, _, name = (ref or '').rpartition(':')
        owner = by_namespace.get(t['prefixes'].get(prefix)) if prefix else t
        return (owner, owner[table][name]) if owner and name in owner[table] else (None, None)

    def category(t, ref, depth=0):
        owner, found = find(t, ref, 'categories')
        if not found or depth > 20:
            return [ref]
        display, parent = found
        return (category(owner, parent, depth + 1) if parent else []) + [text(owner, display)]

    out = {}
    for base, t in sorted(admx.items()):
        policies = {}
        for p in t['policies']:
            rec = {'class': p.get('class'), 'displayName': text(t, p.get('displayName')), 'explainText': text(t, p.get('explainText')),
                   'key': p.get('key'), 'valueName': p.get('valueName')}
            parent = p.find('parentCategory')
            if parent is not None:
                rec['category'] = ' > '.join(category(t, parent.get('ref')))
            supported = p.find('supportedOn')
            if supported is not None:
                owner, found = find(t, supported.get('ref'), 'supported')
                rec['supportedOn'] = text(owner, found) if found else supported.get('ref')
            values = []
            for state in ('enabled', 'disabled'):
                value = gp_value(p.find(state + 'Value'))
                if value:
                    values.append('%s: %s' % (state.title(), value))
                for item in p.iterfind(state + 'List/item'):
                    values.append('%s: %s\\%s = %s' % (state.title(), item.get('key') or p.get('key'), item.get('valueName'), gp_value(item.find('value'))))
            if values:
                rec['values'] = values
            elements = []
            for e in p.iterfind('elements/*'):
                attrs = ', '.join('%s=%s' % (a, e.get(a)) for a in GP_ELEMENT_ATTRIBUTES if e.get(a) is not None)
                items = ['%s = %s' % (text(t, item.get('displayName')), gp_value(item.find('value'))) for item in e.iterfind('item')]
                for v in ('trueValue', 'falseValue'):
                    if e.find(v) is not None:
                        items.append('%s: %s' % (v, gp_value(e.find(v))))
                elements.append('%s %s%s%s' % (e.tag, e.get('id'), ' (%s)' % attrs if attrs else '', ': ' + '; '.join(items) if items else ''))
            if elements:
                rec['elements'] = elements
            m = re.fullmatch(r'\$\(presentation\.(.*)\)', p.get('presentation') or '')
            presentation = t['presentations'].get(m.group(1)) if m else None
            if presentation is not None:
                rec['presentation'] = ['%s%s: %s' % (c.tag, ' ' + c.get('refId') if c.get('refId') else '', child_text(c, 'label') or (c.text or '').strip())
                                       for c in presentation]
            policies[p.get('name')] = {k: v for k, v in rec.items() if v not in (None, '')}
        if policies:
            out[base] = {'file': t['file'], 'policies': policies}
    return out, errors

# PowerShell modules (Windows\System32\WindowsPowerShell\v1.0\Modules)

PS_QUOTES = {"'": "'", '\u2018': "'", '\u2019': "'", '\u201a': "'", '\u201b': "'", '"': '"', '\u201c': '"', '\u201d': '"', '\u201e': '"'}

def ps_tokens(text):
    """The tokens of a PowerShell data file: ('str', text), ('word', text), punctuation (@{ @( ( ) { } = ; ,) and ('nl', None)"""
    tokens, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '\n':
            tokens.append(('nl', None))
            i += 1
        elif c.isspace() or c == '\ufeff':
            i += 1
        elif text.startswith('<#', i):
            j = text.find('#>', i + 2)
            i = n if j < 0 else j + 2
        elif c == '#':
            j = text.find('\n', i)
            i = n if j < 0 else j
        elif c == '`' and text[i + 1:i + 2] in ('\n', '\r'):
            i = text.find('\n', i) + 1  # (A line continued on the next)
        elif text[i:i + 2] in ("@'", '@"') and text[i + 2:i + 3] in ('\n', '\r'):
            # A here-string: from the next line to a line that starts with its closing quote and @
            end = re.compile(r'\r?\n' + re.escape(text[i + 1]) + '@').search(text, i + 2)
            start = text.find('\n', i) + 1
            tokens.append(('str', text[start:end.start() if end else n]))
            i = end.end() if end else n
        elif c in PS_QUOTES:
            quote, j, value = PS_QUOTES[c], i + 1, []
            while j < n:
                d = text[j]
                if PS_QUOTES.get(d) == quote:
                    if PS_QUOTES.get(text[j + 1:j + 2]) == quote:  # (Two quotes: one in the string)
                        value.append(d)
                        j += 2
                        continue
                    break
                if d == '`' and quote == '"' and j + 1 < n:
                    value.append(text[j + 1])
                    j += 2
                    continue
                value.append(d)
                j += 1
            tokens.append(('str', ''.join(value)))
            i = j + 1
        elif text[i:i + 2] in ('@{', '@('):
            tokens.append((text[i:i + 2], None))
            i += 2
        elif c in '{}()=;,':
            tokens.append((c, None))
            i += 1
        else:
            m = re.compile(r'[^\s{}()=;,#\'"\u2018\u2019\u201a\u201b\u201c\u201d\u201e]+').match(text, i)
            tokens.append(('word', m.group(0)))
            i = m.end()
    return tokens

def ps_data(text):
    """A PowerShell data file's value (a module manifest, .psd1: a hashtable of strings, numbers, $true and $false, arrays and
    hashtables) as Python values: lists, dicts, strings, numbers, True, False and None. ValueError where it has anything else."""
    tokens = ps_tokens(text)
    pos = [0]

    def peek():
        return tokens[pos[0]][0] if pos[0] < len(tokens) else None

    def take(kind=None):
        if pos[0] >= len(tokens) or (kind and tokens[pos[0]][0] != kind):
            raise ValueError('expected %s at token %d' % (kind, pos[0]))
        pos[0] += 1
        return tokens[pos[0] - 1]

    def skip(*kinds):
        while peek() in kinds:
            pos[0] += 1

    def atom():
        kind, word = take()
        if kind == 'str':
            return word
        if kind == 'word':
            low = word.lower()
            if low in ('$true', '$false', '$null'):
                return {'$true': True, '$false': False, '$null': None}[low]
            try:
                return int(word, 0) if re.fullmatch(r'0x[0-9a-f]+|\d+', low) else float(word) if re.fullmatch(r'\d+\.\d*', low) else word
            except ValueError:
                return word
        if kind == '@{':
            pos[0] -= 1
            return table()
        if kind in ('@(', '('):
            items = []
            while True:
                skip('nl', ',', ';')
                if peek() == ')':
                    take()
                    return items
                v = value()
                items.extend(v if isinstance(v, list) and not isinstance(v, PsArray) else [v])
        raise ValueError('unexpected %s at token %d' % (kind, pos[0] - 1))

    def value():
        first = atom()
        if peek() != ',':
            return PsArray(first) if isinstance(first, list) else first
        items = [first]
        while peek() == ',':
            take()
            skip('nl')
            items.append(atom())
        return items

    def table():
        take('@{')
        out = {}
        while True:
            skip('nl', ';')
            if peek() == '}':
                take()
                return out
            key = take()
            if key[0] not in ('word', 'str'):
                raise ValueError('a key expected at token %d' % (pos[0] - 1))
            take('=')
            skip('nl')
            start = pos[0]
            try:
                v = value()
                if peek() not in ('nl', ';', '}'):
                    raise ValueError('more after the value at token %d' % pos[0])
                out[key[1]] = v
            except ValueError:
                # An expression, such as Appx.psd1's RootModule = if ($PSEdition -eq 'Desktop') {...} else {...}: left out, to the end
                # of its statement (a line end outside brackets, unless the next line goes on with else)
                pos[0], depth = start, 0
                while pos[0] < len(tokens):
                    kind = tokens[pos[0]][0]
                    if kind in ('@{', '@(', '(', '{'):
                        depth += 1
                    elif kind in ('}', ')'):
                        if not depth:
                            break
                        depth -= 1
                    elif kind in ('nl', ';') and not depth:
                        after = next((t for t in tokens[pos[0]:] if t[0] != 'nl'), None)
                        if not (after and after[0] == 'word' and after[1].lower() in ('else', 'elseif')):
                            break
                    pos[0] += 1

    skip('nl')
    result = value()
    skip('nl')
    if pos[0] != len(tokens):
        raise ValueError('more after the value, at token %d' % pos[0])
    return result

class PsArray(list):
    """An array that is one value (@(...)), which a comma list doesn't flatten into itself"""

def ps_names(value):
    """A manifest field's names (a string or an array of them); None where the field isn't there"""
    if value is None:
        return None
    return [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str)]

PS_FUNCTION = re.compile(r'(?im)^function[ \t]+(?:global:|script:)?([\w-]+)')
PS_EXPORT = re.compile(r'(?is)\bExport-ModuleMember\b((?:[^\n`]|`\r?\n)*)')

def psm1_commands(text):
    """A script module's exported functions (those it defines, or those Export-ModuleMember names) and the aliases Export-ModuleMember
    names: {name: kind}"""
    text = re.sub(r'(?s)<#.*?#>', '', text)
    defined = PS_FUNCTION.findall(text)
    exports = PS_EXPORT.findall(text)
    if not exports:
        return {name: 'Function' for name in defined}
    out = {}
    for args in exports:
        for flag, kind in (('function', 'Function'), ('alias', 'Alias')):
            m = re.search(r'(?i)-%s\s+(.+?)(?=\s+-[a-z]|$)' % flag, args.replace('`\n', ' ').replace('`\r\n', ' '))
            if not m:
                continue
            for pattern in re.findall(r"[^\s,'\"@()]+", m.group(1)):
                if kind == 'Function':
                    out.update({name: kind for name in defined if fnmatch.fnmatchcase(name.lower(), pattern.lower())})
                elif not any(ch in pattern for ch in '*?['):
                    out[pattern] = kind
    return out

def cdxml_commands(data):
    """The commands a CDXML module (.cdxml) makes, functions named from its cmdlets' verbs and nouns, and their aliases: {name: kind}"""
    out = {}
    root = xml_root(data)
    for cls in root.iter('Class'):
        noun = child_text(cls, 'DefaultNoun')
        found = []
        instance = cls.find('InstanceCmdlets')
        if instance is not None:
            # (Every class with instance cmdlets has a Get cmdlet, which GetCmdlet can rename)
            found.append(instance.find('GetCmdlet/CmdletMetadata'))
            found.extend(instance.findall('Cmdlet/CmdletMetadata'))
        found.extend(cls.findall('StaticCmdlets/Cmdlet/CmdletMetadata'))
        for i, meta in enumerate(found):
            if meta is None:
                if i == 0 and instance is not None:
                    out['Get-%s' % noun] = 'Function'
                continue
            out['%s-%s' % (meta.get('Verb') or 'Get', meta.get('Noun') or noun)] = 'Function'
            for alias in (meta.get('Aliases') or '').split():
                out[alias] = 'Alias'
    return out

POWERSHELL_MODULES = 'windows\\system32\\windowspowershell\\v1.0\\modules\\'

def powershell_modules(files):
    """The commands of a build's PowerShell modules, files being {path: data} of the files read in their folders: for each module
    (by its folder's name in lower case), its version and its commands. A command is in the module manifest's lists of what it exports,
    or, where a list is left out or has wildcards, in its CDXML files and script modules. Returns ({module: info}, errors)."""
    modules = collections.defaultdict(dict)
    for rel, data in files.items():
        parts = rel[len(POWERSHELL_MODULES):].split('\\')
        if len(parts) >= 2:
            modules[parts[0]]['\\'.join(parts[1:])] = data
    out, errors = {}, []
    for folder, items in sorted(modules.items(), key=lambda kv: kv[0].lower()):
        info = {'name': folder}
        manifest = {}
        names = [p for p in items if p.lower().endswith('.psd1') and os.path.splitext(p.rsplit('\\', 1)[-1])[0].lower() == folder.lower()]
        # (A module with versions in folders of their own: the newest)
        version = lambda p: [int(x) for x in p.split('\\')[0].split('.')] if '\\' in p and re.fullmatch(r'[\d.]+', p.split('\\')[0]) else []
        names.sort(key=lambda p: (version(p), -p.count('\\')))
        base = ''
        if names:
            base = names[-1].rpartition('\\')[0]
            try:
                manifest = ps_data(decode_text(items[names[-1]]))
                if not isinstance(manifest, dict):
                    raise ValueError('not a hashtable')
            except ValueError as e:
                errors.append('%s%s\\%s: %s' % (POWERSHELL_MODULES, folder, names[-1], e))
                manifest = {}
            manifest = {k.lower(): v for k, v in manifest.items()}
            if manifest.get('moduleversion') is not None:
                info['version'] = str(manifest['moduleversion'])
        # The module's CDXML files and script modules: those the manifest names (RootModule, NestedModules), else all in its folder
        listed = ps_names(manifest.get('rootmodule') or manifest.get('moduletoprocess')) or []
        nested = manifest.get('nestedmodules')
        for x in (nested if isinstance(nested, list) else [nested]):
            listed.extend(ps_names(next((v for k, v in x.items() if k.lower() == 'modulename'), None) if isinstance(x, dict) else x) or [])
        prefix = base.lower() + '\\' if base else ''
        own = {p[len(prefix):].lower(): p for p in items if p.lower().endswith(('.cdxml', '.psm1')) and p.lower().startswith(prefix)}
        if listed:
            # (Named from the manifest's folder, with or without the extension)
            wanted = {re.sub(r'^(\.\\|\$psscriptroot\\)+', '', x.replace('/', '\\').lower()) for x in listed}
            own = {k: p for k, p in own.items() if k in wanted or re.sub(r'\.[^.\\]*$', '', k) in wanted}
        if any(x.lower().endswith('.dll') for x in listed):
            info['binary'] = True  # (Its cmdlets, in a .NET assembly, are known only where the manifest names them)
        derived = {}
        for p in sorted(own.values()):
            try:
                derived.update(cdxml_commands(items[p]) if p.lower().endswith('.cdxml') else psm1_commands(decode_text(items[p])))
            except (ET.ParseError, ValueError) as e:
                errors.append('%s%s\\%s: %s' % (POWERSHELL_MODULES, folder, p, e))
        commands = {}
        for kind, field in (('Cmdlet', 'cmdletstoexport'), ('Function', 'functionstoexport'), ('Alias', 'aliasestoexport')):
            listed_names = ps_names(manifest.get(field)) if field in manifest else None
            if listed_names is not None and not any(ch in n for n in listed_names for ch in '*?['):
                commands.update({n: kind for n in listed_names})
            else:
                patterns = listed_names if listed_names else ['*']
                commands.update({n: k for n, k in derived.items() if k == kind and any(fnmatch.fnmatchcase(n.lower(), x.lower()) for x in patterns)})
        info['commands'] = dict(sorted(commands.items(), key=lambda kv: kv[0].lower()))
        out[folder.lower()] = info
    return out, errors

# Settings' search index (Windows\ImmersiveControlPanel\Settings\AllSystemSettings_{...}.xml: three files, the same entries in two forms)

SETTINGS_INDEX = re.compile(r'windows\\immersivecontrolpanel\\settings\\allsystemsettings_[^\\]*\.xml')
MS_RESOURCE = re.compile(r'@\{([^?}]*)\?ms-resource://([^/}]*)/([^}]*)\}')

def settings_search(files, strings_of_map):
    """The entries of Settings' search index, files being {path: data} of its files, and their text from the Settings app's .pri files
    (strings_of_map(resource map name) gives the strings of the .pri files with that resource map). For each Settings page (or page
    group), {'title': its own entry's text, 'entries': {entry: what it is}}; returns ({page: ...}, errors)."""
    entries, errors = {}, []
    texts = {}

    def text(ref):
        m = MS_RESOURCE.fullmatch(ref or '')
        if not m:
            return ref
        if m.group(2) not in texts:
            texts[m.group(2)] = strings_of_map(m.group(2))
        return texts[m.group(2)].get(m.group(3), ref)

    for rel in sorted(files, key=str.lower):
        try:
            root = xml_root(files[rel])
        except ET.ParseError as e:
            errors.append('%s: %s' % (rel, e))
            continue
        index_name = (re.search(r'\{[^}]*\}', rel) or re.search(r'[^\\]*$', rel)).group(0).upper()
        for sc in root.iter('SearchableContent'):
            rec = entries.setdefault(child_text(sc, 'Filename'), {'in': []})
            rec['in'].append(index_name)
            for name, value in sorted(sc.attrib.items()):
                rec.setdefault({'IncludeWithFeature': 'include', 'ExcludeWithFeature': 'exclude'}.get(name, name), value)
            for path in sc.iterfind('SettingIdentity/SettingPaths/Path'):
                nodes = ' > '.join(n.text.strip() for n in path.iterfind('Node') if n.text)
                if nodes and nodes not in rec.setdefault('paths', []):
                    rec['paths'].append(nodes)
                # (The older form, which the builds before 26100.9725 have alone: a path of the page's, group's and setting's IDs, with
                # the ms-settings: pages it's on)
                ids = ' > '.join(child_text(path, tag) for tag in ('PageID', 'GroupID', 'SettingID') if child_text(path, tag))
                if ids and ids not in rec.setdefault('idPaths', []):
                    rec['idPaths'].append(ids)
                for page in (child_text(path, 'PolicyIds') or '').split(';'):
                    if page.strip() and page.strip() not in rec.setdefault('pages', []):
                        rec['pages'].append(page.strip())
            for tag, name in (('PageID', 'pageId'), ('GroupID', 'groupId'), ('SettingID', 'settingId'), ('HostID', 'hostId'), ('Condition', 'condition'),
                              ('SettingsEnvironmentID', 'environment')):
                if child_text(sc, 'SettingIdentity/' + tag):
                    rec.setdefault(name, child_text(sc, 'SettingIdentity/' + tag))
            for page in (child_text(sc, 'SettingIdentity/PolicyIds') or '').split(';'):
                if page.strip() and page.strip() not in rec.setdefault('pages', []):
                    rec['pages'].append(page.strip())
            for tag, name in (('DeepLink', 'deepLink'), ('Icon', 'icon'), ('FontFamily', 'font')):
                if child_text(sc, 'ApplicationInformation/' + tag):
                    rec.setdefault(name, child_text(sc, 'ApplicationInformation/' + tag))
            glyph = sc.find('ApplicationInformation/Glyph')
            if glyph is not None and glyph.text:
                rec.setdefault('glyph', ' '.join('U+%04X' % ord(ch) for ch in glyph.text))
            for tag, name in (('Description', 'description'), ('HighKeywords', 'keywords'), ('Keywords', 'otherKeywords')):
                if child_text(sc, 'SettingInformation/' + tag):
                    rec.setdefault(name, text(child_text(sc, 'SettingInformation/' + tag)))
    every = sorted({x for rec in entries.values() for x in rec['in']})
    pages = collections.defaultdict(lambda: {'entries': {}})
    for entry_id, rec in sorted(entries.items(), key=lambda kv: str(kv[0])):
        if rec['in'] == every:
            del rec['in']  # (In all the files: said only of those that aren't)
        if 'pages' in rec:
            rec['pages'].sort(key=str.lower)
        first = (rec.get('paths') or rec.get('idPaths') or [''])[0].split(' > ') if rec.get('paths') or rec.get('idPaths') else []
        page = first[0] if first else rec.get('pageId') or rec.get('hostId') or '(none)'
        pages[page]['entries'][str(entry_id)] = rec
        if len(first) == 1 and rec.get('description') and 'title' not in pages[page]:
            pages[page]['title'] = rec['description']  # (The page's own entry)
    return dict(pages), errors

# Scheduled tasks (Windows\System32\Tasks)

SIDS = {'S-1-5-18': 'SYSTEM', 'S-1-5-19': 'LOCAL SERVICE', 'S-1-5-20': 'NETWORK SERVICE', 'S-1-5-32-544': 'Administrators', 'S-1-5-32-545': 'Users',
        'S-1-5-4': 'INTERACTIVE', 'S-1-5-11': 'Authenticated Users', 'S-1-1-0': 'Everyone', 'S-1-5-6': 'SERVICE', 'S-1-5-32-546': 'Guests',
        'S-1-5-32-559': 'Performance Log Users', 'S-1-5-32-555': 'Remote Desktop Users', 'S-1-5-2': 'NETWORK'}
WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
MONTHS = ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December')
SESSION_STATES = {'ConsoleConnect': 'On local connection to a user session', 'ConsoleDisconnect': 'On local disconnect from a user session',
                  'RemoteConnect': 'On remote connection to a user session', 'RemoteDisconnect': 'On remote disconnect from a user session',
                  'SessionLock': 'On workstation lock', 'SessionUnlock': 'On workstation unlock'}

def duration_seconds(text):
    """An ISO 8601 duration (P1D, PT1H, PT10M) in seconds, a month being 30 days and a year 365 as .NET's XmlConvert.ToTimeSpan reads
    them; None if it isn't one"""
    m = re.fullmatch(r'(-)?P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?', (text or '').strip())
    if not m or not any(m.groups()[1:]):
        return None
    y, mo, d, h, mi, s = m.groups()[1:]
    total = (int(y or 0) * 365 + int(mo or 0) * 30 + int(d or 0)) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0)
    return -total if m.group(1) else total

def every(seconds):
    """How often, as Thio Background App Notifier says it (StartupScanner.cs, MakeFriendlyRepeatString): in days above one day, else in
    hours, minutes or seconds"""
    for unit, size in (('day', 86400), ('hour', 3600), ('minute', 60), ('second', 1)):
        if (seconds / size > 1 if unit == 'day' else seconds / size >= 1) or unit == 'second':
            n = round(seconds / size, 1)
            return '%s %s%s' % (int(n) if n == int(n) else n, unit, '' if n == 1 else 's')

def principal_name(principal):
    """Who a task runs as: a user, a group, or the user who is logged on"""
    if principal is None:
        return None
    user, group = child_text(principal, 'UserId'), child_text(principal, 'GroupId')
    if user:
        name = SIDS.get(user.upper(), user)
    elif group:
        name = '%s (group)' % SIDS.get(group.upper(), group)
    else:
        name = 'the user who is logged on' if child_text(principal, 'LogonType') in ('InteractiveToken', None) else child_text(principal, 'LogonType')
    if child_text(principal, 'RunLevel') == 'HighestAvailable':
        name += ', with the highest privileges'
    return name

def event_summary(query):
    """What an event trigger's subscription (an event log query) waits for: its logs, providers and event IDs"""
    logs = sorted(set(re.findall(r'Path=["\']([^"\']+)["\']', query or '')))
    providers = sorted(set(re.findall(r"Provider\[@Name=['\"]([^'\"]+)['\"]", query or '')))
    ids = sorted(set(re.findall(r'EventID\s*=\s*(\d+)', query or '')), key=int)
    return ', '.join(label + ', '.join(values) for label, values in (('log ', logs), ('provider ', providers), ('ID ', ids)) if values)

def flatten_xml(el, out, prefix=''):
    """The text of el's elements below it, by their path from it (IdleSettings/StopOnIdleEnd), into out (an empty element, such as a
    calendar trigger's <Monday />, as '')"""
    for c in el:
        if len(c):
            flatten_xml(c, out, prefix + c.tag + '/')
        else:
            out[prefix + c.tag] = (c.text or '').strip()
    return out

# The Task Scheduler schema's defaults (settingsType, idleSettingsType, maintenanceSettingsType, triggerBaseType, repetitionType): a
# value that's the default is left out, as a task's file can have it written out or not
TASK_DEFAULTS = {'AllowStartOnDemand': 'true', 'MultipleInstancesPolicy': 'IgnoreNew', 'DisallowStartIfOnBatteries': 'true', 'StopIfGoingOnBatteries': 'true',
                 'AllowHardTerminate': 'true', 'StartWhenAvailable': 'false', 'RunOnlyIfNetworkAvailable': 'false', 'WakeToRun': 'false', 'Enabled': 'true',
                 'Hidden': 'false', 'DeleteExpiredTaskAfter': 'PT0S', 'Priority': '7', 'RunOnlyIfIdle': 'false', 'UseUnifiedSchedulingEngine': 'false',
                 'DisallowStartOnRemoteAppSession': 'false', 'IdleSettings/Duration': 'PT10M', 'IdleSettings/WaitTimeout': 'PT1H',
                 'IdleSettings/StopOnIdleEnd': 'true', 'IdleSettings/RestartOnIdle': 'false', 'ExecutionTimeLimit': 'PT72H',
                 'MaintenanceSettings/Exclusive': 'false'}
TRIGGER_DEFAULTS = {'Enabled': 'true', 'Repetition/StopAtDurationEnd': 'false'}
TASK_BOOLEANS = {k for k, v in list(TASK_DEFAULTS.items()) + list(TRIGGER_DEFAULTS.items()) if v in ('true', 'false')} | {'MaintenanceSettings/Exclusive'}
# The date the files were read on (the scan's), for a trigger's start the PC that was scanned set when Windows was set up on it
SCANNED_AT = None

def task_fields(el, defaults):
    """An element of a task (its settings, a trigger) as {path: value}: booleans written alike (1 and True as true), hex IDs (WNF state
    names) in capitals, and without the values that are the defaults"""
    out = {}
    for k, v in flatten_xml(el, {}).items():
        if k in TASK_BOOLEANS and v.lower() in ('true', 'false', '1', '0'):
            v = 'true' if v.lower() in ('true', '1') else 'false'
        elif k == 'StateName':
            v = v.upper()
        elif k == 'StartBoundary' and set_at_setup(v):
            v = 'when Windows was set up'
        if defaults.get(k) != v:
            out[k] = v
    return out

def set_at_setup(boundary):
    """Whether a trigger's start (StartBoundary) was set on the PC that was scanned, when Windows was set up on it: in the two weeks
    before the scan or the two months after it (the tasks Windows registers as it's set up start then, or some days later)"""
    m = re.match(r'(\d{4})-(\d\d)-(\d\d)', boundary or '')
    if not m or SCANNED_AT is None:
        return False
    return -14 <= (datetime.date(*map(int, m.groups())) - SCANNED_AT).days <= 60

def trigger_runs(trigger):
    """When a task's trigger starts it, in words, as Thio Background App Notifier names them (At Boot, At Logon, Whenever Idle,
    Daily, Every N days, Repeats every ...), with the other kinds of trigger"""
    tag = trigger.tag
    start = child_text(trigger, 'StartBoundary') or ''
    setup = set_at_setup(start)
    at = (', at the time of day Windows was set up' if setup else ' at %s' % start[11:16]) if re.match(r'\d{4}-\d\d-\d\dT\d\d:\d\d', start) else ''
    if tag == 'BootTrigger':
        text = 'At Boot'
    elif tag == 'LogonTrigger':
        user = child_text(trigger, 'UserId')
        text = 'At Logon' + (' of %s' % SIDS.get(user.upper(), user) if user else '')
    elif tag == 'IdleTrigger':
        text = 'Whenever Idle'
    elif tag == 'RegistrationTrigger':
        text = 'When the task is created or changed'
    elif tag == 'TimeTrigger':
        text = 'Once, when Windows was set up' if setup else 'Once at %s' % start.replace('T', ' ')[:16] if start else 'Once'
    elif tag == 'CalendarTrigger':
        day, week = trigger.find('ScheduleByDay'), trigger.find('ScheduleByWeek')
        month, month_dow = trigger.find('ScheduleByMonth'), trigger.find('ScheduleByMonthDayOfWeek')
        months = lambda el: [m for m in MONTHS if el.find('Months/' + m) is not None] if el is not None else []
        in_months = lambda el: ' in %s' % ', '.join(months(el)) if 0 < len(months(el)) < 12 else ''
        if day is not None:
            n = int(child_text(day, 'DaysInterval') or 1)
            text = 'Daily' if n == 1 else 'Every %d days' % n
        elif week is not None:
            n = int(child_text(week, 'WeeksInterval') or 1)
            days = ', '.join(d for d in WEEKDAYS if week.find('DaysOfWeek/' + d) is not None)
            text = ('Weekly' if n == 1 else 'Every %d weeks' % n) + (' on %s' % days if days else '')
        elif month is not None:
            days = ', '.join(d.text.strip() for d in month.iterfind('DaysOfMonth/Day') if d.text)
            text = 'Monthly' + (' on day %s' % days if days else '') + in_months(month)
        elif month_dow is not None:
            weeks = ', '.join({'1': 'first', '2': 'second', '3': 'third', '4': 'fourth'}.get(w.text.strip(), w.text.strip().lower())
                              for w in month_dow.iterfind('Weeks/Week') if w.text)
            days = ', '.join(d for d in WEEKDAYS if month_dow.find('DaysOfWeek/' + d) is not None)
            text = 'Monthly on the %s %s' % (weeks or 'first', days) + in_months(month_dow)
        else:
            text = 'On a schedule'
        text += at
    elif tag == 'EventTrigger':
        summary = event_summary(child_text(trigger, 'Subscription'))
        text = 'On an event' + (' (%s)' % summary if summary else '')
    elif tag == 'SessionStateChangeTrigger':
        text = SESSION_STATES.get(child_text(trigger, 'StateChange'), 'On a session change (%s)' % child_text(trigger, 'StateChange'))
    elif tag == 'WnfStateChangeTrigger':
        text = 'On a WNF state change (%s)' % (child_text(trigger, 'StateName') or '').upper()
    else:
        text = tag
    # A repetition, which can be much more often than the trigger (as StartupScanner.cs's CheckRepititionInteval): none where its
    # duration, the time it repeats for each time the trigger starts it, is shorter than its interval
    interval = duration_seconds(child_text(trigger, 'Repetition/Interval'))
    duration = duration_seconds(child_text(trigger, 'Repetition/Duration'))
    if interval and interval > 0 and not (duration and duration > 0 and duration < interval):
        text += ', repeats every %s' % every(interval)
    if (child_text(trigger, 'Enabled') or '').lower() in ('false', '0'):
        text += ' (disabled)'
    return text

def read_task(data):
    """A scheduled task's definition: what it runs, when (in words, 'runs'), as whom, and its other settings"""
    root = xml_root(data)
    info = {}
    for tag, name in (('URI', 'uri'), ('Author', 'author'), ('Description', 'description'), ('Version', 'version'), ('Source', 'source'),
                      ('Documentation', 'documentation'), ('SecurityDescriptor', 'securityDescriptor')):
        if child_text(root, 'RegistrationInfo/' + tag):
            info[name] = child_text(root, 'RegistrationInfo/' + tag)
    if info.get('uri') and not info['uri'].startswith('\\'):
        info['uri'] = '\\' + info['uri']  # (Written with or without it)
    context = (root.find('Actions').get('Context') if root.find('Actions') is not None else None)
    principals = root.findall('Principals/Principal')
    principal = next((p for p in principals if p.get('id') == context), principals[0] if principals else None)
    if principal is not None:
        info['runsAs'] = principal_name(principal)
    settings = task_fields(root.find('Settings'), TASK_DEFAULTS) if root.find('Settings') is not None else {}
    if settings:
        info['settings'] = settings
    if settings.get('Enabled') == 'false':
        info['disabled'] = True  # (Enabled is left out where it's true, the default)
    triggers = list(root.find('Triggers')) if root.find('Triggers') is not None else []
    runs = [trigger_runs(t) for t in triggers]
    period = duration_seconds(settings.get('MaintenanceSettings/Period'))
    if period:
        deadline = duration_seconds(settings.get('MaintenanceSettings/Deadline'))
        runs.append('In automatic maintenance, every %s%s' % (every(period), ' (deadline %s)' % every(deadline) if deadline else ''))
    info['runs'] = runs
    if triggers:
        info['triggers'] = [dict(task_fields(t, TRIGGER_DEFAULTS), type=t.tag) for t in triggers]
    actions = []
    for a in (root.find('Actions') if root.find('Actions') is not None else []):
        if a.tag == 'Exec':
            actions.append(' '.join(x for x in ('Run', child_text(a, 'Command'), child_text(a, 'Arguments')) if x) +
                           (' (in %s)' % child_text(a, 'WorkingDirectory') if child_text(a, 'WorkingDirectory') else ''))
        elif a.tag == 'ComHandler':
            actions.append('COM handler %s' % (child_text(a, 'ClassId') or '').upper() + (' with data %s' % child_text(a, 'Data') if child_text(a, 'Data') else ''))
        else:
            actions.append({'SendEmail': 'Send an e-mail', 'ShowMessage': 'Show a message'}.get(a.tag, a.tag))
    info['actions'] = actions
    return info

# App packages' manifests (AppxManifest.xml) of the system apps

MANIFEST_NAMES = ('Name', 'Alias', 'TaskId', 'Id', 'ActivatableClassId', 'Executable', 'EntryPoint')

def caseless(s):
    """A sort key that ignores letter case, and puts two names that differ only in it in the same order every time (a set's order
    depends on Python's string hashing, which changes from run to run)"""
    return s.lower(), s

def read_appx_manifest(data):
    """An app package's manifest: its identity, apps, capabilities, the extensions it declares (by category, with each of their names:
    the protocols, app services, classes, ... they declare) and what it depends on"""
    root = xml_root(data)
    info = {}
    identity = root.find('Identity')
    if identity is not None:
        info['identity'] = {k: v for k, v in sorted(identity.attrib.items())}
    for tag in ('DisplayName', 'PublisherDisplayName', 'Description'):
        if child_text(root, 'Properties/' + tag):
            info[tag[0].lower() + tag[1:]] = child_text(root, 'Properties/' + tag)
    apps = []
    for app in root.iterfind('Applications/Application'):
        visual = app.find('VisualElements')
        apps.append(' '.join(x for x in (app.get('Id'), app.get('Executable'), app.get('EntryPoint'),
                                         'displayed as %s' % visual.get('DisplayName') if visual is not None and visual.get('DisplayName') else None,
                                         'not in the app list' if visual is not None and visual.get('AppListEntry') == 'none' else None) if x))
    if apps:
        info['apps'] = apps
    capabilities = sorted({('device: ' if c.tag == 'DeviceCapability' else '') + c.get('Name') for c in root.iterfind('Capabilities/*') if c.get('Name')}, key=caseless)
    if capabilities:
        info['capabilities'] = capabilities
    extensions = set()
    for ext in root.iter('Extension'):
        names = [ext.get(a) for a in ('EntryPoint', 'Executable') if ext.get(a)]
        for el in ext.iter():
            if el is not ext:
                names.extend(el.get(a) for a in MANIFEST_NAMES if el.get(a))
                if el.tag == 'Task' and el.get('Type'):
                    names.append(el.get('Type'))  # (A background task's kind: systemEvent, timer, ...)
        # (One for each name, so that a class added to an extension that has many is one change)
        extensions.update(['%s: %s' % (ext.get('Category'), name) for name in names] or [ext.get('Category') or '?'])
    if extensions:
        info['extensions'] = sorted(extensions, key=caseless)
    dependencies = ['%s %s' % (d.get('Name'), d.get('MinVersion') or '') for d in root.iterfind('Dependencies/*') if d.get('Name')]
    if dependencies:
        info['dependencies'] = sorted(x.strip() for x in dependencies)
    return info

# Other text files

def read_theme(data):
    """A theme's settings (a .theme file, which is an INI file): {section\\key: value}"""
    out, section = {}, ''
    for line in decode_text(data).splitlines():
        line = line.strip()
        if not line or line.startswith(';'):
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1]
            continue
        key, sep, value = line.partition('=')
        if sep:
            out['%s\\%s' % (section, key.strip())] = value.strip()
    return out

def read_resw(data):
    """The strings of a .resw file (its <data> elements that are text)"""
    root = xml_root(data)
    return {el.get('name'): (el.findtext('value') or '') for el in root.iterfind('data')
            if el.get('name') and not el.get('type') and not el.get('mimetype')}

def json_strings(data):
    """The strings of a JSON file of UI text, by their path in it (a.b[0].c, or an array's item by its ID: a[some-id].b)"""
    out = {}

    def walk(value, path):
        if isinstance(value, str):
            out[path] = value
        elif isinstance(value, dict):
            for k, v in value.items():
                if not (k.startswith('_') and 'comment' in k.lower()):  # (A note for translators: "_header.comment")
                    walk(v, '%s.%s' % (path, k) if path else k)
        elif isinstance(value, list):
            ids = [x.get('id', x.get('Id', x.get('key'))) if isinstance(x, dict) else None for x in value]
            named = all(isinstance(i, str) for i in ids) and len(set(ids)) == len(ids)
            for i, v in enumerate(value):
                walk(v, '%s[%s]' % (path, ids[i] if named else i))
    walk(json.loads(decode_text(data)), '')
    return out

def language_of(rel):
    """The language a file is in, from its folders and name (as Windows names them: de-de, sr-latn-rs), or None"""
    parts = rel.lower().split('\\')
    for seg in parts[:-1] + [os.path.splitext(parts[-1])[0]]:
        if LANGUAGE.fullmatch(seg):
            return seg
    return None

LANGUAGE = re.compile(r'[a-z]{2,3}(-[a-z]{4})?-([a-z]{2}|\d{3})(-[a-z0-9]{5,8})?')
# Stored whole (with images, stored as images): sounds, videos and Lottie animations (.json, is_lottie()), which are seen or heard as
# they are, and a JPEG XR image (in a .pri file). Of the other files read as files, only what's read from them is kept.
KEPT_EXTENSIONS = {'.wav', '.mp3', '.webm', '.mp4', '.mkv', '.webp', '.jxr'}
FILE_PARTS = ('task', 'theme', 'manifest', 'strings', 'xaml')

def read_text_file(data, name, category, ext, rel):
    """What's kept of a file that isn't stored: what's read from it (a task's definition, a theme's settings, an app manifest, English
    UI text, the string table of a XAML page, a servicing package's release type), as an index record's info and parts"""
    info = {}
    low = name.lower()
    try:
        if category == 'tasks':
            info['task'] = read_task(data)
        elif category == 'themes':
            info['theme'] = read_theme(data)
        elif category == 'servicing':
            m = re.search(rb'<package\b[^>]*?\breleaseType="([^"]*)"', bytes(data[:4096]))
            if m:
                info['releaseType'] = m.group(1).decode('utf-8', 'replace')
        elif category == 'shell':
            if low == 'appxmanifest.xml':
                info['manifest'] = read_appx_manifest(data)
            elif ext == '.xbf':
                found = xbf_strings(data)
                info['xaml'] = {name: [h16(data)] + (list(found[::-1]) if found else [None, []])}
            elif ext == '.resw' and language_of(rel) == 'en-us':
                info['strings'] = read_resw(data)
            elif ext in ('.json', '.resjson') and language_of(rel) == 'en-us':
                info['strings'] = json_strings(data)
    except (ET.ParseError, ValueError, struct.error, IndexError, KeyError, TypeError) as e:
        info['error'] = '%s: %s' % (type(e).__name__, e)
    return info

def read_summaries(store, files, entries, read, read_pri_strings):
    """What's read from several files of a build together, for its index: the policies of its Group Policy templates ('groupPolicy', by
    template), its PowerShell modules' commands ('powershell', by module) and the entries of Settings' search index ('settingsSearch', by
    Settings page), each stored in parts named by their hash. files: {path: key in entries}; read(path) gives a file's data, and
    read_pri_strings(path) a .pri file's strings."""
    groups = {'policies': {}, 'powershell': {}, 'settings': {}}
    out, errors = {}, []
    for rel in files:
        low = rel.lower()
        group = ('policies' if low.startswith('windows\\policydefinitions\\') else 'powershell' if low.startswith(POWERSHELL_MODULES)
                 else 'settings' if SETTINGS_INDEX.fullmatch(low) else None)
        if group and (entries.get(files[rel]) or {}).get('kind') == 'file':  # (Not the modules' executables)
            try:
                groups[group][rel] = read(rel)
            except OSError as e:
                errors.append('%s: %s' % (rel, e))

    def strings_of_map(map_name):
        uri = 'ms-appx://%s/' % map_name.lower()
        found = {}
        for rel in sorted(files, key=str.lower):
            entry = entries.get(files[rel]) or {}
            if entry.get('kind') == 'pri' and 'strings' in entry.get('d', {}) and uri in [m.lower() for m in entry.get('info', {}).get('resourceMaps', [])]:
                for k, v in read_pri_strings(rel).items():
                    found.setdefault(k, v)
        return found

    for label, (values, errs) in (('groupPolicy', group_policy(groups['policies'])), ('powershell', powershell_modules(groups['powershell'])),
                                  ('settingsSearch', settings_search(groups['settings'], strings_of_map))):
        errors.extend(errs)
        if values:
            hashes = {}
            for key, value in sorted(values.items()):
                hashes[key] = store.name(digest(value), part_path)
                store.put_json(part_path(hashes[key]), value)
            out[label] = hashes
    return out, errors

# ---------------------------------------------------------------------------
# Which files, and what is kept of each
# ---------------------------------------------------------------------------

PE_EXTENSIONS = {'.dll', '.exe', '.sys', '.cpl', '.ocx', '.scr', '.ax', '.drv', '.tsp', '.ime', '.efi', '.acm', '.com', '.mun', '.mui',
                 '.msstyles', '.winmd'}
IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.svg', '.ico'}
# The shell's UI: every file but code (executables go through read_pe like all others)
SHELL_ROOTS = ('windows\\systemapps\\', 'windows\\shellexperiences\\', 'windows\\immersivecontrolpanel\\', 'windows\\shellcomponents\\',
               'windows\\systemresources\\')
SHELL_EXTENSIONS = {'.json', '.js', '.mjs', '.html', '.htm', '.css', '.xml', '.xbf', '.xaml', '.webm', '.mp4', '.mkv', '.mp3',
                    '.wav', '.txt', '.resjson', '.resw', '.webp'}
# Folders with machine-specific or generated content (as verify-windows-files.py skips), Store apps, and Edge and Copilot, which
# update on their own
SKIP_DIRS = {'winsxs', 'softwaredistribution', 'logs', 'temp', 'prefetch', 'installer', 'serviceprofiles', 'panther', 'livekernelreports',
             'minidump', 'cbstemp', 'winevt', 'logfiles', 'sru', 'catroot2', 'wer', 'windowsapps'}
SKIP_PATHS = ('program files (x86)\\microsoft\\edge', 'program files (x86)\\microsoft\\copilot', 'program files (x86)\\microsoft\\temp',
              'windows\\assembly\\nativeimages')

def classify(rel):
    """What's kept of a file (its path relative to the installation's root, in lower case): 'pe', 'winmd', 'font', 'cursor', 'image',
    'pri', 'file:<kind>' for a whole file, or None"""
    name = rel.rsplit('\\', 1)[-1]
    ext = os.path.splitext(name)[1]
    if rel.startswith('windows\\fonts\\'):
        return 'font' if name in FONT_FILES else None
    if rel.startswith('windows\\cursors\\'):
        return 'cursor' if ext in ('.cur', '.ani') else None
    if ext in PE_EXTENSIONS:
        if ext == '.mui' and '\\en-us\\' not in '\\' + rel:
            return None  # Only the English text
        return 'winmd' if ext == '.winmd' else 'pe'
    if rel.startswith('windows\\policydefinitions\\'):
        if (ext == '.admx' and rel.count('\\') == 2) or (ext == '.adml' and rel.startswith('windows\\policydefinitions\\en-us\\')):
            return 'file:policies'
        return None
    if rel.startswith('windows\\media\\'):
        return 'file:sounds' if ext == '.wav' else None
    if rel.startswith('windows\\web\\'):
        return 'image' if ext in IMAGE_EXTENSIONS else None
    if rel.startswith('windows\\resources\\themes\\'):
        return 'file:themes' if ext == '.theme' else None
    if rel.startswith('windows\\system32\\windowspowershell\\v1.0\\modules\\'):
        return 'file:powershell' if ext in ('.psd1', '.psm1', '.ps1', '.ps1xml', '.cdxml', '.xml') else None
    if rel.startswith('windows\\servicing\\packages\\'):
        return 'file:servicing' if ext == '.mum' else None
    if rel.startswith('windows\\system32\\tasks\\'):
        return 'file:tasks'
    if rel.startswith(SHELL_ROOTS):
        if ext == '.pri':
            return 'pri'
        if ext in IMAGE_EXTENSIONS:
            return 'image'
        if ext not in SHELL_EXTENSIONS:
            return None
        if ext not in KEPT_EXTENSIONS and language_of(rel) not in (None, 'en-us'):
            return None  # A translation (de-DE\..., strings\de-DE.json): only the English text is read, as only the English .mui files
        return 'file:shell'
    return None

def is_lottie(data):
    try:
        value = json.loads(bytes(data).decode('utf-8-sig'))
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(value, dict) and 'layers' in value and 'v' in value and ('fr' in value or 'op' in value)

def read_file(store, data, name, kind, full, rel=''):
    """Reads one file version, whose SHA-256 is full, stores what's kept of it, and returns its key in the index (the first 16 hex
    digits of full, like the build's list of every file, which is what tells two versions of a file apart) and its index entry: what
    kind of file it is, the hashes of its parts ('d'), where they are in the assets branch, and the rest of what was read ('info').
    rel is its path from the installation's root."""
    key = full[:16]
    ext = os.path.splitext(name)[1].lower()
    shell_file = lambda x: 'files/shell/%s/%s%s' % (x[0], x, ext)
    if kind in ('pe', 'winmd'):
        try:
            info = read_pe(store, data, name)
        except NotPe:
            return key, {'kind': 'other'}
        if kind == 'winmd':
            pe = Pe(data)
            if pe.winmd():
                info.update(read_winmd(pe, name))
        info['size'] = len(data)
        return key, record(store, info, PE_PARTS)
    if kind == 'pri':
        try:
            info = read_pri(store, data, name)
        except (ValueError, struct.error, IndexError, KeyError) as e:
            # Not one this script reads: stored whole, as all were until November 2026
            hash_ = store.name(full, shell_file)
            return key, {'kind': 'file', 'file': store.put(shell_file(hash_), bytes(data)), 'error': '%s: %s' % (type(e).__name__, e)}
        info['size'] = len(data)
        return key, record(store, info, PRI_PARTS)
    if kind == 'font':
        hash_ = store.name(full, lambda x: 'files/fonts/%s/%s%s' % (x[0], x, ext))
        path = store.put('files/fonts/%s/%s%s' % (hash_[0], hash_, ext), bytes(data))
        return key, record(store, read_font(data, name), ('codepoints', 'sequences', 'names'), file=path)
    if kind == 'cursor' or (kind == 'image' and ext == '.ico'):
        if ext == '.ani':
            info = read_ani(store, data, name)
        else:
            icon_kind, frames = read_icon_file(store, data)
            info = {'kind': 'cursor' if icon_kind == 2 else 'ico', 'name': name, 'frames': [frames]}
        return key, record(store, info, ('frames', 'rates', 'sequence'))
    if kind == 'image':
        if ext == '.svg':
            hash_ = store.name(full, lambda x: 'images/svg/%s/%s.svg' % (x[0], x))
            return key, {'kind': 'image', 'file': store.put('images/svg/%s/%s.svg' % (hash_[0], hash_), bytes(data))}
        if ext == '.bmp' and data[:2] == b'BM':
            w, h, image_hash = store_bitmap(store, bytes(data[14:]))
            return key, {'kind': 'image', 'file': image_path('bitmaps', w, h, image_hash, 'png'), 'size': [w, h]}
        found = image_info(bytes(data[:1 << 20]))
        if not found:
            hash_ = store.name(full, shell_file)
            return key, {'kind': 'file', 'file': store.put(shell_file(hash_), bytes(data)), 'info': {'size': len(data)}}
        image_ext, w, h = found
        hash_ = store.name(full, lambda x: image_path('images', w, h, x, image_ext))
        return key, {'kind': 'image', 'file': store.put(image_path('images', w, h, hash_, image_ext), bytes(data)), 'size': [w, h]}
    category = kind.split(':', 1)[1]
    lottie = ext == '.json' and is_lottie(data)
    if category == 'sounds' or ext in KEPT_EXTENSIONS or lottie:
        hash_ = store.name(full, lambda x: 'files/%s/%s/%s%s' % (category, x[0], x, ext))
        entry = {'kind': 'file', 'file': store.put('files/%s/%s/%s%s' % (category, hash_[0], hash_, ext), bytes(data)), 'info': {'size': len(data)}}
        if lottie:
            entry['lottie'] = True
        return key, entry
    # Not stored: its size, and what's read from it
    info = dict(read_text_file(data, name, category, ext, rel), kind='file', size=len(data))
    return key, record(store, info, FILE_PARTS)

# What verify-windows-files.py's list of every file leaves out (machine-specific or generated content), when this script makes the list
LIST_SKIP_DIRS = {'winsxs', 'softwaredistribution', 'logs', 'temp', 'prefetch', 'installer', 'serviceprofiles', 'panther', 'livekernelreports',
                  'minidump', 'cbstemp', 'config', 'winevt', 'logfiles', 'sru', 'catroot2', 'tasks', 'printers', 'wer'}

def walk(root, top, skip_dirs=SKIP_DIRS, skip_paths=SKIP_PATHS):
    """(path, path relative to root) of every file under root\\top, outside the skipped folders"""
    stack = [os.path.join(root, top)]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_symlink() or getattr(e, 'is_junction', lambda: False)():
                    continue
                rel = os.path.relpath(e.path, root).replace(os.sep, '\\')
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() not in skip_dirs and not rel.lower().startswith(skip_paths):
                        stack.append(e.path)
                elif e.is_file(follow_symlinks=False):
                    yield e.path, rel
            except OSError:
                continue

def _list_file(task):
    path, rel = task
    try:
        return rel, os.path.getsize(path), h16_file(path)
    except OSError:
        return rel, None, None

def h16_file(path):
    return file_sha256(path)[:16]

def same_content(entry, other):
    """The entry of a file version found at two paths whose entries differ (a file read for its English text in an en-US folder and not
    elsewhere): the one with more parts, the same whichever path was read first"""
    if entry is None or entry == other:
        return other
    return max(entry, other, key=lambda x: (len(x.get('d') or {}), json.dumps(x, sort_keys=True)))

# Each worker process keeps its own Store
_store = None

def _init_worker(out_dir, known, scanned_at=None):
    global _store, SCANNED_AT
    _store = Store(out_dir, known)
    SCANNED_AT = scanned_at

def _work(task):
    path, rel, kind = task
    before = (collections.Counter(_store.counts), collections.Counter(_store.bytes))
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as f:
            data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) if size else b''
        try:
            hash_, entry = read_file(_store, data, os.path.basename(path), kind, sha(data), rel)
            error = None
        finally:
            if size:
                data.close()
    except Exception as e:  # One file's problem shouldn't stop the scan
        hash_, entry, error = None, None, '%s: %s' % (type(e).__name__, e)
    counts = _store.counts - before[0]
    sizes = _store.bytes - before[1]
    return rel, hash_, entry, error, counts, sizes

def _work_group(tasks):
    return [_work(task) for task in tasks]

def read_in_workers(tasks, workers, initargs, group=16):
    """_work's result for each task, in order, from worker processes. A worker process that stops (a crash no Python exception reports,
    such as Windows failing a read from a memory-mapped file) stops them all, as it stopped 29728.1002's scan, which lost all its resource
    data: the files not read yet are then read again, the first group of them a file at a time, each in a process of its own, so that
    only a file whose reading stops its process has an error"""
    import concurrent.futures
    from concurrent.futures.process import BrokenProcessPool
    groups = [tasks[i:i + group] for i in range(0, len(tasks), group)]
    start, stopped = 0, 0
    while start < len(groups):
        with concurrent.futures.ProcessPoolExecutor(workers, initializer=_init_worker, initargs=initargs) as executor:
            futures = [executor.submit(_work_group, g) for g in groups[start:]]
            try:
                for future in futures:
                    results = future.result()
                    start += 1
                    yield from results
                return
            except BrokenProcessPool:
                pass
        log('A worker process stopped: reading again the %d files not read yet, the first %d (from %s) a file at a time'
            % (sum(len(g) for g in groups[start:]), len(groups[start]), groups[start][0][1]))
        for task in groups[start]:
            with concurrent.futures.ProcessPoolExecutor(1, initializer=_init_worker, initargs=initargs) as executor:
                try:
                    result = executor.submit(_work, task).result()
                except BrokenProcessPool:
                    stopped += 1
                    log('%s: the process reading it stopped' % task[1])
                    if stopped > 20:  # (Not a file's problem)
                        raise
                    result = task[1], None, None, 'the process reading it stopped', collections.Counter(), collections.Counter()
            yield result
        start += 1

def executor_map(function, items, workers):
    if workers > 1 and len(items) > 100:
        import concurrent.futures
        with concurrent.futures.ProcessPoolExecutor(workers) as executor:
            return list(executor.map(function, items, chunksize=64))
    return [function(x) for x in items]

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, help='The root of the Windows installation (the drive with Windows, Program Files, ...)')
    parser.add_argument('--build', required=True, help='The build, as data/builds names it (such as 26300.10075-AMD64)')
    parser.add_argument('--out', required=True, help='Where the new objects go (<out>/assets, in the assets branch\'s layout)')
    parser.add_argument('--inventory', help='verify-windows-files.py\'s list of every file (files.csv.gz)')
    parser.add_argument('--known', help='The paths the assets branch has already, one per line')
    parser.add_argument('--hives', help='The folder with the SOFTWARE and SYSTEM registry hives (default: Windows\\System32\\config under --root)')
    parser.add_argument('--workers', type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()

    started = time.time()
    scanned_at = datetime.datetime.now(datetime.timezone.utc).date()
    os.makedirs(args.out, exist_ok=True)
    known = set()
    if args.known:
        with open(args.known, encoding='utf-8-sig') as f:
            known = {line.strip() for line in f if line.strip()}
    log('%d objects in the assets branch already' % len(known))
    tasks = []
    for top in ('Windows', 'Program Files', 'Program Files (x86)'):
        for path, rel in walk(args.root, top):
            kind = classify(rel.lower())
            if kind:
                tasks.append((path, rel, kind))
    log('%d files to read' % len(tasks))

    files, entries, errors = {}, {}, []
    counts, sizes = collections.Counter(), collections.Counter()
    done = 0
    if args.workers > 1:
        results = read_in_workers(tasks, args.workers, (args.out, known, scanned_at))
    else:
        _init_worker(args.out, known, scanned_at)
        results = map(_work, tasks)
    for rel, hash_, entry, error, c, s in results:
        done += 1
        if error:
            errors.append('%s: %s' % (rel, error))
        else:
            files[rel] = hash_
            entries[hash_] = same_content(entries.get(hash_), entry)
        counts.update(c)
        sizes.update(s)
        if done % 2000 == 0:
            log('%d of %d files read' % (done, len(tasks)))
    store = Store(args.out, known)
    registry = read_registry(args.hives or os.path.join(args.root, 'Windows', 'System32', 'config'), store)

    def read_root(rel):
        with open(os.path.join(args.root, *rel.split('\\')), 'rb') as f:
            return f.read()
    summaries, summary_errors = read_summaries(store, files, entries, read_root, lambda rel: pri_strings(read_root(rel)))
    errors.extend(summary_errors)
    log('Read together: %s' % ', '.join('%s (%d)' % (k, len(v)) for k, v in sorted(summaries.items())))
    counts.update(store.counts)
    sizes.update(store.bytes)

    # The build's files: every file the VM's check listed (it leaves out a few folders this script reads), and those read here
    listed = {}
    if args.inventory:
        with gzip.open(args.inventory, 'rt', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                rel = re.sub(r'^[A-Za-z]:[\\/]', '', row['path'])
                listed[rel] = (int(row['size']), row['sha256'][:16].lower())
    else:
        # No list from the VM's check (an Insider build has no file lists for it to check against): the same list, made here
        rest = [(path, rel) for top in ('Windows', 'Program Files', 'Program Files (x86)')
                for path, rel in walk(args.root, top, LIST_SKIP_DIRS, ()) if rel not in files]
        log('Listing every file: %d more to hash' % len(rest))
        hashed = executor_map(_list_file, rest, args.workers)
        for rel, size, hash_ in hashed:
            if hash_:
                listed[rel] = (size, hash_)
    for rel, hash_ in files.items():
        if rel not in listed:
            try:
                listed[rel] = (os.path.getsize(os.path.join(args.root, *rel.split('\\'))), hash_)
            except OSError:
                listed[rel] = (None, hash_)
    out = io.StringIO()
    w = csv.writer(out, lineterminator='\n')
    w.writerow(['path', 'size', 'hash'])
    for rel in sorted(listed, key=str.lower):
        size, hash_ = listed[rel]
        w.writerow([rel, '' if size is None else size, hash_])
    build_dir = 'builds/%s' % args.build
    store.put(build_dir + '/files.csv.gz', gzip.compress(out.getvalue().encode('utf-8'), 9, mtime=0), replace=True)
    index = {'build': args.build, 'files': dict(sorted(files.items(), key=lambda kv: kv[0].lower())),
             'entries': dict(sorted(entries.items())), 'registry': registry, **summaries}
    store.put(build_dir + '/index.json.gz',
              gzip.compress(json.dumps(index, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8'), 9, mtime=0),
              replace=True)

    # What was written, counted from the folder: worker processes that found the same new image at the same time each counted it
    counts, sizes = collections.Counter(), collections.Counter()
    for folder, _, names in os.walk(store.root):
        for name in names:
            rel = os.path.relpath(os.path.join(folder, name), store.root).replace(os.sep, '/')
            if not rel.startswith('builds/') and not name.endswith('.tmp'):
                counts[rel.split('/', 1)[0]] += 1
                sizes[rel.split('/', 1)[0]] += os.path.getsize(os.path.join(folder, name))
    summary = {'build': args.build, 'files': len(files), 'fileVersions': len(entries), 'listed': len(listed), 'errors': errors[:200],
               'errorCount': len(errors), 'new': dict(sorted(counts.items())), 'newBytes': dict(sorted(sizes.items())),
               'seconds': round(time.time() - started)}
    with open(os.path.join(args.out, 'summary.json'), 'w', encoding='utf-8') as f:
        json.dump(summary, f, indent=1)
    log('Read %d files (%d versions) in %d s; %d errors; new: %s' % (len(files), len(entries), summary['seconds'], len(errors),
        ', '.join('%s %d (%.1f MB)' % (k, counts[k], sizes[k] / 1e6) for k in sorted(counts))))

if __name__ == '__main__':
    main()
