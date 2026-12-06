import ast
from pathlib import Path
from tempfile import TemporaryDirectory

source = Path(__file__).parent / "app" / "main.py"
tree = ast.parse(source.read_text(encoding="utf-8-sig"))

functions = {
    node.name: node
    for node in tree.body
    if isinstance(node, ast.FunctionDef)
}

names = ("ass_time", "ass_escape", "make_karaoke_ass")
module = ast.Module(
    body=[functions[name] for name in names],
    type_ignores=[],
)

namespace = {"Path": Path}
exec(compile(module, str(source), "exec"), namespace)

transcript = {
    "words": [
        {"start": 0.5, "end": 0.9, "word": "Hello"},
        {"start": 1.0, "end": 1.4, "word": "world"},
        {"start": 1.5, "end": 1.9, "word": "today"},
    ]
}

with TemporaryDirectory() as folder:
    for style in (
        "Karaoke",
        "Viral Shorts",
        "Creator Style",
        "Minimal Style",
    ):
        path = Path(folder) / "test.ass"

        success = namespace["make_karaoke_ass"](
            transcript, 0, 3, path,
            caption_style=style,
        )

        content = path.read_text(encoding="utf-8-sig")
        assert success
        assert "Dialogue:" in content
        assert "Hello" in content

        print(f"PASS: {style}")

print("All caption tests passed!")