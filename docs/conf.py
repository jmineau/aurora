"""Sphinx configuration for the OpenNight documentation site."""

import datetime

project = "OpenNight"
author = "James Mineau"
copyright = f"{datetime.date.today().year}, {author}"

# Pages are Markdown (MyST). There are no releases and no Python API pages: the
# site describes the service, so it has one version, built from main.
extensions = ["myst_parser", "sphinx_copybutton"]
source_suffix = {".md": "markdown"}
exclude_patterns = ["_build"]

myst_enable_extensions = ["colon_fence", "dollarmath", "deflist"]
myst_heading_anchors = 3  # so [text](page.md#a-heading) links resolve

html_theme = "pydata_sphinx_theme"
html_title = project
html_baseurl = "https://docs.opennight.app/"
html_static_path = []
html_theme_options = {
    "github_url": "https://github.com/opennight/opennight",
    "logo": {"text": project},
    "navbar_align": "left",
    "show_toc_level": 2,
    "use_edit_page_button": True,
    "footer_start": ["copyright"],
    "footer_end": [],
}
html_context = {
    "github_user": "opennight",
    "github_repo": "opennight",
    "github_version": "main",
    "doc_path": "docs",
}
html_show_sourcelink = False
