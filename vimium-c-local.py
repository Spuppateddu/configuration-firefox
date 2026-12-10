#!/usr/bin/env python3
"""Put Vimium C's CSS into the copy of Vimium C that is already installed.

Vimium C reads the synced settings (storage-sync-v2.sqlite, see install.sh)
only when it is first installed. After that it keeps its own copy in its
storage.local, an IndexedDB file in the profile. So this writes the CSS there
too, and drops the CSS Vimium C built from it (innerCSS, findCSS, omniCSS):
missing, they are built again from the new CSS the next time Firefox starts.

Firefox must be closed: it holds the file open.

Usage: vimium-c-local.py PROFILE EXT_ID SETTINGS_JSON COLORS_CSS [BACKUP_DIR]
The CSS is SETTINGS_JSON's userDefinedCss with COLORS_CSS after it (when that
file exists) — merged_css(), the same CSS install.sh puts in the synced copy.
Prints one word: written, unchanged, not-installed or skipped (with a reason
on stderr). Nothing is written unless every check passes first.
"""
import glob
import json
import os
import shutil
import sqlite3
import sys

STORE = "storage-local-data"
CSS_KEY = "userDefinedCss"
# What Vimium C builds from userDefinedCss and keeps as a cache. Left in place,
# it would go on showing the old colours.
CACHE_KEYS = ("innerCSS", "findCSS", "omniCSS")
# The 8-byte structured-clone header Firefox writes before a value. Copied from
# a row already in the file when there is one; this is the same bytes.
DEFAULT_HEADER = bytes.fromhex("030009000000f1ff")
STRING_TAG = 0xFFFF0004
LATIN1_FLAG = 0x80000000


def skip(reason):
    print(reason, file=sys.stderr)
    print("skipped")
    sys.exit(0)


# ── IndexedDB keys: a string is 0x30, then each character + 1 (ASCII names) ──
def encode_key(name):
    assert all(32 <= ord(c) < 0x7F for c in name)
    return b"\x30" + bytes(ord(c) + 1 for c in name)


# ── snappy: Firefox compresses every value with it ──────────────────────────
def unsnappy(buf):
    i = shift = size = 0
    while True:
        c = buf[i]
        i += 1
        size |= (c & 0x7F) << shift
        shift += 7
        if c < 0x80:
            break
    out = bytearray()
    while i < len(buf):
        tag = buf[i]
        i += 1
        kind = tag & 3
        if kind == 0:  # literal
            n = tag >> 2
            if n >= 60:
                width = n - 59
                n = int.from_bytes(buf[i:i + width], "little")
                i += width
            n += 1
            out += buf[i:i + n]
            i += n
            continue
        if kind == 1:
            n = ((tag >> 2) & 7) + 4
            off = ((tag >> 5) << 8) | buf[i]
            i += 1
        elif kind == 2:
            n = (tag >> 2) + 1
            off = int.from_bytes(buf[i:i + 2], "little")
            i += 2
        else:
            n = (tag >> 2) + 1
            off = int.from_bytes(buf[i:i + 4], "little")
            i += 4
        if off == 0 or off > len(out):
            raise ValueError("bad snappy copy")
        for _ in range(n):
            out.append(out[-off])
    if len(out) != size:
        raise ValueError("bad snappy length")
    return bytes(out)


def snappy(raw):
    """Valid snappy with literals only: no compression, which any reader takes."""
    out = bytearray()
    n = len(raw)
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            break
    for start in range(0, len(raw), 65536):
        chunk = raw[start:start + 65536]
        size = len(chunk) - 1
        if size < 60:
            out.append(size << 2)
        elif size < 256:
            out += bytes([60 << 2, size])
        else:
            out += bytes([61 << 2]) + size.to_bytes(2, "little")
        out += chunk
    return bytes(out)


# ── structured clone: a header, then the string ─────────────────────────────
def decode_string(raw):
    """The string a value holds, or None when it holds anything else."""
    if len(raw) < 16:
        return None
    word = int.from_bytes(raw[8:12], "little")
    tag = int.from_bytes(raw[12:16], "little")
    if tag != STRING_TAG:
        return None
    n = word & ~LATIN1_FLAG
    body = raw[16:]
    if word & LATIN1_FLAG:
        return body[:n].decode("latin-1")
    return body[:2 * n].decode("utf-16-le")


def encode_string(header, text):
    try:
        body = text.encode("latin-1")
        word = len(text) | LATIN1_FLAG
    except UnicodeEncodeError:
        body = text.encode("utf-16-le")
        word = len(body) // 2
    body += b"\0" * (-len(body) % 8)
    return header + word.to_bytes(4, "little") + STRING_TAG.to_bytes(4, "little") + body


def merged_css(settings_json, colors_css):
    """The repo's CSS, then this machine's colours (written by
    best-linux-environment from settings.local), which win by coming last."""
    with open(settings_json, encoding="utf-8") as f:
        css = json.load(f).get("userDefinedCss", "")
    if colors_css and os.path.isfile(colors_css):
        with open(colors_css, encoding="utf-8") as f:
            css = css.rstrip("\n") + "\n\n" + f.read().rstrip("\n")
    return css


def extension_uuid(profile, ext_id):
    """The folder name Firefox gave the add-on, out of prefs.js."""
    prefs = os.path.join(profile, "prefs.js")
    needle = 'user_pref("extensions.webextensions.uuids", '
    try:
        with open(prefs, encoding="utf-8") as f:
            for line in f:
                if line.startswith(needle):
                    literal = line[len(needle):].rstrip().removesuffix(");")
                    return json.loads(json.loads(literal)).get(ext_id)
    except (OSError, ValueError):
        return None
    return None


def main():
    if len(sys.argv) < 5:
        print("usage: vimium-c-local.py PROFILE EXT_ID SETTINGS_JSON COLORS_CSS [BACKUP_DIR]", file=sys.stderr)
        sys.exit(2)
    profile, ext_id, settings_json, colors_css = sys.argv[1:5]
    backup_dir = sys.argv[5] if len(sys.argv) > 5 else None
    css = merged_css(settings_json, colors_css)

    uuid = extension_uuid(profile, ext_id)
    if not uuid:
        print("not-installed")
        return
    base = os.path.join(profile, "storage", "default", "moz-extension+++" + uuid)
    dbs = glob.glob(base + "^userContextId=4294967295/idb/*.sqlite") or glob.glob(base + "/idb/*.sqlite")
    if not dbs:
        # Never started since it was installed: the synced settings seed it.
        print("not-installed")
        return
    if len(dbs) > 1:
        skip("more than one storage file for Vimium C")
    db = dbs[0]

    con = sqlite3.connect(db)
    # Firefox's triggers name this function, and SQLite wants it to exist even
    # though they call it only for a value kept in a file of its own — which is
    # refused below before anything is written. If it is ever called, fail.
    def no_refcount(*_):
        raise sqlite3.OperationalError("update_refcount called")
    con.create_function("update_refcount", 2, no_refcount)
    try:
        row = con.execute("SELECT id FROM object_store WHERE name = ?", (STORE,)).fetchone()
        if not row:
            skip("Vimium C's storage has no " + STORE)
        store = row[0]
        rows = {}
        for name in (CSS_KEY, *CACHE_KEYS):
            r = con.execute(
                "SELECT data, file_ids FROM object_data WHERE object_store_id = ? AND key = ?",
                (store, encode_key(name)),
            ).fetchone()
            if r is not None:
                rows[name] = r
        # A value kept in a file of its own needs Firefox's refcount functions,
        # which only Firefox has: leave the whole thing to Vimium C's options.
        if any(r[1] is not None for r in rows.values()):
            skip("a value is stored outside the database")

        header = DEFAULT_HEADER
        current = None
        if CSS_KEY in rows:
            raw = unsnappy(rows[CSS_KEY][0])
            current = decode_string(raw)
            if current is None:
                skip("userDefinedCss is not a string")
            header = raw[:8]
        if current == css:
            print("unchanged")
            return

        if backup_dir:
            os.makedirs(backup_dir, exist_ok=True)
            for f in glob.glob(db + "*"):
                shutil.copy2(f, os.path.join(backup_dir, os.path.basename(f) + ".backup"))

        data = snappy(encode_string(header, css))
        if CSS_KEY in rows:
            con.execute(
                "UPDATE object_data SET data = ? WHERE object_store_id = ? AND key = ?",
                (data, store, encode_key(CSS_KEY)),
            )
        else:
            con.execute(
                "INSERT INTO object_data (object_store_id, key, data) VALUES (?, ?, ?)",
                (store, encode_key(CSS_KEY), data),
            )
        for name in CACHE_KEYS:
            if name in rows:
                con.execute(
                    "DELETE FROM object_data WHERE object_store_id = ? AND key = ?",
                    (store, encode_key(name)),
                )
        con.commit()
    finally:
        con.close()
    print("written")


if __name__ == "__main__":
    main()
