"""pycaption classes with the fixes that unshackle needs. Import it in a function: it loads pycaption."""

from __future__ import annotations

import pycaption
from pycaption.base import DEFAULT_LANGUAGE_CODE
from pycaption.geometry import Layout, UnitEnum, VerticalAlignmentEnum


class TtmlReader(pycaption.DFXPReader):
    """A DFXPReader that keeps the cues of every div in time order; pycaption keeps only the last div of a language."""

    def read(self, content: str) -> pycaption.CaptionSet:
        document = self._get_dfxp_parser_class()(content, read_invalid_positioning=self.read_invalid_positioning)
        captions: dict[str, pycaption.CaptionList] = {}
        for p in document.find_all("p"):
            div = p.find_parent("div")
            if div and p.get_text().strip() and (caption := self._convert_p_tag_to_caption(p)):
                lang = next((e["xml:lang"] for e in p.parents if e.has_attr("xml:lang")), DEFAULT_LANGUAGE_CODE)
                captions.setdefault(lang, pycaption.CaptionList(layout_info=div.layout_info)).append(caption)
        for caption_list in captions.values():
            caption_list.sort(key=lambda c: c.start)
        styles = {
            id_: self._convert_style(style)
            for style in document.find_all("style")
            if (id_ := style.attrs.get("xml:id") or style.attrs.get("id"))
            and "region" not in [parent.name for parent in style.parents]
        }
        caption_set = pycaption.CaptionSet(captions, styles=styles)
        if caption_set.is_empty():
            raise pycaption.exceptions.CaptionReadNoCaptions("empty caption file")
        return caption_set


class WebVTTWriter(pycaption.WebVTTWriter):
    """A WebVTTWriter that leaves a cue of a bottom-aligned region that ends in the lower half at the bottom.

    pycaption puts a cue at the top of its region whatever tts:displayAlign says, and reads a missing one as bottom.
    """

    def _convert_positioning(self, layout: Layout | None) -> str:
        origin, extent = (layout.origin, layout.extent) if layout else (None, None)
        if (
            layout
            and origin
            and extent
            and layout.alignment
            and layout.alignment.vertical == VerticalAlignmentEnum.BOTTOM
            and origin.y.unit == extent.vertical.unit == UnitEnum.PERCENT
            and origin.y.value + extent.vertical.value > 50
        ):
            layout = Layout(extent=extent, padding=layout.padding, alignment=layout.alignment)
        return str(super()._convert_positioning(layout))
