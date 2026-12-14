"""Generate demo scenario data and start the Monetra dashboard."""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app import create_app
from data.generate import write_dataset


def main() -> None:
    """Generate the bundled data and launch the development server."""
    write_dataset()
    app = create_app()
    app.run(debug=app.config["DEBUG"], port=app.config["PORT"])


if __name__ == "__main__":
    main()
