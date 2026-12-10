from pathlib import Path


def test_authored_code_files_fit_within_750_lines():
    root = Path(__file__).resolve().parents[2]
    extensions = {".py", ".js", ".css", ".html", ".mako", ".sql", ".sh", ".ps1", ".ts", ".tsx"}
    paths = list(root.iterdir())
    for directory in ("social", "tests", "migrations", "scripts", "deploy"):
        paths.extend((root / directory).rglob("*"))
    oversized = []
    for path in paths:
        if path.suffix not in extensions and path.name not in {"Caddyfile", "Dockerfile"}:
            continue
        if path.is_file():
            lines = len(path.read_bytes().splitlines())
            if lines > 750:
                oversized.append(f"{path.relative_to(root)} ({lines} lines)")
    assert not oversized, "Split files by feature or task:\n" + "\n".join(sorted(oversized))
