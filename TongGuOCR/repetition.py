"""Spot a model that is stuck repeating itself while it is still generating.

Kept free of torch so it can be tested without the TongGuOCR environment.
"""

# Longest repeated unit looked for, and how many copies make a loop; the same
# limits ocr_cleanup.collapse_repetitions uses to clean up finished text.
MAX_UNIT = 300
MIN_COPIES = 4
# Tokens the repeats must cover. Much longer than ocr_cleanup's 40 characters:
# stopping also loses whatever would have followed, so a genuine short repeat
# (a table of identical headers, say) must be allowed to finish.
MIN_SPAN = 400
# How much of the end of the output is_looping needs to see.
WINDOW = MAX_UNIT * MIN_COPIES


def is_looping(tokens: list[int]) -> bool:
    """Whether tokens ends in one unit repeated back to back for a long stretch."""
    for unit in range(1, MAX_UNIT + 1):
        span = max(MIN_SPAN, unit * MIN_COPIES)
        if span > len(tokens):
            if unit * MIN_COPIES > len(tokens):
                return False
            continue
        tail = tokens[-span:]
        if tail[unit:] == tail[:-unit]:
            return True
    return False
