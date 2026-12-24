# Configuration file for the Sphinx documentation builder.
#
# For a full list of options see:
# https://www.sphinx-doc.org/en/master/usage/configuration.html

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

sys.path.insert(0, os.path.abspath("_ext"))

project = "flownexus"

try:
    version = (
        subprocess.check_output(["git", "describe", "--tags", "--dirty"]).decode("utf-8").strip()
    )
except subprocess.CalledProcessError as e:
    raise RuntimeError("No git tags found. Documentation build requires at least one tag.") from e

release = version

extensions = [
    "bento_slides",
    "mgram.sphinx",
    "sphinx_copybutton",
    "sphinx_llm.txt",
    "sphinx_sitemap",
    "sphinxext.opengraph",
]

copybutton_prompt_text = r"(?:host|local|vserver|uart):[^$]*\$ "
copybutton_prompt_is_regexp = True

html_theme = "sphinx_book_theme"
html_title = "flownexus"
html_static_path = ["_static"]
templates_path = ["_templates"]
html_favicon = "_static/flownexus_favicon.svg"
html_baseurl = "https://docs.flownexus.org/"
html_extra_path = ["_extra"]
html_show_copyright = False
html_show_sphinx = False

llms_txt_description = "flownexus documentation: open-source LwM2M platform for Zephyr devices."
llms_txt_full_build = True
llms_txt_suffix_mode = "replace"
llms_txt_nested_enabled = False
llms_txt_preserve_unknown_nodes = False
llms_txt_suppress_unknown_node_warnings = ["caption", "meta", "mgram_node"]
markdown_http_base = html_baseurl.rstrip("/")

sitemap_url_scheme = "{link}"
sitemap_excludes = ["search.html", "genindex.html"]

ogp_site_url = html_baseurl
ogp_site_name = "flownexus documentation"
ogp_image = "https://docs.flownexus.org/_static/og_logo.png"
ogp_enable_meta_description = True

html_css_files = [
    "custom.css",
]

mgram_theme = "diagrams/theme.toml"


def mgram_ref_resolver(app, fromdocname, ref):
    docname, _, anchor = ref.partition("#")
    if docname not in app.env.all_docs:
        return None
    uri = app.builder.get_relative_uri(fromdocname, docname)
    return f"{uri}#{anchor}" if anchor else uri


# The HTML build replaces reference/api_redoc and reference/public_api_redoc with
# standalone ReDoc pages that embed the generated OpenAPI schemas. Other
# builders keep the placeholder text.
openapi_specs = {
    "reference/api_redoc": (
        "Internal Django OpenAPI",
        "Interactive ReDoc reference for the flownexus internal Django OpenAPI "
        "schema, covering ingest, device operations, and fleet management routes.",
        "../build/generated/openapi-schema.yaml",
        [{"url": "http://127.0.0.1:8000", "description": "Host-local Django ingest endpoint"}],
    ),
    "reference/public_api_redoc": (
        "Public Device API",
        "Interactive ReDoc reference for the flownexus public device API, covering "
        "endpoints, values, history, firmware updates, and LwM2M operations.",
        "../build/generated/openapi-public-schema.yaml",
        [{"url": "https://dashboard.example.com", "description": "flownexus dashboard"}],
    ),
}
redoc_uri = "../_static/vendor/redoc/redoc.standalone.js"


def redoc_pages(app):
    for page, (title, description, path, servers) in openapi_specs.items():
        with open(os.path.join(app.confdir, path), encoding="utf-8") as f:
            schema = yaml.safe_load(f)
        schema.setdefault("servers", servers)
        spec = json.dumps(schema).replace("</", "<\\/")
        context = {
            "spec": spec,
            "redoc_uri": redoc_uri,
            "redoc_title": title,
            "redoc_description": description,
            "redoc_canonical": f"{html_baseurl}{page}.html",
        }
        yield page, context, "redoc.html"


REDOC_VERSION = "2.5.0"
REDOC_INTEGRITY = (
    "sha512-NpYsOZ1PD9qFdjbLVBZJWptqE+4Y6TkUuvEOqPUmoH7AKOmPcE+"
    "hYjotLxQNTqVoWL4z0T2uxILmcc8JGDci+Q=="
)
REDOC_TARBALL = f"https://registry.npmjs.org/redoc/-/redoc-{REDOC_VERSION}.tgz"
REDOC_LOGO_URL = "https://cdn.redoc.ly/redoc/logo-mini.svg"


def vendor_redoc(app):
    """Fetch the pinned ReDoc bundle so visitors load it from our own host.

    The Redocly logo URL is replaced so viewing the API pages makes no
    third-party request. The result is gitignored.
    """
    out = os.path.join(app.confdir, "_static", "vendor", "redoc")
    target = os.path.join(out, "redoc.standalone.js")
    if os.path.exists(target):
        return
    with urllib.request.urlopen(REDOC_TARBALL, timeout=60) as response:
        tarball = response.read()
    digest = "sha512-" + base64.b64encode(hashlib.sha512(tarball).digest()).decode()
    if digest != REDOC_INTEGRITY:
        raise RuntimeError(f"redoc@{REDOC_VERSION}: tarball integrity mismatch ({digest})")
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as archive:
        bundle = archive.extractfile("package/bundles/redoc.standalone.js").read()
        license_text = archive.extractfile("package/LICENSE").read()
    if bundle.count(REDOC_LOGO_URL.encode()) != 1:
        raise RuntimeError("redoc bundle: logo URL not found exactly once")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "LICENSE"), "wb") as f:
        f.write(license_text)
    with open(target, "wb") as f:
        f.write(bundle.replace(REDOC_LOGO_URL.encode(), b"data:,"))


def dedupe_sitemap(app, exception):
    if exception or app.builder.name != "html":
        return
    path = Path(app.outdir) / "sitemap.xml"
    if not path.exists():
        return
    tree = ET.parse(path)
    root = tree.getroot()
    seen = set()
    for url in list(root):
        loc = url.find("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")
        if loc is not None and loc.text in seen:
            root.remove(url)
        elif loc is not None:
            seen.add(loc.text)
    ET.register_namespace("", "http://www.sitemaps.org/schemas/sitemap/0.9")
    tree.write(path, xml_declaration=True, encoding="utf-8", method="xml")


def setup(app):
    app.connect("builder-inited", vendor_redoc)
    app.connect("html-collect-pages", redoc_pages)
    app.connect("build-finished", dedupe_sitemap, priority=900)


html_theme_options = {
    "repository_url": "https://github.com/flownexus-lwm2m/flownexus",
    "repository_branch": "main",
    "path_to_docs": "doc/source/",
    "use_repository_button": True,
    "use_issues_button": True,
    "use_edit_page_button": True,
    "use_download_button": False,
    "navigation_with_keys": False,
    "navbar_persistent": [],
    "footer_content_items": [],
    "logo": {
        "image_light": "_static/flownexus_logo_dark.svg",
        "image_dark": "_static/flownexus_logo_light.svg",
    },
}
