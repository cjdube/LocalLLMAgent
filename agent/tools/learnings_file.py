"""Read a daily learnings review from the user's Obsidian vault.

ScribeJay writes one Markdown file per day into the vault's raw/ dir. Wren only
reads them back. Returns dicts (not print/exit).
"""

from pathlib import Path


from agent import config


DEFAULT_LEARNINGS_DIR = str(Path.home() / "Vaults" / "llm-wiki-learnings" / "raw")


def _learnings_dir() -> Path:
    return Path(config.getenv("LEARNINGS_DIR", DEFAULT_LEARNINGS_DIR)).expanduser()


def read_entry(prefix: str, day, directory: str | Path | None = None) -> dict:
    """The <prefix>-<day:%Y-%m-%d>.md entry for `day`, as {"content": ...}. A
    missing file is an error dict, not an exception: a task reading another
    task's output has to treat "it wrote nothing that day" as an ordinary
    outcome (tasks/blog_spotter.py reads the AI-chat log this way).

    The top of the dir is only where the file *starts*. ObsidianWikiAgent
    files everything it ingests out of raw/ into raw/<type>/ subdirs — in the real
    vault no .md remains at the root — so fall back to one level down. Without it a
    reader would look flat, find nothing, and degrade to silence forever."""
    directory = Path(directory).expanduser() if directory else _learnings_dir()
    filename = f"{prefix}-{day:%Y-%m-%d}.md"
    path = directory / filename
    if not path.is_file():
        filed = sorted(directory.glob(f"*/{filename}"))
        if not filed:
            return {"error": f"no entry for {filename} in {directory} or its subdirs"}
        path = filed[0]
    try:
        return {"content": path.read_text(encoding="utf-8")}
    except Exception as e:
        return {"error": str(e)}
