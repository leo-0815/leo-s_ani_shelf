"""One-shot production verification of the deployed Ching Win daily stages."""
from __future__ import annotations

import json

from .crawler import get_job, run_incremental_sources
from .db import transaction
from .rating_refresh import refresh_recent_ratings
from .recent_recheck import run_recent_rechecks
from .sources.chingwin_cloud_access import cloud_access


def snapshot():
    # Compare public catalog metadata, not automatically-touched timestamps.
    with transaction() as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT b.id, b.source_key, b.source_url, b.title, b.series_key, b.series_title, "
            "b.volume_label, b.edition_type, b.media_type, b.author, b.isbn, b.cover_url, "
            "b.list_price, b.release_date, b.release_precision, b.release_status, "
            "b.release_date_source, b.content_rating, b.rating_raw, b.rating_source, "
            "b.rating_confidence, b.bl_category "
            "FROM books b JOIN publishers p ON p.id=b.publisher_id WHERE p.code=%s",
            ("chingwin",),
        )
        return {row["id"]: row for row in cursor.fetchall()}


def main():
    sources = ("chingwin",)
    before = snapshot()
    print(f"TiDB catalog books before: {len(before)}", flush=True)
    failures = []
    with cloud_access() as access:
        job = get_job(run_incremental_sources(sources)) or {}
        print("TiDB crawl job: " + json.dumps(job, ensure_ascii=False), flush=True)
        if not access.reason and job.get("status") != "failed":
            for stage, execute in (("rating", refresh_recent_ratings), ("recent", run_recent_rechecks)):
                if access.reason:
                    break
                try:
                    result = execute(sources=sources)
                    print(stage + ": " + json.dumps(result, ensure_ascii=False), flush=True)
                    details = result.get("chingwin", result)
                    if details.get("errors") or details.get("scan") == "partial":
                        failures.append(stage)
                except Exception as exc:
                    failures.append(f"{stage}: {type(exc).__name__}")
    after = snapshot()
    report = {
        "before": len(before), "after": len(after),
        "inserted": len(after.keys() - before.keys()),
        "updated_metadata": sum(after[key] != before[key] for key in after.keys() & before.keys()),
        "removed": len(before.keys() - after.keys()),
        "paused": access.reason, "stage_errors": failures,
    }
    print("TiDB committed catalog delta: " + json.dumps(report, ensure_ascii=False), flush=True)
    if failures or access.reason or job.get("status") != "completed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
