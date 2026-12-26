"""Bounded scans over live, sorted inboxes. A cursor never acknowledges work."""
from bisect import bisect_right


def page(rows, cursor, limit, *, key, byte_limit=None, weight=None):
    """Walk a finite cohort by stable key, not by a stride or a shrinking offset.

    New arrivals beyond the observed tail wait for the next sweep. A blocked
    head therefore gets another chance even if ingress outpaces this reader.
    Deleting an earlier record does not move the next record behind the cursor.
    """
    start, end = 0, len(rows)
    if cursor is not None:
        after, through = cursor
        start = bisect_right(rows, after, key=key)
        end = bisect_right(rows, through, key=key)
        if start == end:
            start, end = 0, len(rows)
    batch = rows[start:min(start + limit, end)]
    if byte_limit is not None:
        size = 0
        for index, row in enumerate(batch):
            size += weight(row)
            if index and size > byte_limit:
                batch = batch[:index]
                break
    more = batch and start + len(batch) < end
    return batch, (key(batch[-1]), key(rows[end - 1])) if more else None
