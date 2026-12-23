"""A MkDocs hook for the reference pages.

The package's docstrings use reStructuredText roles, such as
``:class:`~cendat.contracts.Listing```, which Markdown leaves as text. This
hook shows each such reference as code: the last part of the name when the
reference starts with ``~``, the name as written otherwise. A name that has
an entry on the same page, such as ``cendat.Listing``, becomes a link to it.
A reference to a private name (one that starts with ``_``) is left out,
with the parentheses or the colon that held it.
A paragraph that ends in ``::`` (reStructuredText's mark for the code block
that follows) ends in ``:``.
"""

import re

_ROLE = re.compile(r":(?:class|meth|func|attr|data|mod|exc|obj):<code>(~?)([^<]+)</code>")
_PRIVATE = "\x00private\x00"
_ANCHOR = re.compile(r'id="(cendat\.[^"]+)"')


def _anchor(target, anchors):
    """The id of the entry on this page that ``target`` names, or None."""
    parts = target.split(".")
    for start in range(len(parts)):
        candidate = "cendat." + ".".join(parts[start:])
        if candidate in anchors:
            return candidate
    return None


def on_page_content(html, page, config, files):
    if not page.file.src_uri.startswith("reference/"):
        return html
    anchors = set(_ANCHOR.findall(html))

    def replace(match):
        short, target = match.group(1), match.group(2)
        if target.rsplit(".", 1)[-1].startswith("_"):
            return _PRIVATE
        shown = target.rsplit(".", 1)[-1] if short else target
        anchor = _anchor(target, anchors)
        if anchor is None:
            return f"<code>{shown}</code>"
        return f'<a href="#{anchor}"><code>{shown}</code></a>'

    html = _ROLE.sub(replace, html)
    html = re.sub(r"\s*\(" + _PRIVATE + r"\)", "", html)
    html = html.replace("(" + _PRIVATE + ": ", "(").replace(_PRIVATE, "")
    return html.replace("::</p>", ":</p>")
