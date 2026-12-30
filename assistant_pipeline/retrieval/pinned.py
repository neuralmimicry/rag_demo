"""Evidence that a managed index always puts first in its query results."""

from __future__ import annotations

from typing import Any, List, Sequence

from assistant_pipeline.retrieval.match_utils import match_chunk_id, match_metadata

PINNED_METADATA_KEY = "evidence_pinned"


def pin_matches(index: Any, matches: Sequence[Any], *, top_k: int) -> List[Any]:
    """Return ``matches`` with the index's pinned chunks first.

    A pinned chunk is returned for every query, whatever the other chunks
    score, and never costs more than its own places in ``top_k``. An index
    without pinned chunks returns its matches unchanged.
    """

    ranked = list(matches or [])
    chunks = [
        chunk
        for chunk in list(getattr(index, "chunks", None) or [])
        if match_metadata(chunk).get(PINNED_METADATA_KEY) is True
    ]
    if not chunks:
        return ranked
    from refiner.ai.rag_engine import RagMatch

    found = {match_chunk_id(match): match for match in ranked}
    pinned = [
        found.get(chunk.chunk_id)
        or RagMatch(
            chunk_id=chunk.chunk_id,
            source=chunk.source,
            score=0.0,
            text=chunk.text,
            metadata=dict(chunk.metadata),
            citation=chunk.citation,
        )
        for chunk in chunks
    ]
    pinned_ids = {match_chunk_id(match) for match in pinned}
    rest = [match for match in ranked if match_chunk_id(match) not in pinned_ids]
    return (pinned + rest)[: max(1, int(top_k), len(pinned))]
