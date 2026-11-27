from __future__ import annotations

from collections.abc import Mapping

from paper_reviewer.domain.document import DocumentBlock
from paper_reviewer.retrieval.ranking import search_blocks

_MAX_RANGE_BLOCKS = 120
_MAX_RANGE_TEXT = 28_000


class PaperReaderTools:
    def __init__(
        self, blocks: list[DocumentBlock], *, source_ordinals: Mapping[str, str] | None = None
    ) -> None:
        self.blocks = blocks
        self.by_id = {block.block_id: block for block in blocks}
        self.source_ordinals = source_ordinals or {}
        self._ordinal_positions = {
            self.source_ordinals[block.block_id]: position
            for position, block in enumerate(blocks)
            if block.block_id in self.source_ordinals
        }

    @property
    def supports_source_ranges(self) -> bool:
        return bool(self.blocks) and len(self._ordinal_positions) == len(self.blocks)

    def _block_payload(self, block: DocumentBlock) -> dict[str, object]:
        payload: dict[str, object] = {
            "block_id": block.block_id,
            "page": block.page,
            "section_path": block.section_path,
            "text": block.text,
        }
        if ordinal := self.source_ordinals.get(block.block_id):
            payload.update(source_ordinal=ordinal, paragraph_number=block.paragraph_number)
        return payload

    def search_paper(self, query: str, limit: int = 8) -> list[dict[str, object]]:
        return [
            {**self._block_payload(item.block), "score": round(item.score, 4)}
            for item in search_blocks(self.blocks, query, limit=min(max(limit, 1), 12))
        ]

    def read_blocks(
        self,
        block_ids: list[str] | None = None,
        *,
        start_source: str | None = None,
        end_source: str | None = None,
    ) -> list[dict[str, object]] | dict[str, object]:
        if block_ids is None:
            if start_source is None or end_source is None:
                raise ValueError("provide block_ids or both start_source and end_source")
            return self._read_source_range(start_source, end_source)
        if start_source is not None or end_source is not None:
            raise ValueError("block_ids cannot be combined with a source range")
        if len(block_ids) > 12:
            raise ValueError("at most 12 blocks can be read at once")
        return [
            self._block_payload(block)
            for block_id in block_ids
            if (block := self.by_id.get(block_id)) is not None
        ]

    def source_windows(self) -> list[dict[str, object]]:
        """Locate consecutive tool-sized windows without duplicating source text."""
        if not self.supports_source_ranges:
            return []
        windows: list[dict[str, object]] = []
        start = 0
        while start < len(self.blocks):
            end = self._range_end(start, len(self.blocks))
            first, last = self.blocks[start], self.blocks[end - 1]
            window: dict[str, object] = {
                "start_source": self.source_ordinals[first.block_id],
                "end_source": self.source_ordinals[last.block_id],
            }
            if first.paragraph_number is not None and last.paragraph_number is not None:
                window.update(
                    first_paragraph_number=first.paragraph_number,
                    last_paragraph_number=last.paragraph_number,
                )
            else:
                window.update(first_page=first.page, last_page=last.page)
            windows.append(window)
            start = end
        return windows

    def _read_source_range(self, start_source: str, end_source: str) -> dict[str, object]:
        start = self._ordinal_positions.get(start_source)
        last = self._ordinal_positions.get(end_source)
        if not self.supports_source_ranges or start is None or last is None or start > last:
            raise ValueError("source range endpoints must be visible source ordinals in order")
        end = self._range_end(start, last + 1)
        return {
            "blocks": [self._block_payload(block) for block in self.blocks[start:end]],
            "next_source_ordinal": (
                self.source_ordinals[self.blocks[end].block_id] if end <= last else None
            ),
        }

    def _range_end(self, start: int, stop: int) -> int:
        text_size = 0
        for index in range(start, min(stop, start + _MAX_RANGE_BLOCKS)):
            text_size += len(self.blocks[index].text)
            if text_size > _MAX_RANGE_TEXT and index > start:
                return index
        return min(stop, start + _MAX_RANGE_BLOCKS)


def register_paper_tools(registry: object, tools: PaperReaderTools) -> None:
    from paper_reviewer.tools.registry import ToolRegistry

    if not isinstance(registry, ToolRegistry):
        raise TypeError("registry must be a ToolRegistry")
    registry.register(
        name="search_paper",
        description="Search the paper for blocks relevant to a query.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 12},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        handler=tools.search_paper,
    )
    properties = {
        "block_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
    }
    parameters: dict[str, object] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    description = "Read paper blocks by stable block id."
    if tools.supports_source_ranges:
        properties.update(start_source={"type": "string"}, end_source={"type": "string"})
        description += (
            " Alternatively, pass start_source and end_source as visible source_ordinal strings "
            "to read an inclusive range in paper order. The result contains blocks and "
            "next_source_ordinal (null when the requested range is complete)."
        )
    else:
        parameters["required"] = ["block_ids"]
    registry.register(
        name="read_blocks",
        description=description,
        parameters=parameters,
        handler=tools.read_blocks,
    )
