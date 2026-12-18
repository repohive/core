import json
from pathlib import Path

from .app import create_app
from .settings import ApiSettings


def main() -> None:
    root = next(p for p in (Path.cwd(), *Path.cwd().parents) if (p / "packages/contracts").is_dir())
    target = root / "packages/contracts/openapi.json"
    target.write_text(
        json.dumps(create_app(ApiSettings()).openapi(), sort_keys=True, indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
