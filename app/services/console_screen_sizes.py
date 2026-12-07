"""Set the TV size of many consoles at once (Pricing > rate cards > linked consoles).

Rate cards that name a TV size can only link consoles with that exact size, and the
size used to be editable one console at a time in Console Management. This lets the
pricing screen fix sizes in place. Only hardware_specifications.screen_size_inches
changes; every other hardware field is left as it is.
"""

MAX_CONSOLES = 500


def parse_screen_sizes(payload):
    """{"sizes": {"12": 55, "13": null}} -> {12: 55, 13: None}. Raises ValueError with a readable reason."""
    if not isinstance(payload, dict) or not isinstance(payload.get("sizes"), dict) or not payload["sizes"]:
        raise ValueError('Send {"sizes": {console_id: inches or null}}.')
    if len(payload["sizes"]) > MAX_CONSOLES:
        raise ValueError(f"Update up to {MAX_CONSOLES} consoles at a time.")
    result = {}
    for raw_id, raw_size in payload["sizes"].items():
        text_id = str(raw_id).strip()
        if not text_id.isdigit() or int(text_id) < 1:
            raise ValueError("Console ids must be whole numbers.")
        if raw_size is None or (isinstance(raw_size, str) and raw_size.strip() == ""):
            size = None
        elif isinstance(raw_size, bool) or not str(raw_size).strip().isdigit() or not 1 <= int(str(raw_size).strip()) <= 1000:
            raise ValueError("TV screen size must be a whole number between 1 and 1000 inches.")
        else:
            size = int(str(raw_size).strip())
        result[int(text_id)] = size
    return result
