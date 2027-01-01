import logging
from collections.abc import Iterator

import pypdf

# It logs an error for each font that it can't fully decode, even if the text
# is complete.
logging.getLogger("pypdf").setLevel(logging.CRITICAL)


def page_texts(filepath: str) -> Iterator[str]:
    """Yields the text of each page, one line per line of the layout."""
    for page in pypdf.PdfReader(filepath).pages:
        yield page.extract_text()
