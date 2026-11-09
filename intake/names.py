"""Deterministic name and identifier normalisation used by entity resolution."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

SUFFIXES = {"JR": "JR", "SR": "SR", "II": "II", "III": "III", "IV": "IV", "V": "V"}
# Common OCR confusions for suffixes (e.g. "Ill" for "III", "Il" for "II").
OCR_SUFFIX = {"ILL": "III", "IIL": "III", "LII": "III", "LLL": "III", "IL": "II", "LI": "II", "1II": "III", "II1": "III"}

ORG_ABBREV = {
    "TR": "TRUST", "TRST": "TRUST", "IRREV": "IRREVOCABLE", "IRR": "IRREVOCABLE", "CO": "COMPANY",
    "CORP": "CORPORATION", "INC": "INCORPORATED", "INV": "INVESTMENT", "CHILDRENS": "CHILDREN",
    "LTD": "LIMITED", "&": "AND", "FBO": "FBO",
}
ORG_TYPES = {"LP", "LLC", "LLP", "INCORPORATED", "CORPORATION", "LIMITED", "NA", "PLLC"}
ORG_NOISE = {"THE", "AND", "OF"}


@dataclass(frozen=True)
class PersonName:
    first: str
    middle: str  # initials or names, uppercase, space separated
    last: str
    suffix: str

    @property
    def key(self) -> str:
        return " ".join(x for x in [self.first, self.middle[:1], self.last, self.suffix] if x)


def _clean(s: str) -> str:
    s = s.upper().replace(".", ". ")
    s = re.sub(r"[^A-Z0-9,&' -]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_suffix(tok: str) -> str | None:
    t = tok.replace(".", "").upper()
    if t in SUFFIXES:
        return SUFFIXES[t]
    if t in OCR_SUFFIX:
        return OCR_SUFFIX[t]
    return None


def parse_person(name: str) -> PersonName:
    s = _clean(name)
    if "," in s:
        # "SMITH III, JOHN D" or "SMITH, JANE S"
        last_part, _, rest = s.partition(",")
        lt = last_part.split()
        rt = rest.replace(",", " ").split()
        suffix = ""
        while lt and _norm_suffix(lt[-1]):
            suffix = _norm_suffix(lt.pop()) or ""
        while rt and _norm_suffix(rt[-1]):
            suffix = _norm_suffix(rt.pop()) or ""
        last = " ".join(lt)
        first = rt[0] if rt else ""
        middle = " ".join(t.strip(".") for t in rt[1:])
    else:
        toks = [t.strip(".") for t in s.split() if t.strip(".")]
        suffix = ""
        while len(toks) > 2 and _norm_suffix(toks[-1]):
            suffix = _norm_suffix(toks.pop()) or ""
        if len(toks) == 2 and _norm_suffix(toks[-1]) and toks[-1] in SUFFIXES:
            suffix = _norm_suffix(toks.pop()) or ""
        first = toks[0] if toks else ""
        last = toks[-1] if len(toks) > 1 else ""
        middle = " ".join(toks[1:-1])
    return PersonName(first=first.strip("."), middle=middle.strip(), last=last.strip(), suffix=suffix or "")


def compare_person(a: PersonName, b: PersonName) -> tuple[str, list[str]]:
    """Return (verdict, notes). verdict in {exact, compatible, incompatible}."""
    notes: list[str] = []
    if not a.last or not b.last or a.last != b.last:
        return "incompatible", ["surname differs"]
    fa, fb = a.first, b.first
    if fa != fb:
        if len(fa) == 1 and fb.startswith(fa) or len(fb) == 1 and fa.startswith(fb):
            notes.append("first name given only as initial")
        else:
            return "incompatible", ["first name differs"]
    ma, mb = a.middle[:1], b.middle[:1]
    if ma and mb and ma != mb:
        return "incompatible", ["middle initial differs"]
    if bool(ma) != bool(mb):
        notes.append("middle initial missing on one side")
    if a.suffix and b.suffix and a.suffix != b.suffix:
        return "incompatible", ["generational suffix differs"]
    if bool(a.suffix) != bool(b.suffix):
        notes.append("generational suffix missing on one side")
    return ("exact" if not notes else "compatible"), notes


def normalize_org(name: str) -> tuple[str, str]:
    """Return (core name key, legal-form key)."""
    s = _clean(name).replace(",", " ")
    s = re.sub(r"\bDTD\b.*$", "", s)  # drop trailing "DTD <date> ..." in registrations
    s = re.sub(r"\bU/?A\b.*$", "", s)
    toks = []
    for t in s.replace("'", "").split():
        t = t.strip(".")
        t = ORG_ABBREV.get(t, t)
        if t:
            toks.append(t)
    forms = [t for t in toks if t in ORG_TYPES]
    core = [t for t in toks if t not in ORG_TYPES and t not in ORG_NOISE]
    return " ".join(core), " ".join(forms)


def normalize_account_number(num: str) -> str:
    return re.sub(r"[^A-Z0-9*]", "", (num or "").upper()).replace("*", "X")


def account_numbers_compatible(a: str, b: str) -> bool:
    """Equal, or equal up to masking characters (X) at aligned positions."""
    na, nb = normalize_account_number(a), normalize_account_number(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if len(na) != len(nb):
        return False
    if na.count("X") == len(na) or nb.count("X") == len(nb):
        return False
    unmasked_matches = 0
    for ca, cb in zip(na, nb):
        if ca == "X" or cb == "X":
            continue
        if ca != cb:
            return False
        unmasked_matches += 1
    return unmasked_matches >= 3


def is_masked(num: str) -> bool:
    return "X" in normalize_account_number(num)


def normalize_institution(name: str) -> str:
    core, _ = normalize_org(name.replace("-", " "))
    core = re.sub(r"\b(COMPANY|ASSOCIATES|FINANCIAL SERVICES|SERVICES|WEALTH MANAGEMENT|SECURITIES|CUSTODIAN|AS CUSTODIAN)\b", " ", core)
    return re.sub(r"\s+", " ", core).strip()


_DATE_FORMATS = ["%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%m-%d-%Y"]


def normalize_date(value: str | None) -> str | None:
    if not value:
        return None
    v = re.sub(r"\s+", " ", str(value).strip().replace("th,", ",").replace("st,", ",").replace("nd,", ",").replace("rd,", ","))
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(v, fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return date.fromisoformat(v[:10]).isoformat()
    except ValueError:
        return None


def normalize_value(attr: str, value) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if "date" in attr or attr.endswith("_dob"):
        d = normalize_date(s)
        if d:
            return d
    if "address" in attr:
        s = _clean(s).replace(",", " ")
        s = re.sub(r"\b(ROAD)\b", "RD", s)
        s = re.sub(r"\b(STREET)\b", "ST", s)
        s = re.sub(r"\b(SUITE)\b", "STE", s)
        s = re.sub(r"\b(GEORGIA)\b", "GA", s)
        return re.sub(r"\s+", " ", s).strip()
    return re.sub(r"\s+", " ", s).upper()


def digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def institutions_equivalent(a: str, b: str) -> bool:
    """Token-wise equality where a token may abbreviate consecutive tokens by initials (RJ ~ RAYMOND JAMES)
    or by prefix (TR ~ TRUST)."""
    ta, tb = a.split(), b.split()

    def match(i: int, j: int) -> bool:
        if i == len(ta) and j == len(tb):
            return True
        if i == len(ta) or j == len(tb):
            return False
        x, y = ta[i], tb[j]
        if x == y and match(i + 1, j + 1):
            return True
        for short, long_, si, li, flip in ((x, tb, i, j, False), (y, ta, j, i, True)):
            n = len(short)
            if 2 <= n <= 4 and li + n <= len(long_) and "".join(t[0] for t in long_[li:li + n]) == short:
                if (match(i + 1, j + n) if not flip else match(i + n, j + 1)):
                    return True
            if len(short) >= 2 and long_[li].startswith(short) and long_[li] != short:
                if match(i + 1, j + 1):
                    return True
        return False

    return bool(ta) and bool(tb) and match(0, 0)
