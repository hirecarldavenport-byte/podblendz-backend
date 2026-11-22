"""
publish_claims.py  -  put a blend's "What we checked" report on the site.

  python publish_claims.py <blend id>              uploads claims/<id>.json to the website bucket
  python publish_claims.py <blend id> --dry-run    writes it next to the report, uploads nothing
  python publish_claims.py --all                   every media\\*_claims.json that has a report

It reads media\\<id>_claims.json (made by generate_blend.py --check-claims),
keeps only what the public page needs, and uploads it to the same bucket as the
website, so the Community page can read it from podblendz.com with no extra setup.
"""
import argparse
import glob
import json
import os
import sys

SITE_BUCKET = os.environ.get("PODBLENDZ_SITE_BUCKET", "podblendz-ui-346871994277-us-east-1-an")
MEDIA = "media"


def pretty(slug):
    return str(slug or "").replace("_", " ").title()


def public_version(report, blend_id):
    conf = report.get("confidence") or {}
    label = conf.get("label")
    statements = []
    for c in report.get("claims", []):
        statements.append({
            "statement": c.get("claim"),
            "show": pretty(c.get("show")),
            "quote": c.get("quote"),
            "status": c.get("status"),
            "papers": [{"title": p.get("title"), "journal": p.get("journal"), "year": p.get("year"),
                        "url": p.get("url"), "relation": p.get("relation"), "evidence": p.get("evidence", "")}
                       for p in c.get("papers", [])],
            "other_shows": [{"show": pretty(o.get("show")), "relation": o.get("relation"),
                             "evidence": o.get("evidence", "")} for o in c.get("other_shows", [])],
        })
    return {
        "blend_id": blend_id,
        "label": label,
        "score": None if label == "Perspectives" else conf.get("score"),
        "explanation": conf.get("explanation", ""),
        "checked_at": report.get("checked_at"),
        "method": report.get("method"),
        "statements": statements,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("blend_id", nargs="?")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.all:
        ids = [os.path.basename(p)[:-len("_claims.json")] for p in glob.glob(os.path.join(MEDIA, "*_claims.json"))]
    elif args.blend_id:
        ids = [args.blend_id]
    else:
        ap.print_help()
        return 1

    for bid in ids:
        src = os.path.join(MEDIA, f"{bid}_claims.json")
        if not os.path.exists(src):
            print(f"No report for {bid} ({src} not found). Run generate_blend.py with --check-claims first.")
            continue
        with open(src, encoding="utf-8") as f:
            report = json.load(f)
        if not report.get("confidence"):
            print(f"{bid}: the check did not produce a score ({report.get('error') or 'no result'}). Skipped.")
            continue
        data = public_version(report, bid)
        body = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
        if args.dry_run:
            out = os.path.join(MEDIA, f"{bid}_public_claims.json")
            with open(out, "wb") as f:
                f.write(body)
            print(f"{bid}: wrote {out} ({len(body)} bytes). Nothing uploaded.")
            continue
        import boto3
        boto3.client("s3").put_object(Bucket=SITE_BUCKET, Key=f"claims/{bid}.json", Body=body,
                                      ContentType="application/json", CacheControl="no-cache")
        print(f"{bid}: uploaded to s3://{SITE_BUCKET}/claims/{bid}.json  ({data['label']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
