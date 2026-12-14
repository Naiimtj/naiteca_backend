"""Convert (X)HTML chapters into safe, structured preview blocks.

Output never contains markup: only text runs (with italic/bold flags), headings,
image references and separators, so the frontend renders it without HTML
injection.
"""

import posixpath
import re
from html.parser import HTMLParser
from urllib.parse import unquote

_BLOCK_TAGS = {
    "p", "div", "li", "blockquote", "pre", "dt", "dd", "figcaption", "tr", "td",
    "th", "section", "article", "aside", "header", "footer", "center", "table",
    "ul", "ol", "dl", "body", "figure", "caption",
}
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_SKIP_TAGS = {"script", "style", "head", "title", "noscript", "template", "svg:title"}
_ITALIC = {"em", "i", "cite", "dfn", "var"}
_BOLD = {"strong", "b"}
_SPACES = re.compile(r"\s+")
_AROUND_NEWLINE = re.compile(r" *\n *")
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}", re.DOTALL)
_STYLE_BLOCK = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.IGNORECASE | re.DOTALL)
_FONT_DECLARATION = re.compile(r"(?:^|;)\s*font-family\s*:\s*([^;!}]+)", re.IGNORECASE)
_FONT_NAME = re.compile(r"[\w .-]+", re.UNICODE)
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "image", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
_ALLOWED_DECLARATIONS = {
    "break-after", "break-before", "float", "font-family", "font-size",
    "font-style", "font-variant", "font-weight", "page-break-after",
    "page-break-before", "text-align", "text-decoration", "text-indent",
    "text-transform", "vertical-align",
}
_INHERITED_STYLE = {
    "family", "size", "style", "weight", "align", "underline", "small_caps",
    "transform", "vertical",
}
_DEFAULT_STYLE = {
    "family": None,
    "size": 1.0,
    "style": "normal",
    "weight": 400,
    "vertical": "baseline",
    "underline": False,
    "small_caps": False,
    "transform": "none",
    "align": None,
    "indent": None,
    "drop": False,
    "break_before": False,
    "break_after": False,
}


def _local(tag: str) -> str:
    return tag.split(":")[-1].lower()


def font_family_from_declarations(declarations: str) -> str | None:
    match = _FONT_DECLARATION.search(declarations)
    if not match:
        return None
    value = match.group(1).strip()
    families: list[str] = []
    for item in value.split(","):
        family = item.strip().strip("\"'").strip()
        if not family or family.lower() in {"inherit", "initial", "unset", "revert"}:
            continue
        if len(family) > 80 or not _FONT_NAME.fullmatch(family):
            return None
        families.append(f'"{family}"' if " " in family else family)
    return ", ".join(families) or None


def _declarations(raw: str) -> dict[str, tuple[str, bool]]:
    declarations: dict[str, tuple[str, bool]] = {}
    for declaration in raw.split(";"):
        if ":" not in declaration:
            continue
        name, value = declaration.split(":", 1)
        name = name.strip().lower().lstrip("-")
        if name not in _ALLOWED_DECLARATIONS:
            continue
        important = bool(re.search(r"!\s*important\s*$", value, re.IGNORECASE))
        clean_value = re.sub(r"!\s*important\s*$", "", value, flags=re.IGNORECASE).strip()
        declarations[name] = (clean_value, important)
    return declarations


def _css_rules(css: str) -> list[tuple[str, int, dict[str, tuple[str, bool]], int]]:
    rules: list[tuple[str, int, dict[str, tuple[str, bool]], int]] = []
    for order, match in enumerate(_CSS_RULE.finditer(_CSS_COMMENT.sub("", css))):
        selectors, raw_declarations = match.groups()
        declarations = _declarations(raw_declarations)
        if not declarations or selectors.lstrip().startswith("@"):
            continue
        for selector in selectors.split(","):
            selector = selector.strip()
            if not selector or any(token in selector for token in (">", "+", "~", "[")):
                continue
            selector = re.sub(r"::?[\w-]+(?:\([^)]*\))?", "", selector)
            compounds = selector.split()
            if not compounds:
                continue
            specificity = sum(
                compound.count("#") * 100 + compound.count(".") * 10
                + sum(
                    part not in {"", "*"}
                    for part in re.split(r"[#.]", compound)[0:1]
                )
                for compound in compounds
            )
            rules.append((selector, specificity, declarations, order))
    return rules


def _matches_compound(compound: str, element: tuple[str, str | None, frozenset[str]]) -> bool:
    tag, element_id, classes = element
    name = re.split(r"[#.]", compound, maxsplit=1)[0]
    if name and name not in {"*", tag}:
        return False
    required_id = re.search(r"#([\w-]+)", compound)
    if required_id and element_id != required_id.group(1):
        return False
    return all(value in classes for value in re.findall(r"\.([\w-]+)", compound))


def _matches_selector(selector: str, elements: list[tuple[str, str | None, frozenset[str]]]) -> bool:
    compounds = selector.split()
    if not compounds or not _matches_compound(compounds[-1], elements[-1]):
        return False
    element_index = len(elements) - 2
    for compound in reversed(compounds[:-1]):
        while element_index >= 0 and not _matches_compound(compound, elements[element_index]):
            element_index -= 1
        if element_index < 0:
            return False
        element_index -= 1
    return True


def _weight(value: str) -> int | None:
    value = value.strip().lower()
    if value == "bold":
        return 700
    if value in {"normal", "inherit", "initial"}:
        return 400
    if re.fullmatch(r"[1-9]00", value):
        return int(value)
    return None


def _relative_length(value: str, parent: float) -> float | None:
    value = value.strip().lower()
    if match := re.fullmatch(r"(-?\d*\.?\d+)em", value):
        result = parent * float(match.group(1))
    elif match := re.fullmatch(r"(-?\d*\.?\d+)%", value):
        result = parent * float(match.group(1)) / 100
    elif match := re.fullmatch(r"(-?\d*\.?\d+)px", value):
        result = float(match.group(1)) / 16
    elif value in {"0", "0.0"}:
        result = 0.0
    else:
        return None
    return round(result, 4) if abs(result) <= 10 else None


def _always(value: str) -> bool:
    return value.strip().lower() in {"always", "page", "right", "left", "recto", "verso"}


class _BlockParser(HTMLParser):
    def __init__(
        self,
        base_dir: str,
        styles: str = "",
        heading_targets: dict[str | None, tuple[int, str | None]] | None = None,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.base_dir = base_dir
        self.css_rules = _css_rules(styles)
        self.heading_targets = heading_targets or {}
        self._document_heading_used = False
        self._chapter_label: str | None = None
        self._elements: list[tuple[str, str | None, frozenset[str]]] = []
        self._frames: list[tuple[str, dict, str | None, str | None, str | None]] = []
        self._style = {**_DEFAULT_STYLE}
        self._link: str | None = None
        self._anchor_id: str | None = None
        self._note_id: str | None = None
        self.blocks: list[dict] = []
        self._runs: list[dict] = []
        self._type = "p"
        self._level = 0
        self._skip = 0
        self._pre = 0
        self._quote = 0

    def _computed_style(
        self, name: str, attributes: dict[str, str | None]
    ) -> dict:
        parent = self._style
        style = {
            key: parent[key] if key in _INHERITED_STYLE else _DEFAULT_STYLE[key]
            for key in _DEFAULT_STYLE
        }
        if name in _ITALIC:
            style["style"] = "italic"
        elif name in {"sup"}:
            style["vertical"] = "super"
            style["size"] *= 0.75
        elif name in {"sub"}:
            style["vertical"] = "sub"
            style["size"] *= 0.75
        elif name in _BOLD:
            style["weight"] = 700
        elif name == "u":
            style["underline"] = True

        winners: dict[str, tuple[tuple[int, int, int], str]] = {}
        for selector, specificity, declarations, order in self.css_rules:
            if not _matches_selector(selector, self._elements):
                continue
            for property_name, (value, important) in declarations.items():
                priority = (int(important), specificity, order)
                if property_name not in winners or priority > winners[property_name][0]:
                    winners[property_name] = (priority, value)
        inline = _declarations(attributes.get("style") or "")
        for property_name, (value, important) in inline.items():
            priority = (int(important), 10000, len(self.css_rules) + 1)
            if property_name not in winners or priority > winners[property_name][0]:
                winners[property_name] = (priority, value)

        for property_name, (_priority, raw_value) in winners.items():
            value = raw_value.strip().lower()
            if property_name == "font-family":
                family = font_family_from_declarations(f"font-family: {raw_value.strip()}")
                if family:
                    style["family"] = family
            elif property_name == "font-style" and value in {
                "normal", "italic", "oblique"
            }:
                style["style"] = value
            elif property_name == "font-weight":
                weight = _weight(value)
                if weight is not None:
                    style["weight"] = weight
            elif property_name == "font-size":
                size = _relative_length(value, parent["size"])
                if size is not None:
                    style["size"] = size
            elif property_name == "vertical-align" and value in {
                "baseline", "super", "sub"
            }:
                style["vertical"] = value
            elif property_name == "text-decoration":
                style["underline"] = "underline" in value
            elif property_name == "font-variant":
                style["small_caps"] = value == "small-caps"
            elif property_name == "text-transform" and value in {
                "none", "uppercase", "lowercase", "capitalize"
            }:
                style["transform"] = value
            elif property_name == "text-align" and value in {
                "left", "right", "center", "justify"
            }:
                style["align"] = value
            elif property_name == "text-indent":
                indent = _relative_length(value, 1)
                if indent is not None:
                    style["indent"] = indent
            elif property_name == "float":
                style["drop"] = value == "left"
            elif property_name in {"break-before", "page-break-before"}:
                style["break_before"] = style["break_before"] or _always(value)
            elif property_name in {"break-after", "page-break-after"}:
                style["break_after"] = style["break_after"] or _always(value)
        return style

    def _append_break(self) -> None:
        if not self.blocks or self.blocks[-1].get("type") != "break":
            self.blocks.append({"type": "break"})

    def _flush(self) -> None:
        runs: list[dict] = []
        for run in self._runs:
            if runs and {
                key: value for key, value in runs[-1].items() if key != "t"
            } == {key: value for key, value in run.items() if key != "t"}:
                runs[-1] = {**runs[-1], "t": runs[-1]["t"] + run["t"]}
            else:
                runs.append(run)
        if runs:
            runs[0] = {**runs[0], "t": runs[0]["t"].lstrip()}
            runs[-1] = {**runs[-1], "t": runs[-1]["t"].rstrip()}
            if not self._pre:
                runs = [{**run, "t": _AROUND_NEWLINE.sub("\n", run["t"])} for run in runs]
            runs = [run for run in runs if run["t"].strip()]
        if runs:
            document_heading = self.heading_targets.get(None)
            if document_heading and not self._document_heading_used and not self._note_id:
                self._type, self._level = "h", document_heading[0]
                self._chapter_label = document_heading[1]
                self._document_heading_used = True
            block: dict = {
                "type": "note" if self._note_id else self._type,
                "runs": runs,
            }
            if self._type == "h":
                block["level"] = self._level
            if self._style["align"] is not None:
                block["align"] = self._style["align"]
            if self._style["indent"] is not None:
                block["indent"] = self._style["indent"]
            if self._chapter_label:
                block["chapter"] = self._chapter_label
            visible_length = sum(len(run["t"]) for run in runs)
            if (
                self._type == "p"
                and not self._note_id
                and visible_length <= 160
                and self._style["align"] == "center"
                and self._style["weight"] >= 600
                and self._style["size"] >= 1.1
            ):
                block["keep_next"] = True
            if self._note_id:
                block["id"] = self._note_id
            elif self._elements and self._elements[-1][1]:
                block["id"] = self._elements[-1][1]
            self.blocks.append(block)
        self._runs = []
        self._type = "quote" if self._quote else "p"
        self._level = 0
        self._chapter_label = None

    def _image(self, src: str | None) -> None:
        if not src or src.startswith(("data:", "http:", "https:")):
            return
        self._flush()
        target = posixpath.normpath(posixpath.join(self.base_dir, unquote(src.split("#")[0])))
        self.blocks.append({"type": "img", "src": target.lstrip("/")})

    def _open_element(self, name: str, attributes: dict[str, str | None]) -> None:
        if name in _VOID_TAGS:
            return
        previous_style = self._style
        previous_link = self._link
        previous_anchor = self._anchor_id
        previous_note = self._note_id
        classes = frozenset((attributes.get("class") or "").split())
        self._elements.append((name, attributes.get("id"), classes))
        self._style = self._computed_style(name, attributes)
        href = attributes.get("href")
        if name == "a" and href and "#" in href:
            self._link = href.rsplit("#", 1)[-1]
        anchor_id = attributes.get("id")
        if anchor_id:
            self._anchor_id = anchor_id
        if (
            attributes.get("role") == "doc-footnote"
            or attributes.get("epub:type") == "footnote"
        ):
            self._note_id = anchor_id
        self._frames.append(
            (name, previous_style, previous_link, previous_anchor, previous_note)
        )

    def _close_element(self, name: str) -> None:
        for index in range(len(self._frames) - 1, -1, -1):
            if self._frames[index][0] != name:
                continue
            _tag, style, link, anchor, note = self._frames[index]
            self._style = style
            self._link = link
            self._anchor_id = anchor
            self._note_id = note
            del self._frames[index:]
            del self._elements[index:]
            return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = _local(tag)
        if name in _SKIP_TAGS or tag.lower() in _SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        attributes = {key.lower(): value for key, value in attrs}
        block_element = name in _HEADINGS or name in _BLOCK_TAGS
        element_id = attributes.get("id")
        heading_target = self.heading_targets.get(element_id) if element_id else None
        heading_level = heading_target[0] if heading_target else None
        heading_label = heading_target[1] if heading_target else None
        if block_element:
            self._flush()
            self._chapter_label = heading_label
        self._open_element(name, attributes)
        if block_element and self._style["break_before"]:
            self._append_break()
        if name == "img":
            self._image(attributes.get("src"))
        elif name == "image":
            self._image(attributes.get("xlink:href") or attributes.get("href"))
        elif name == "br":
            self._runs.append({"t": "\n"})
        elif name == "hr":
            self._flush()
            self.blocks.append({"type": "hr"})
        elif name == "pagebreak":
            self._flush()
            self._append_break()
        elif heading_level is not None:
            self._type, self._level = "h", heading_level
        elif name in _HEADINGS:
            self._type, self._level = "h", _HEADINGS[name]
        elif name in _BLOCK_TAGS:
            if name == "blockquote":
                self._quote += 1
                self._type = "quote"
            elif name == "pre":
                self._pre += 1
            elif name == "li":
                self._type = "li"

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        name = _local(tag)
        if name in _SKIP_TAGS or tag.lower() in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif name not in _VOID_TAGS:
            self._close_element(name)

    def handle_endtag(self, tag: str) -> None:
        name = _local(tag)
        if name in _SKIP_TAGS or tag.lower() in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if name in _HEADINGS or name in _BLOCK_TAGS:
            self._flush()
            if self._style["break_after"]:
                self._append_break()
            if name == "blockquote":
                self._quote = max(0, self._quote - 1)
                self._type = "quote" if self._quote else "p"
            elif name == "pre":
                self._pre = max(0, self._pre - 1)
        self._close_element(name)

    def handle_data(self, data: str) -> None:
        if self._skip or not data:
            return
        text = data if self._pre else _SPACES.sub(" ", data)
        if not text.strip() and not self._runs:
            return
        run: dict = {"t": text}
        style = self._style
        if style["family"]:
            run["f"] = style["family"]
        if style["size"] != 1:
            run["s"] = round(style["size"], 4)
        if style["weight"] >= 600:
            run["b"] = True
        if style["weight"] not in {400, 700}:
            run["w"] = style["weight"]
        if style["style"] != "normal":
            run["i"] = True
            if style["style"] == "oblique":
                run["fs"] = "oblique"
        if style["vertical"] in {"super", "sub"}:
            run["vertical"] = style["vertical"]
        if style["underline"]:
            run["underline"] = True
        if style["small_caps"]:
            run["small_caps"] = True
        if style["transform"] != "none":
            run["transform"] = style["transform"]
        if style["drop"]:
            run["drop"] = True
        if self._link:
            run["link"] = self._link
        if self._anchor_id:
            run["anchor"] = self._anchor_id
        self._runs.append(run)


def html_to_blocks(
    markup: str,
    base_dir: str = "",
    styles: str = "",
    heading_targets: dict[str | None, tuple[int, str | None]] | None = None,
) -> list[dict]:
    inline_styles = "\n".join(_STYLE_BLOCK.findall(markup))
    parser = _BlockParser(
        base_dir, f"{styles}\n{inline_styles}", heading_targets
    )
    parser.feed(markup)
    parser.close()
    parser._flush()
    return parser.blocks


def decode_markup(raw: bytes) -> str:
    head = raw[:1024].decode("ascii", "ignore")
    match = re.search(r"""(?:encoding|charset)\s*=\s*["']?([\w.-]+)""", head, re.IGNORECASE)
    for encoding in (match.group(1) if match else None, "utf-8", "cp1252"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")
