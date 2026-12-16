"""Diagnostika (16. 12.): vypíše zmenšené obrázky do logu jako base64 (aby šly prohlédnout i bez přístupu k Drivu).
python diag_dump.py obr1.jpg obr2.jpg …"""
import base64
import os
import io
import sys

from PIL import Image

for path in sys.argv[1:]:
    try:
        im = Image.open(path).convert("RGB")
    except Exception as ex:
        print("DUMP-ERR", path, ex)
        continue
    m = int(os.getenv('DUMP_MAX', '640'))
    im.thumbnail((m, m))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=70)
    data = base64.b64encode(buf.getvalue()).decode()
    print(f"DUMP-BEGIN {path.split('/')[-1]}")
    for i in range(0, len(data), 4000):
        print("DUMP " + data[i:i + 4000])
    print("DUMP-END")
