# SPDX-FileCopyrightText: 2026 Jonas Remmert
# SPDX-License-Identifier: Apache-2.0

"""Sphinx extension: Bento slide decks as read-only HTML players.

decks/<name>.bento.json is built into slides/<name>.html (a read-only Bento
player). Asset values that are not data URIs are paths relative to the source
directory; .mgram sources are rendered to SVG with mgram_theme.

    .. bento-deck:: flownexus_overview
"""

import base64
import hashlib
import html
import json
import mimetypes
import os
import urllib.request
from pathlib import Path

from docutils import nodes
from sphinx.util.docutils import SphinxDirective

BENTO_VERSION = "1.3.2"
BENTO_INTEGRITY = (
    "sha512-/lOOX+L+i52IwGdvg57/8W/GYPcXQzEXF4Xs+nAfmyR1a1UPm6sO90uNzi8iN4S/"
    "bxrwt/LsNzJZLGD45M+ybg=="
)
BENTO_URL = (
    f"https://github.com/nyblnet/bento/releases/download/v{BENTO_VERSION}/Bento_Slides.bento.html"
)
DOC_BLOCK = '<script type="application/bento+json" id="bento-doc"></script>'
PRESENT_JS = (
    "const f = this.closest('.fnx-deck').querySelector('iframe');"
    " f.requestFullscreen(); f.contentWindow.focus();"
)


def decks_dir(app):
    return Path(app.confdir) / "decks"


def cache_dir(app):
    return Path(app.confdir).parent / "build" / "cache" / "bento"


def load_deck(app, name):
    return json.loads((decks_dir(app) / f"{name}.bento.json").read_text(encoding="utf-8"))


def shell(app):
    """The pinned Bento shell, cached outside the published tree."""
    target = cache_dir(app) / f"Bento_Slides-{BENTO_VERSION}.bento.html"
    if not target.exists():
        with urllib.request.urlopen(BENTO_URL, timeout=60) as response:
            data = response.read()
        digest = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
        if digest != BENTO_INTEGRITY:
            raise RuntimeError(f"bento@{BENTO_VERSION}: shell integrity mismatch ({digest})")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    text = target.read_text(encoding="utf-8")
    if text.count(DOC_BLOCK) != 1:
        raise RuntimeError("bento shell: empty #bento-doc block not found exactly once")
    return text


def embed(app, path):
    source = Path(app.confdir) / path
    if source.suffix == ".mgram":
        import mgram
        from mgram.svg import render

        diagram = mgram.render(
            source.read_text(encoding="utf-8"),
            mgram.load_theme(os.path.join(app.confdir, app.config.mgram_theme)),
            source.stem,
            str(source.parent),
        )
        data, mime = render(diagram.scene, diagram.theme).encode(), "image/svg+xml"
    else:
        data = source.read_bytes()
        mime = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def splice(template, doc):
    block = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return template.replace(DOC_BLOCK, DOC_BLOCK.replace("></", f">{block}</"))


def build_decks(app, exception):
    if exception or app.builder.name != "html":
        return
    decks = sorted(decks_dir(app).glob("*.bento.json"))
    if not decks:
        return
    template = shell(app)
    out = Path(app.outdir) / "slides"
    out.mkdir(parents=True, exist_ok=True)
    for deck in decks:
        name = deck.name.removesuffix(".bento.json")
        doc = json.loads(deck.read_text(encoding="utf-8"))
        for key in ("docId", "collab", "template"):
            doc.pop(key, None)
        doc["assets"] = {
            key: value if value.startswith("data:") else embed(app, value)
            for key, value in doc.get("assets", {}).items()
        }
        player = splice(template, {**doc, "readonly": True})
        (out / f"{name}.html").write_text(player, encoding="utf-8")


class BentoDeck(SphinxDirective):
    """Embed a deck player with present and open actions."""

    required_arguments = 1

    def run(self):
        name = self.arguments[0]
        deck = load_deck(self.env.app, name)
        self.env.note_dependency(str(decks_dir(self.env.app) / f"{name}.bento.json"))
        root = "../" * self.env.docname.count("/")
        player = f"{root}slides/{name}.html"
        title = html.escape(deck.get("title", name))
        count = sum(1 for s in deck.get("slides", []) if not s.get("hidden"))
        markup = f"""<div class="fnx-deck">
  <div class="fnx-deck-bar">
    <div class="fnx-deck-heading">
      <span class="fnx-deck-title">{title}</span>
      <span class="fnx-deck-meta">{count} slides · use ← → to navigate</span>
    </div>
    <div class="fnx-deck-actions">
      <button type="button" class="fnx-deck-btn fnx-deck-primary"
              onclick="{PRESENT_JS}">
        <i class="fa-solid fa-expand" aria-hidden="true"></i> Present</button>
      <a class="fnx-deck-btn" href="{player}" target="_blank" rel="noopener">
        <i class="fa-solid fa-arrow-up-right-from-square" aria-hidden="true"></i> New tab</a>
    </div>
  </div>
  <div class="fnx-deck-stage">
    <iframe src="{player}" title="{title}" loading="lazy"
            allow="fullscreen" allowfullscreen></iframe>
  </div>
</div>"""
        return [nodes.raw("", markup, format="html")]


def setup(app):
    app.add_directive("bento-deck", BentoDeck)
    app.connect("build-finished", build_decks)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
