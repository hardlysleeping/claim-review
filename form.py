"""PDF field map and fill/verify helpers for California DE 1101ID."""
import datetime
import io
import json
import re
from pathlib import Path

import pymupdf as mu
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject as D,
    NameObject as N,
    NumberObject,
    RectangleObject,
    TextStringObject as T,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = BASE_DIR / "template.pdf"
template = TEMPLATE_PATH.read_bytes()

GROUPS = ["Social Security number", "EDD Client Number", "Other SSN 1", "Other SSN 2"]


def widgets(doc):
    for i, p in enumerate(doc.pages, 1):
        for ref in p.get("/Annots", []):
            a = ref.get_object()
            if a.get("/Subtype") != "/Widget":
                continue
            f = a if "/T" in a else a["/Parent"]
            n = f["/T"]
            parent = f
            while "/Parent" in parent:
                parent = parent["/Parent"]
                n = parent["/T"] + "." + n
            yield i, a, f, n


def build_fields():
    fields = {}
    order = {}
    reader = PdfReader(io.BytesIO(template))
    tree = reader.get_fields()
    for i, a, f, n in widgets(reader):
        assert n in tree and tree[n].indirect_reference == f.indirect_reference, n
        k = n
        opt = ""
        idx = None
        if n.endswith(" SSN"):
            k = GROUPS[0 if i > 1 else len(order) // 9]
            idx = order.setdefault(n, len(order)) % 9
        x, b, X, t = map(float, a["/Rect"])
        label = f.get("/TU", n).strip()
        if f["/FT"] == "/Btn":
            opt = next(str(v)[1:] for v in a["/AP"]["/N"] if v != "/Off")
        if k in GROUPS:
            label = k
        if n.startswith("1. Check"):
            label = "Did you work outside California or in Canada during the last 18 months?"
        if n == "1. Canada":
            label = "Canada"
        if n == "1. States":
            label = "State(s) outside California"
        item = fields.setdefault(
            k,
            dict(
                label=label,
                options={},
                boxes=[],
                limit=9 if idx is not None else f.get("/MaxLen", 0),
            ),
        )
        if opt:
            item["options"][opt] = opt.split("?: ")[-1].strip()
        item["boxes"].append(
            dict(page=i, x=x, y=792 - t, w=X - x, h=t - b, opt=opt, index=idx, name=n)
        )
    for k, item in fields.items():
        opts = item["options"]
        if len(opts) == 1 and k not in ("11.a Check Box", "11.b Check Box"):
            opts[next(iter(opts))] = "Checked"
        if k == "25.Check Box":
            opts[list(opts)[1]] = "No"
    fields["Text 179.1"]["limit"] = 10
    fields["Text82"]["label"] = "Employer 3: How were you paid? (hourly, weekly, etc.)"
    for k in ("Text188", "Text189"):
        fields[k]["label"] = fields[k]["label"].replace("full-time", "part-time")
    for j, num in enumerate(["1", "2", "3", "4", "4.1", "5"], 1):
        for k in (f"19.{num}.g Check Box", f"19.{j}.e Check Box"):
            fields[k]["label"] = f"Employer {j}: " + fields[k]["label"]
    assert len(order) == 45
    return fields, order


fields, order = build_fields()


def check(k, v):
    item = fields[k]
    if not v:
        return
    if item["options"] and v not in item["options"]:
        return "Select a listed answer"
    if item["options"]:
        return
    if k in GROUPS:
        return None if re.fullmatch("[0-9]{9}", v) else "Enter 9 digits"
    if item["limit"] and len(v) > item["limit"]:
        return "Maximum length " + str(item["limit"])
    if k in ("Text127", "Text128") and re.fullmatch(
        r"(?i)(?:end of )?(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)",
        v,
    ):
        return
    if "two digit month" in item["label"].lower():
        try:
            if datetime.datetime.strptime(v, "%m/%d/%Y").strftime("%m/%d/%Y") != v:
                raise ValueError
        except ValueError:
            return "Use a valid MM/DD/YYYY date"
    if not v.isprintable() or not v.strip():
        return "Check invisible characters"
    try:
        v.encode("cp1252")
    except UnicodeError:
        return "Character unsupported by PDF font"
    if min(b["w"] for b in item["boxes"]) - 2 < mu.get_text_length(v, fontsize=6):
        return "Too wide for PDF"


def pdf(data, fax=False):
    doc = PdfWriter(clone_from=io.BytesIO(template))
    form = doc.root_object["/AcroForm"]
    form.pop("/CO", None)
    font = doc._add_object(
        D(
            {
                N("/Type"): N("/Font"),
                N("/Subtype"): N("/Type1"),
                N("/BaseFont"): N("/Helvetica"),
                N("/Encoding"): N("/WinAnsiEncoding"),
            }
        )
    )
    form["/DR"]["/Font"][N("/Review")] = font
    vals = {}
    for k, item in fields.items():
        v = data.get(k, {}).get("now", "")
        if check(k, v):
            v = ""
        for b in item["boxes"]:
            vals[b["name"]] = v[b["index"]] if v and b["index"] is not None else v
    for i, a, f, n in widgets(doc):
        if n not in vals:
            continue
        v = vals[n]
        if n == "Text 179.1":
            f[N("/MaxLen")] = NumberObject(10)
        if n in fields:
            f[N("/TU")] = T(fields[n]["label"])
        if f["/FT"] == "/Btn":
            choice = N("/" + (v or "Off"))
            f[N("/V")] = choice
            a[N("/AS")] = choice if choice in a["/AP"]["/N"] else N("/Off")
        elif v or n in order:
            f[N("/V")] = T(v)
            if n in order:
                f.pop("/AA", None)
                f.pop("/DV", None)
            x, y, X, Y = map(float, a["/Rect"])
            w = X - x
            h = Y - y
            size = min(10, h * 0.79, (w - 2) / max(0.01, mu.get_text_length(v, fontsize=1)))
            left = (w - mu.get_text_length(v, fontsize=size)) / 2 if n in order else 1
            f[N("/DA")] = T("/Review 0 Tf 0 g")
            s = DecodedStreamObject()
            s.update(
                {
                    N("/Subtype"): N("/Form"),
                    N("/BBox"): RectangleObject([0, 0, w, h]),
                    N("/Resources"): D({N("/Font"): D({N("/Review"): font})}),
                }
            )
            s.set_data(
                f"BT /Review {size:.3f} Tf {left:.3f} {(h - size * 0.7) / 2:.3f} Td "
                f"<{v.encode('cp1252').hex()}> Tj ET".encode()
            )
            a[N("/AP")] = D({N("/N"): doc._add_object(s)})
    if fax:
        last = doc.pages[11]
        for ref in last["/Annots"]:
            a = ref.get_object()
            if a.get("/Subtype") != "/Widget":
                continue
            if "/Parent" in a:
                kids = a["/Parent"]["/Kids"]
                kids.remove(ref)
        for ref in list(form["/Fields"]):
            if ref.get_object().get("/T") in ("51", "Text279"):
                form["/Fields"].remove(ref)
        doc.remove_page(11)
    out = io.BytesIO()
    doc.write(out)
    return out.getvalue(), vals


def verify(blob, vals):
    reader = PdfReader(io.BytesIO(blob))
    canonical = reader.get_fields()
    for i, a, f, n in widgets(reader):
        if n not in vals:
            continue
        v = vals[n]
        if n == "Text 179.1":
            assert f["/MaxLen"] == 10
        if n in fields:
            assert f["/TU"] == fields[n]["label"]
        if f["/FT"] == "/Btn":
            v = "/" + (v or "Off")
            assert a["/AS"] == (v if v in a["/AP"]["/N"] else "/Off")
            assert a["/AP"]["/N"][a["/AS"]].get_data()
        elif v:
            assert v.encode("cp1252").hex().encode() in a["/AP"]["/N"].get_data()
        assert canonical[n].get("/V", "") == a.get("/V", f.get("/V", "")) == v, n


ORDER = list(fields)
PAGE_KEYS = {}
for _p in range(1, 13):
    PAGE_KEYS[_p] = [k for k in fields if any(b["page"] == _p for b in fields[k]["boxes"])]

if __name__ == "__main__":
    print(len(fields), len(ORDER))
    blob, vals = pdf(
        {
            k: {"now": next(iter(v["options"]), "123456789" if k in GROUPS else "X")}
            for k, v in fields.items()
        }
    )
    verify(blob, vals)
