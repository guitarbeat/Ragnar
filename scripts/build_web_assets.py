#!/usr/bin/env python3
"""Build minified, content-hashed web assets and rewrite their references.

Run after editing any of the sources below (ragnar_modern.js, skyview*.js,
kiosk_keyboard.js, i18n.js, tailwind.css), then commit the regenerated
web/assets/, web/scripts/assets/ and web/css/assets/ files together with the
rewritten references. The dashboard HTML is served no-store and the hashed
assets are served `immutable` (see _send_web in webapp_modern.py), so a new
hash is the cache-bust.

Minifier: esbuild if available (PATH or $ESBUILD), else terser for JS.
Identifiers are never renamed: these are classic scripts whose top-level
functions are called from inline onclick handlers. With no minifier (e.g.
on the Pi) the hashed file is a verbatim copy -- still gzipped + immutable,
just larger -- and a warning is printed. CSS falls back to a conservative
comment/whitespace stripper.

Output dirs avoid the name `dist/` (gitignored) and keep i18n/tailwind under
the public /scripts/ and /css/ prefixes the login page needs pre-auth.
"""
import gzip
import hashlib
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (source, output dir, public URL prefix) -- order matters: skyview_vr's hash
# is rewritten into skyview.js, and skyview/keyboard hashes into
# ragnar_modern.js, before those files are themselves built.
ASSETS = [
    ("web/scripts/skyview_vr.js", "web/assets", "/assets"),
    ("web/scripts/skyview.js", "web/assets", "/assets"),
    ("web/scripts/kiosk_keyboard.js", "web/assets", "/assets"),
    ("web/scripts/i18n.js", "web/scripts/assets", "/scripts/assets"),
    ("web/css/tailwind.css", "web/css/assets", "/css/assets"),
    ("web/scripts/ragnar_modern.js", "web/assets", "/assets"),
]

# Files whose references get rewritten to the hashed URLs.
REFERENCE_FILES = [
    "web/index_modern.html",
    "web/scripts/ragnar_modern.js",
    "web/scripts/skyview.js",
]


def find_esbuild():
    cand = os.environ.get("ESBUILD") or shutil.which("esbuild")
    if cand:
        return cand
    # VM dev environment: esbuild may only exist in the npx cache.
    cache = os.path.expanduser("~/.npm/_npx")
    if os.path.isdir(cache):
        for entry in sorted(os.listdir(cache)):
            path = os.path.join(cache, entry, "node_modules", ".bin", "esbuild")
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return None


def minify_css_fallback(text):
    """Strip /* */ comments and collapse whitespace outside strings."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c in "\"'":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        elif c.isspace():
            j = i
            while j < n and text[j].isspace():
                j += 1
            out.append(" ")
            i = j
        else:
            out.append(c)
            i += 1
    css = "".join(out)
    css = re.sub(r"\s*([{}:;,>])\s*", r"\1", css)
    css = css.replace(";}", "}")
    return css.strip() + "\n"


def minify(src_path, esbuild):
    with open(src_path, "rb") as fh:
        raw = fh.read()
    is_css = src_path.endswith(".css")
    if esbuild:
        args = [esbuild, src_path, "--charset=utf8", "--legal-comments=none"]
        if is_css:
            args += ["--minify", "--loader:.css=css"]
        else:
            # Whitespace + syntax only: never rename top-level identifiers,
            # inline handlers call them by name.
            args += ["--minify-whitespace", "--minify-syntax"]
        proc = subprocess.run(args, capture_output=True)
        if proc.returncode == 0 and proc.stdout:
            return raw, proc.stdout, "esbuild"
        print(f"  esbuild failed for {src_path}: "
              f"{proc.stderr.decode(errors='replace')[:300]}", file=sys.stderr)
    if not is_css and shutil.which("terser"):
        proc = subprocess.run(
            ["terser", src_path, "--compress", "--format", "comments=false"],
            capture_output=True)
        if proc.returncode == 0 and proc.stdout:
            return raw, proc.stdout, "terser"
    if is_css:
        return raw, minify_css_fallback(raw.decode("utf-8")).encode(), "css-fallback"
    print(f"  WARNING: no JS minifier found; {src_path} copied verbatim "
          f"(hashed + gzipped, not minified)", file=sys.stderr)
    return raw, raw, "verbatim"


def main():
    esbuild = find_esbuild()
    print(f"esbuild: {esbuild or 'not found'}")
    urls = {}  # stem -> public URL
    for src, outdir, prefix in ASSETS:
        src_path = os.path.join(ROOT, src)
        # Rewrite references to already-built assets inside this source
        # before hashing it (skyview -> skyview_vr, ragnar -> skyview/kb).
        if urls:
            rewrite_references([src], urls)
        raw, built, how = minify(src_path, esbuild)
        stem, ext = os.path.splitext(os.path.basename(src))
        digest = hashlib.sha256(built).hexdigest()[:12]
        name = f"{stem}.{digest}.min{ext}"
        out_path = os.path.join(ROOT, outdir, name)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        # Remove stale hashed builds of the same asset.
        for old in os.listdir(os.path.dirname(out_path)):
            if re.fullmatch(re.escape(stem) + r"\.[0-9a-f]{12}\.min" + re.escape(ext), old) \
                    and old != name:
                os.remove(os.path.join(os.path.dirname(out_path), old))
        with open(out_path, "wb") as fh:
            fh.write(built)
        if ext == ".js" and shutil.which("node"):
            chk = subprocess.run(["node", "--check", out_path], capture_output=True)
            if chk.returncode != 0:
                print(chk.stderr.decode(errors="replace"), file=sys.stderr)
                return 1
        urls[stem] = f"{prefix}/{name}"
        print(f"{src}: {len(raw)} -> {len(built)} bytes "
              f"(gzip {len(gzip.compress(built, 9))}) via {how} => {urls[stem]}")
    rewrite_references(REFERENCE_FILES, urls)
    print("references rewritten in:", ", ".join(REFERENCE_FILES))
    return 0


def rewrite_references(files, urls):
    for rel in files:
        path = os.path.join(ROOT, rel)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        original = text
        for stem, url in urls.items():
            # Any prior hashed/placeholder reference to this asset.
            text = re.sub(
                r"/(?:assets|scripts/assets|css/assets)/" + re.escape(stem) +
                r"\.[0-9a-f]{12}\.min\.(?:js|css)", url, text)
        if text != original:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)


if __name__ == "__main__":
    sys.exit(main())
