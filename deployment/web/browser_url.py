from pathlib import Path
import os, re
ws = Path(os.environ.get("DSH_WORKSPACE", "/home/agent/workspace"))
s = (ws / "services/chapter3-web-20261123/web.stdout").read_text()
m = re.search(r"dsh web: (http://127[.]0[.]0[.]1:3080/\S+)", s)
print(m.group(1) if m else "NOT_READY")
