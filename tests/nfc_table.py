"""Makes src/nfc.txt, the table of src/nfc.rs, from the Unicode 15.0 data of Python 3.12. Needs nothing else.

  python3 -I -B tests/nfc_table.py > src/nfc.txt
  python3 -I -B tests/nfc_table.py --check   compares it byte for byte, and also ZEROS in src/papers.rs

The data comes from the Unicode Character Database. Its license is in LICENSE-UNICODE.
"""
from pathlib import Path
import re
import sys
import textwrap
import unicodedata

if unicodedata.unidata_version != "15.0.0":
    sys.exit(f"nfc_table: needs Unicode 15.0.0, as in Python 3.12, not {unicodedata.unidata_version}")
maps, classes, zeros = [], [], []
for code in range(0x110000):
    if 0xD800 <= code < 0xE000 or 0xAC00 <= code < 0xD7A4:
        continue  # surrogates are no characters, and Hangul syllables are composed by arithmetic
    c = chr(code)
    parts = unicodedata.decomposition(c)
    if parts and not parts.startswith("<"):  # else only a compatibility decomposition, which NFC ignores
        parts = [int(x, 16) for x in parts.split()]
        never = len(parts) == 2 and unicodedata.normalize("NFC", c) != c
        maps.append(f"{code:X}=" + "+".join(f"{x:X}" for x in parts) + "!" * never)
    if combining := unicodedata.combining(c):
        if classes and classes[-1][1:] == [code - 1, combining]:
            classes[-1][1] = code
        else:
            classes.append([code, code, combining])
    if unicodedata.category(c) == "Nd" and unicodedata.digit(c) == 0:
        zeros.append(code)


def lines(items):
    return "\n".join(textwrap.wrap(" ".join(items), 118, break_on_hyphens=False)) + "\n"


table = lines(maps) + "\n" + lines(f"{a:X}-{b:X}:{k}" for a, b, k in classes)
if sys.argv[1:] == ["--check"]:
    source = Path(__file__).resolve().parent.parent / "src"
    listed = re.search(r"const ZEROS: [^=]*= \[([^\]]*)\]", (source / "papers.rs").read_text())[1]
    if (source / "nfc.txt").read_bytes() != table.encode() or [int(x, 16) for x in listed.replace(",", " ").split()] != zeros:
        sys.exit("nfc_table: a table differs from the data")
    print("PASS Unicode tables are exactly those of Python's data")
elif sys.argv[1:]:
    sys.exit(__doc__)
else:
    sys.stdout.write(table)
