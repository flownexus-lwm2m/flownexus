# Configuration file for the Sphinx documentation builder.
#
# For a full list of options see:
# https://www.sphinx-doc.org/en/master/usage/configuration.html

import json
import os
import subprocess

import yaml

project = "flownexus"

try:
    version = (
        subprocess.check_output(["git", "describe", "--tags", "--dirty"]).decode("utf-8").strip()
    )
except subprocess.CalledProcessError as e:
    raise RuntimeError("No git tags found. Documentation build requires at least one tag.") from e

release = version

extensions = [
    "mgram.sphinx",
    "sphinx_copybutton",
]

copybutton_prompt_text = r"(?:host|local|vserver|uart):[^$]*\$ "
copybutton_prompt_is_regexp = True

html_theme = "sphinx_book_theme"
html_title = "flownexus"
html_static_path = ["_static"]
templates_path = ["_templates"]
html_favicon = "_static/flownexus_favicon.svg"
html_baseurl = "https://docs.flownexus.org/"
html_show_copyright = False
html_show_sphinx = False

html_css_files = [
    "custom.css",
]

# The HTML build replaces reference/api_redoc and reference/public_api_redoc with
# standalone ReDoc pages that embed the generated OpenAPI schemas. Other
# builders keep the placeholder text.
openapi_specs = {
    "reference/api_redoc": (
        "flownexus Internal Django OpenAPI",
        "../build/generated/openapi-schema.yaml",
    ),
    "reference/public_api_redoc": (
        "flownexus Public Device API",
        "../build/generated/openapi-public-schema.yaml",
    ),
}
redoc_uri = "https://cdn.jsdelivr.net/npm/redoc@2.5.0/bundles/redoc.standalone.js"


def redoc_pages(app):
    for page, (title, path) in openapi_specs.items():
        with open(os.path.join(app.confdir, path), encoding="utf-8") as f:
            spec = json.dumps(yaml.safe_load(f)).replace("</", "<\\/")
        context = {"spec": spec, "redoc_uri": redoc_uri, "redoc_title": title}
        yield page, context, "redoc.html"


def setup(app):
    app.connect("html-collect-pages", redoc_pages)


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
