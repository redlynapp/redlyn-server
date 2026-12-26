# Redlyn web fonts

Unmodified, published **Latin WOFF2** subsets from Google Fonts, downloaded 2026-10-29.
Instrument Sans and Saira are variable fonts (400–700); Saira Condensed is weight 600.
All three use SIL Open Font License 1.1; the original notices and licenses are beside them.
Other characters use the system fallback. No font service is contacted by a Redlyn page.

`sources.json` records the exact source URLs and SHA-256 checksums. To reproduce the files,
run this from this folder with Python 3 (no extra packages):

```python
import hashlib
import json
from pathlib import Path
from urllib.request import urlopen

for filename, source in json.loads(Path("sources.json").read_text()).items():
    data = urlopen(source["url"], timeout=30).read()
    assert hashlib.sha256(data).hexdigest() == source["sha256"], filename
    Path(filename).write_bytes(data)
```

The published subset avoids adding a font build dependency. The Google Fonts CSS request was
`https://fonts.googleapis.com/css2?family=Instrument+Sans:wght@400..700&family=Saira:wght@400..700&family=Saira+Condensed:wght@600&display=swap`,
using a Chrome 130 user agent. Only the `/* latin */` blocks were selected; future CSS responses
can change, so use the recorded URLs and checksums to reproduce this version.
