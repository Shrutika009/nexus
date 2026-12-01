"""Generate a deterministic, mixed PDF corpus for the ingestion benchmark.

    python scripts/make_corpus.py --out .corpus --count 500

Writes the files plus ``manifest.json`` recording what each file is and what the
pipeline is expected to do with it:

    ready      a normal document: must end up ``ready``
    failed     unrecoverable (scanned, encrypted, garbage): must end up ``failed``
    terminal   truncated: PyMuPDF may repair it, so ``ready`` or ``failed`` are both fine
    duplicate  byte-identical copy of an earlier file: upload must return the original
    rejected   not a PDF at all: upload must be refused with 415
"""

import argparse
import hashlib
import json
import random
from pathlib import Path

from nexus.devtools.pdfgen import PdfWriter, image_only_pdf, paragraph, report_pdf


def dense_pdf(rng: random.Random) -> bytes:
    """No headings at all: one long run of paragraphs (contracts, transcripts)."""
    w = PdfWriter(page_numbers=rng.random() < 0.5)
    for _ in range(rng.randint(5, 60)):
        w.paragraph(paragraph(rng, rng.randint(3, 10)))
    return w.to_bytes()


def encrypted_pdf(rng: random.Random) -> bytes:
    w = PdfWriter()
    w.paragraph(paragraph(rng))
    return w.to_bytes(password=f"pw{rng.randint(0, 9999)}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path(".corpus"))
    ap.add_argument("--count", type=int, default=500)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    n = args.count
    plan = (
        ["scanned"] * round(n * 0.04)
        + ["encrypted"] * round(n * 0.02)
        + ["truncated"] * round(n * 0.02)
        + ["garbage"] * round(n * 0.01)
        + ["not_pdf"] * round(n * 0.02)
        + ["duplicate"] * round(n * 0.03)
    )
    plan += ["report"] * (n - len(plan))
    rng.shuffle(plan)
    # Duplicates need an earlier original to copy.
    while plan[0] == "duplicate":
        rng.shuffle(plan)

    args.out.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, object]] = []
    originals: list[tuple[str, bytes]] = []
    for i, kind in enumerate(plan):
        name = f"{i:04d}-{kind}.pdf"
        entry: dict[str, object] = {"file": name, "kind": kind}
        if kind == "report":
            variant = rng.random()
            if variant < 0.2:
                data = dense_pdf(rng)
                entry["kind"] = "dense"
            else:
                data = report_pdf(
                    rng,
                    sections=rng.choice([1, 2, 3, 5, 8, 12, 20, 30]),
                    columns=2 if rng.random() < 0.25 else 1,
                    running_header=rng.choice([None, None, "ACME Corp - Confidential"]),
                    page_numbers=rng.random() < 0.7,
                    hyphenate=rng.random() < 0.3,
                )
            entry["expect"] = "ready"
            originals.append((name, data))
        elif kind == "scanned":
            data, entry["expect"] = image_only_pdf(rng, pages=rng.randint(1, 3)), "failed"
        elif kind == "encrypted":
            data, entry["expect"] = encrypted_pdf(rng), "failed"
        elif kind == "garbage":
            data, entry["expect"] = b"%PDF-1.7\n" + rng.randbytes(20_000), "failed"
        elif kind == "truncated":
            full = report_pdf(rng, sections=6)
            data, entry["expect"] = full[: len(full) * 2 // 5], "terminal"
        elif kind == "not_pdf":
            data, entry["expect"] = paragraph(rng, 20).encode(), "rejected"
        else:  # duplicate
            src_name, data = rng.choice(originals)
            entry["expect"], entry["duplicate_of"] = "duplicate", src_name
        entry["sha256"] = hashlib.sha256(data).hexdigest()
        entry["bytes"] = len(data)
        (args.out / name).write_bytes(data)
        manifest.append(entry)

    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    kinds: dict[str, int] = {}
    for e in manifest:
        kinds[str(e["kind"])] = kinds.get(str(e["kind"]), 0) + 1
    total_mb = sum(int(str(e["bytes"])) for e in manifest) / 1e6
    print(f"wrote {len(manifest)} files ({total_mb:.1f} MB) to {args.out}: {kinds}")


if __name__ == "__main__":
    main()
