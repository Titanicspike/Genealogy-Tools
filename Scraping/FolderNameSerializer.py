import re
import unicodedata

def SerializeFolderName(text: str) -> str:
    """
    Convert any string into a human-readable, Windows-safe folder name.
    Replaces symbols with meaningful words where possible.
    """

    # Normalize unicode (é -> e, etc.)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))

    # Symbol replacements (human readable)
    replacements = {
        "&": " and ",
        "@": " at ",
        "%": " percent ",
        "$": " dollar ",
        "#": " number ",
        "+": " plus ",
        "=": " equals ",
        "<": " less than ",
        ">": " greater than ",
        "*": " star ",
        "/": " or ",
        "\\": " or ",
        "|": " pipe ",
        ":": " - ",
        '"': "",
        "?": "",
        "!": "",
    }

    for k, v in replacements.items():
        text = text.replace(k, v)

    # Remove any remaining invalid Windows filename characters
    text = re.sub(r'[<>:"/\\|?*]', " ", text)

    # Collapse whitespace
    text = re.sub(r"\s+", " ", text).strip()

    # Remove trailing dots or spaces (Windows rule)
    text = text.rstrip(" .")

    # Avoid Windows reserved names
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if text.upper() in reserved:
        text = f"{text} folder"

    return LimitFolderName(text or "folder")


# Longest folder name. Windows allows 255 UTF-16 units in one name; this leaves
# room to spare and is longer than any folder saved before the limit existed,
# so those keep their names.
FOLDER_NAME_MAX = 200
# A short tag at the end of a name, such as [00102972004] or (film 123456),
# which tells books with the same title apart. It survives the cut.
_END_TAG = re.compile(r" (\[[^\[\]]{1,60}\]|\([^()]{1,60}\))$")


def _units(text: str) -> int:
    """Length as Windows counts it: characters outside the BMP take two."""
    return len(text.encode("utf-16-le")) // 2


def LimitFolderName(name: str, limit: int = FOLDER_NAME_MAX) -> str:
    """name, or if it is too long, its start cut short with … before its end tag."""
    if _units(name) <= limit:
        return name
    tag = _END_TAG.search(name)
    head, tail = (name[:tag.start()], tag.group(0)) if tag else (name, "")
    room = limit - _units(tail) - 1
    head = head[:room]
    while _units(head) > room:
        head = head[:-1]
    return head.rstrip(" .") + "…" + tail