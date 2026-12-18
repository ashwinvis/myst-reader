"""Reader that processes MyST Markdown and returns HTML5."""

from __future__ import annotations

import math
import os
import re
import warnings
from copy import deepcopy
from enum import Enum
from io import StringIO
from pathlib import Path
from typing import Any, Iterable

import docutils
from bs4 import BeautifulSoup, element
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from mwc.counter import count_words_in_markdown
from myst_parser.config.main import MdParserConfig, TopmatterReadError, read_topmatter
from myst_parser.parsers.mdit import create_md_parser

from pelican import signals
from pelican.readers import BaseReader
from pelican.utils import pelican_open

from ._docutils_renderer import Parser as DocutilsParser
from ._docutils_renderer import docutils_renderer
from ._mdit_renderer import mdit_init, mdit_renderer
from ._sphinx_renderer import sphinx_renderer
from .exceptions import MystReaderContentError

DEFAULT_READING_SPEED = 200  # Words per minute

ENCODED_LINKS_TO_RAW_LINKS_MAP = {
    "%7Bstatic%7D": "{static}",
    "%7Battach%7D": "{attach}",
    "%7Bfilename%7D": "{filename}",
}

# Markdown variants supported in default files
# Update as MyST adds or removes support for formats
VALID_BIB_EXTENSIONS = ["bibtex", "bib"]
FILE_EXTENSIONS = [
    "md",
    "mkd",
    "mkdn",
    "mdwn",
    "mdown",
    "markdown",
    "Rmd",
    "myst",
]

# Default MyST settings common to all parsers.
DEFAULT_MYST_SETTINGS = {
    # Set the default list of warnings to suppress. List available at:
    # https://myst-parser.readthedocs.io/en/latest/configuration.html#build-warnings
    "myst_suppress_warnings": [
        # Ignore the "Document headings start at H2, not H1 [myst.header]" warning,
        # since Pelican will use the title field in the front-matter as the H1 header
        # of the page.
        "myst.header",
    ],
}

# Fallbacks for Pelican's heading metadata settings, which only exist in Pelican's
# default settings since 4.12. Values mirror Pelican's defaults.
DEFAULT_HEADING_METADATA_MAP = {
    1: "title",
    2: "subtitle",
    3: "summary",
}
DEFAULT_HEADING_METADATA_PATTERNS = {
    "author": r"^###\s+Author[:\s]+(.+)$",
    "date": r"^###\s+Date[:\s]+(.+)$",
    "title": r"^#\s+(.+)$",
    "subtitle": r"^##\s+(.+)$",
    "summary": r"^###\s+(.+)$",
}

# List of implemented renderers.
# TODO: refactor Renderer management with classes to make code more readable and avoid
# passing this enum as parameters everywhere. This should remove lots of duplicate code
# and make the addition of new rendered easier.
RENDERER = Enum("Renderer", ["DOCUTILS", "SPHINX", "MDIT"])

# Default Docutils settings.
# These are the same default as the one hard-coded in Pelican:
# https://github.com/getpelican/pelican/blob/1f6b344/pelican/readers.py#L255-L262
DEFAULT_DOCUTILS_SETTINGS = {
    "initial_header_level": "2",
    "syntax_highlight": "short",
    "input_encoding": "utf-8",
    "halt_level": 2,
    "traceback": True,
    "warning_stream": StringIO(),
    "embed_stylesheet": False,
    # Default set of MyST extensions.
    "myst_enable_extensions": set(),
} | DEFAULT_MYST_SETTINGS

DEFAULT_MDIT_SETTINGS = {
    # Default set of MyST extensions.
    "enable_extensions": {"colon_fence", "deflist", "fieldlist"},
} | {k.removeprefix("myst_"): v for k, v in DEFAULT_MYST_SETTINGS.items()}

# Default Sphinx settings.
# These are going to be transformed into a Sphinx conf.py file.
DEFAULT_SPHINX_SETTINGS = {
    # Dummy settings required by Sphinx. They have no influence on the produced output.
    "project": "myst2html",
    "author": "pelican-myst-reader",
    # Default set of Sphinx extensions.
    "extensions": {
        "myst_parser",
        "sphinx.ext.mathjax",
        "sphinx.ext.autosectionlabel",
    },
    "bibtex_bibfiles": [],
    # Forces all links to be external
    "myst_all_links_external": True,
    # Default set of MyST extensions.
    "myst_enable_extensions": {
        "colon_fence",
        "deflist",
    },
} | DEFAULT_MYST_SETTINGS


class MySTReader(BaseReader):
    """Convert files written in MyST Markdown to HTML 5."""

    enabled = True
    file_extensions = FILE_EXTENSIONS

    def __init__(self, *args, **kwargs):
        """Fetch settings from ``pelicanconf.py`` and initialize parsers."""
        super().__init__(*args, **kwargs)

        # Merge user-defined settings with defaults.
        self.docutils_settings = deepcopy(
            DEFAULT_DOCUTILS_SETTINGS
        ) | self.settings.get("MYST_DOCUTILS_SETTINGS", dict())

        self.mdit_settings = deepcopy(DEFAULT_MDIT_SETTINGS) | self.settings.get(
            "MYST_MDIT_SETTINGS", dict()
        )
        self.sphinx_settings = deepcopy(DEFAULT_SPHINX_SETTINGS) | self.settings.get(
            "MYST_SPHINX_SETTINGS", dict()
        )

        # Add user-activated MyST extensions to the defaults.
        myst_extensions = self.settings.get("MYST_EXTENSIONS", set())
        if myst_extensions:
            warnings.warn(
                "MYST_EXTENSIONS will soon be deprecated. Use "
                "MYST_DOCUTILS_SETTINGS['myst_enable_extensions'] and "
                "MYST_MDIT_SETTINGS['enable_extensions'] and "
                "MYST_SPHINX_SETTINGS['myst_enable_extensions'] instead.",
                FutureWarning,
                stacklevel=2,
            )
            self.docutils_settings["myst_enable_extensions"].update(myst_extensions)
            self.mdit_settings["enable_extensions"].update(myst_extensions)
            self.sphinx_settings["myst_enable_extensions"].update(myst_extensions)

        # Parse and validate MyST settings.
        docutils_myst_conf, normalized_setting = self._validate_myst_settings(
            self.docutils_settings
        )
        # Reintegrate normalized settings to the renderer settings.
        self.docutils_settings |= normalized_setting

        # We don't modify the dictionary here, since markdown-it-py is configured only
        # through MdParserConfig.
        if exts := self.mdit_settings.pop("myst_enable_extensions", False):
            warnings.warn(
                "Found MYST_MDIT_SETTINGS['myst_enable_extensions']. "
                "It should be MYST_MDIT_SETTINGS['enable_extensions'] instead. "
                "This could be an error in the future. Correcting it for now...",
                FutureWarning,
                stacklevel=2,
            )
            self.mdit_settings["enable_extensions"].update(exts)

        mdit_myst_conf = MdParserConfig(**self.mdit_settings)

        # Parse and validate MyST settings.
        sphinx_myst_conf, normalized_setting = self._validate_myst_settings(
            self.sphinx_settings
        )
        # Reintegrate normalized settings to the renderer settings.
        self.sphinx_settings |= normalized_setting

        # Create a MyST parser for each renderer with its own config.
        self.docutils_myst_parser = create_md_parser(docutils_myst_conf, RendererHTML)
        self.mdit_myst_parser = mdit_init(mdit_myst_conf)
        self.sphinx_myst_parser = create_md_parser(sphinx_myst_conf, RendererHTML)

        # Create a Docutils parser once to not have to re-create it for each file.
        self.force_docutils = self.settings.get("MYST_FORCE_DOCUTILS", False)
        self.force_mdit = self.settings.get("MYST_FORCE_MDIT", False)
        self.force_sphinx = self.settings.get("MYST_FORCE_SPHINX", False)

        # Save the creation of a parser if Sphinx is forced.
        if not self.force_sphinx:
            DocutilsParser.override_settings_spec(docutils_myst_conf)
            self.docutils_parser = DocutilsParser()

    def _validate_myst_settings(
        self, settings: dict[str, Any]
    ) -> tuple[MdParserConfig, dict[str, Any]]:
        """Parse, validate and normalize MyST settings.

        Returns a MyST parser configuration object and a dictionary of normalized MyST
        settings to be re-integrated to renderer settings.
        """
        # Extract MyST settings from the settings.
        myst_settings = {
            param_id.split("myst_", 1)[1]: param_value
            for param_id, param_value in settings.items()
            if param_id.startswith("myst_")
        }

        myst_config = MdParserConfig(**myst_settings)

        normalized_setting = {
            f"myst_{p_id}": p_value for p_id, p_value in myst_config.as_dict().items()
        }

        return myst_config, normalized_setting

    def read(self, source_path: str) -> tuple[str, dict[str, Any]]:
        """Parse MyST Markdown and return HTML5 markup and metadata."""
        # Get the user-defined path to the MyST executable or fall back to default
        # Open Markdown file and read content
        content = ""
        with pelican_open(source_path) as file_content:
            content = file_content

        if not content:
            raise MystReaderContentError("Could not find metadata. File is empty.")

        # Extract metadata from leading headings (Pelican's HEADING_METADATA) and
        # remove these headings from the content to avoid duplicating them.
        heading_metadata = {}
        if self.settings.get("HEADING_METADATA", False):
            heading_metadata, content = self._extract_heading_metadata(content)

        # Retrieve HTML content and the renderer used.
        output, renderer = self._create_html(source_path, content)

        # Retrieve metadata with the same configuration as the renderer.
        metadata = self._extract_metadata(content, renderer, heading_metadata)

        return output, metadata

    def _heading_metadata_field(self, level: int, text: str) -> tuple[str, str] | None:
        """Return the metadata field and value a heading maps to, if any.

        Follows Pelican's rules: custom ``HEADING_METADATA_PATTERNS`` are tried
        first against the heading normalised to its ATX form (``## text``), then
        ``HEADING_METADATA_MAP`` is consulted.
        """
        patterns = self.settings.get(
            "HEADING_METADATA_PATTERNS", DEFAULT_HEADING_METADATA_PATTERNS
        )
        heading_map = self.settings.get(
            "HEADING_METADATA_MAP", DEFAULT_HEADING_METADATA_MAP
        )

        line = f"{'#' * level} {text}"
        for field_name, pattern in (patterns or {}).items():
            if match := re.match(pattern, line):
                return field_name, match.group(1).strip()

        if field_name := (heading_map or {}).get(level):
            return field_name, text

        return None

    def _strip_leading_headings(
        self, content: str, found: dict[str, str]
    ) -> tuple[str, bool]:
        """Move leading headings of ``content`` into ``found``.

        Only the uninterrupted run of top-level headings at the very start of the
        document, or immediately after its front-matter, is considered, so that
        section headings in the body are never mistaken for metadata. The run
        stops at the first heading which does not map to a metadata field or
        which maps to a field already found.

        Returns the new content and whether anything was removed.
        """
        tokens = self._run_myst_to_tokens(content, self._tokenizer_renderer())
        # Only block tokens at the top level, opening tags or self-contained ones.
        blocks = [
            (i, tok)
            for i, tok in enumerate(tokens)
            if tok.level == 0 and tok.nesting >= 0
        ]
        if blocks and blocks[0][1].type == "front_matter":
            blocks = blocks[1:]

        lines_to_remove = set()
        for i, tok in blocks:
            if tok.type != "heading_open" or not tok.map:
                break
            level = int(tok.tag[1:])
            text = tokens[i + 1].content.strip()
            mapped = self._heading_metadata_field(level, text)
            if mapped is None or mapped[0] in found:
                break
            field_name, value = mapped
            found[field_name] = value
            lines_to_remove.update(range(*tok.map))

        if not lines_to_remove:
            return content, False

        lines = content.split("\n")
        content = "\n".join(
            line for num, line in enumerate(lines) if num not in lines_to_remove
        )
        return content, True

    def _extract_heading_metadata(self, content: str) -> tuple[dict[str, str], str]:
        """Extract metadata from leading headings, as Pelican's ``HEADING_METADATA``.

        Two layouts are supported:

        - headings placed first, followed by the YAML front-matter, in the manner
          of reStructuredText's title followed by the docinfo field list::

              # Title

              ---
              date: 2025-01-01
              ---

        - the YAML front-matter, followed by headings, as Pelican documents for
          its own Markdown reader.

        Only one of these places is used: in the former layout, headings after
        the front-matter are ordinary section headings of the body.

        Returns the metadata found and the content without these headings.
        """
        found: dict[str, str] = {}

        content, removed = self._strip_leading_headings(content, found)
        if removed:
            # If the headings preceded the front-matter, it has to become the start
            # of the document again to be recognised as such.
            content = content.lstrip("\n")

        return found, content

    def _tokenizer_renderer(self) -> RENDERER:
        """Return the renderer whose MyST configuration is used for tokenizing."""
        if self.force_mdit:
            return RENDERER.MDIT
        if self.force_sphinx:
            return RENDERER.SPHINX
        return RENDERER.DOCUTILS

    def _create_html(self, source_path: str, content: str) -> tuple[str, RENDERER]:
        """Create HTML5 content."""

        # Find and add bibliography if citations are specified
        if "{cite" in content:
            bib_files = self._find_bibs(source_path)
        else:
            bib_files = ()

        stem = Path(source_path).stem
        output, renderer = self._run_myst_to_html(
            content, bib_files=bib_files, tempdir_suffix=stem
        )

        # Replace all occurrences of %7Bstatic%7D to {static},
        # %7Battach%7D to {attach} and %7Bfilename%7D to {filename}
        # so that static links are resolvable by pelican
        for encoded_str, raw_str in ENCODED_LINKS_TO_RAW_LINKS_MAP.items():
            output = output.replace(encoded_str, raw_str)

        return output, renderer

    def _calculate_reading_time(self, content: str) -> str:
        """Calculate time taken to read content."""
        reading_speed = self.settings.get("READING_SPEED", DEFAULT_READING_SPEED)
        wordcount = count_words_in_markdown(content)

        time_unit = "minutes"
        try:
            reading_time = math.ceil(float(wordcount) / float(reading_speed))
            if reading_time == 1:
                time_unit = "minute"
            reading_time = "{} {}".format(str(reading_time), time_unit)
        except ValueError as words_per_minute_nan:
            raise ValueError(
                "READING_SPEED setting must be a number."
            ) from words_per_minute_nan

        return reading_time

    def _process_metadata(self, myst_metadata: dict[str, Any]) -> dict[str, Any]:
        """Process MyST metadata and add it to Pelican."""
        formatted_fields = self.settings["FORMATTED_FIELDS"]

        # Cycle through the metadata and process them
        metadata = {}

        for key, value in myst_metadata.items():
            key = key.lower()
            if value and isinstance(value, str):
                value = value.strip().strip('"')

            # Process the metadata
            metadata[key] = p_value = self.process_metadata(key, value)

            if key in formatted_fields and isinstance(p_value, str):
                # Convert metadata values in markdown, if any: for example summary
                metadata[key], _ = self._run_myst_to_html(p_value)

        return metadata

    @staticmethod
    def _extract_contents(html_output: str) -> str:
        """Extracts contents inside a <main> ... </main> tag"""
        soup = BeautifulSoup(html_output, "html.parser")
        main = soup.find("main")
        # Contents inside the main tag
        return " ".join(
            str(tag) for tag in main.children if isinstance(tag, element.Tag)
        )

    def _extract_metadata(
        self,
        content: str,
        renderer: RENDERER,
        heading_metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Extract metadata from MyST markdown content

        Metadata from the front-matter takes precedence over ``heading_metadata``.
        """
        if not content and not heading_metadata:
            raise MystReaderContentError("Could not find metadata. File is empty.")

        try:
            myst_metadata = read_topmatter(content)
        except TopmatterReadError as err:
            raise MystReaderContentError(
                "Could not find front-matter metadata or invalid formatting."
            ) from err
        else:
            if myst_metadata is None:
                if not heading_metadata:
                    raise MystReaderContentError("Invalid front-matter metadata.")
                myst_metadata = {}

        for key in ["date", "modified", "Date", "Modified"]:
            try:
                myst_metadata[key] = myst_metadata[key].strftime("%Y-%m-%d")
            except (AttributeError, KeyError):
                pass

        # Parse MyST metadata and add it to Pelican
        metadata = self._process_metadata(myst_metadata)
        if heading_metadata:
            metadata = self._process_metadata(heading_metadata) | metadata

        # FIXME:
        #  if table_of_contents:
        #      # Create table of contents and add to metadata
        #      metadata["toc"] = self.process_metadata("toc", toc)
        #
        if self.settings.get("CALCULATE_READING_TIME", []):
            # Calculate reading time and add to metadata
            metadata["reading_time"] = self.process_metadata(
                "reading_time", self._calculate_reading_time(content)
            )
        return metadata

    def _run_myst_to_tokens(self, content: str, renderer: RENDERER) -> list[Token]:
        """Execute the MyST parser and generate the syntax tree / tokens"""
        match renderer:
            case RENDERER.SPHINX:
                myst_parser = self.sphinx_myst_parser
            case RENDERER.DOCUTILS:
                myst_parser = self.docutils_myst_parser
            case _:
                myst_parser = self.mdit_myst_parser

        return myst_parser.parse(content)

    def _run_myst_to_html(
        self,
        content: str,
        bib_files: Iterable[str | Path] | None = None,
        tempdir_suffix: str | None = None,
    ) -> tuple(str, RENDERER):
        """Select the right MyST renderer for each file and return output.

        The Sphinx renderer is automatically used if:

        - any math extension is enabled, or
        - BibTeX files are found, or
        - user's settings force the use of Sphinx.
        """

        def call_docutils_renderer() -> str:
            try:
                return docutils_renderer(
                    content,
                    conf=self.docutils_settings,
                    parser=self.docutils_parser,
                )
            except docutils.utils.SystemMessage as err:
                raise MystReaderContentError(
                    f"Malformed content or front-matter metadata:\n{err}"
                ) from err

        def call_mdit_renderer():
            return mdit_renderer(content, parser=self.mdit_myst_parser)

        def call_sphinx_renderer() -> str:
            return sphinx_renderer(
                content,
                conf=self.sphinx_settings,
                bib_files=bib_files,
                tempdir_suffix=tempdir_suffix,
            )

        if self.force_docutils:
            return call_docutils_renderer(), RENDERER.DOCUTILS
        elif self.force_mdit:
            return call_mdit_renderer(), RENDERER.MDIT
        elif self.force_sphinx:
            return call_sphinx_renderer(), RENDERER.SPHINX
        elif bib_files:
            return call_sphinx_renderer(), RENDERER.SPHINX
        elif self.mdit_settings["enable_extensions"].intersection(
            ("dollarmath", "amsmath")
        ) or any(
            syntax in content for syntax in ("{filename}", "{static}", "{attach}")
        ):
            return call_sphinx_renderer(), RENDERER.SPHINX
        else:
            return call_docutils_renderer(), RENDERER.DOCUTILS

    @staticmethod
    def _find_bibs(source_path: str) -> list[str]:
        """Find bibliographies recursively in the sourcepath given."""
        bib_files = []
        filename = os.path.splitext(os.path.basename(source_path))[0]
        directory_path = os.path.dirname(os.path.abspath(source_path))
        for root, _, files in os.walk(directory_path):
            for extension in VALID_BIB_EXTENSIONS:
                bib_name = ".".join([filename, extension])
                if bib_name in files:
                    bib_files.append(os.path.join(root, bib_name))
        return bib_files


def add_reader(readers):
    """Add the MySTReader as the reader for all MyST Markdown files."""
    for ext in MySTReader.file_extensions:
        readers.reader_classes[ext] = MySTReader


def register():
    """Register the MySTReader."""
    signals.readers_init.connect(add_reader)
