"""Tests for metadata extraction from headings (Pelican's HEADING_METADATA)."""

import pytest

from pelican.plugins.myst_reader import MySTReader
from pelican.plugins.myst_reader.exceptions import MystReaderContentError
from pelican.tests.support import get_settings

FRONT_MATTER = """\
---
author: "My Author"
date: "2020-10-16"
---
"""

BODY = """\
This is some valid content.

## A section

Section content.
"""


def _read(tmp_path, text, **settings):
    path = tmp_path / "post.md"
    path.write_text(text, encoding="utf-8")
    reader = MySTReader(get_settings(**settings))
    return reader.read(str(path))


def _expected_body(tmp_path):
    """Body rendered from a file with the title in the front-matter."""
    output, _ = _read(
        tmp_path, FRONT_MATTER.replace("---\n", '---\ntitle: "T"\n', 1) + BODY
    )
    return output


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"{FRONT_MATTER}\n# The Title\n\n{BODY}", id="after-front-matter"),
        pytest.param(
            f"# The Title\n\n{FRONT_MATTER}\n{BODY}", id="before-front-matter"
        ),
        pytest.param(f"# The Title\n{FRONT_MATTER}{BODY}", id="before-no-blank-line"),
        pytest.param(
            f"The Title\n=========\n\n{FRONT_MATTER}\n{BODY}", id="setext-before"
        ),
    ],
)
def test_title_from_heading(tmp_path, text):
    output, metadata = _read(tmp_path, text, HEADING_METADATA=True)

    assert metadata["title"] == "The Title"
    assert metadata["author"].name == "My Author"
    assert "The Title" not in output
    # Section headings in the body are kept and not turned into metadata.
    assert "A section" in output
    assert "subtitle" not in metadata
    assert output == _expected_body(tmp_path)


def test_disabled_by_default(tmp_path):
    output, metadata = _read(tmp_path, f"{FRONT_MATTER}\n# The Title\n\n{BODY}")

    assert "title" not in metadata
    assert "The Title" in output


def test_front_matter_takes_precedence(tmp_path):
    text = FRONT_MATTER.replace("---\n", '---\ntitle: "Front"\n', 1)
    output, metadata = _read(
        tmp_path, f"{text}\n# Heading\n\n{BODY}", HEADING_METADATA=True
    )

    assert metadata["title"] == "Front"
    # As in Pelican, the heading is removed anyway to avoid duplication.
    assert "Heading" not in output


def test_leading_headings_map(tmp_path):
    text = f"{FRONT_MATTER}\n# The Title\n\n## The Subtitle\n\n{BODY}"
    output, metadata = _read(tmp_path, text, HEADING_METADATA=True)

    assert metadata["title"] == "The Title"
    assert metadata["subtitle"] == "The Subtitle"
    assert "The Subtitle" not in output
    assert "A section" in output


def test_section_after_front_matter_kept(tmp_path):
    """With the title before the front-matter, the body starts with a section."""
    text = f"# The Title\n\n{FRONT_MATTER}\n## First section\n\n{BODY}"
    output, metadata = _read(tmp_path, text, HEADING_METADATA=True)

    assert metadata["title"] == "The Title"
    assert "subtitle" not in metadata
    assert "First section" in output


def test_custom_map(tmp_path):
    text = f"{FRONT_MATTER}\n# The Title\n\n## Not a subtitle\n\n{BODY}"
    output, metadata = _read(
        tmp_path,
        text,
        HEADING_METADATA=True,
        HEADING_METADATA_MAP={1: "title"},
        HEADING_METADATA_PATTERNS={},
    )

    assert metadata["title"] == "The Title"
    assert "subtitle" not in metadata
    assert "Not a subtitle" in output


def test_custom_pattern(tmp_path):
    text = f"{FRONT_MATTER}\n# The Title\n\n### Author: Somebody Else\n\n{BODY}"
    _, metadata = _read(tmp_path, text, HEADING_METADATA=True)

    assert metadata["title"] == "The Title"
    # The front-matter author wins over the one from the heading.
    assert metadata["author"].name == "My Author"


def test_heading_inside_code_block_ignored(tmp_path):
    text = f"{FRONT_MATTER}\n```\n# not a title\n```\n"
    output, metadata = _read(tmp_path, text, HEADING_METADATA=True)

    assert "title" not in metadata
    assert "# not a title" in output


def test_no_front_matter(tmp_path):
    _, metadata = _read(
        tmp_path, "# Only a Title\n\nSome content.\n", HEADING_METADATA=True
    )

    assert metadata == {"title": "Only a Title"}


def test_no_front_matter_no_heading(tmp_path):
    with pytest.raises(MystReaderContentError, match="Invalid front-matter metadata."):
        _read(tmp_path, "Some content.\n", HEADING_METADATA=True)
