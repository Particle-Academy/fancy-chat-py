"""Puts every input of `tests/variants.py` to a fancy-chat-php checkout and records its answers.

    python scripts/record_reference.py ../fancy-chat-php > tests/fixtures/php-reference.json

The inputs are not stored: they are made again in the test, in the same order.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from variants import questions  # noqa: E402

package = Path(sys.argv[1]).resolve()
version = json.loads((package / "conformance" / "chat-v1.json").read_text(encoding="utf-8"))["v"]
asked = json.dumps(questions()).encode()
answered = subprocess.run(
    ["php", str(ROOT / "scripts" / "reference.php"), str(package)], input=asked, stdout=subprocess.PIPE, check=True
)
commit = subprocess.run(["git", "-C", str(package), "rev-parse", "HEAD"], stdout=subprocess.PIPE, check=True, text=True)
answers = json.loads(answered.stdout)
sys.stdout.write(json.dumps({"contract": version, "commit": commit.stdout.strip(), **answers}, separators=(",", ":")))
sys.stdout.write("\n")
