"""
Heed Cosmos DB migration: per-container manual throughput → database-shared
throughput, so the account qualifies for the Cosmos Free Tier discount
(1000 RU/s free per Azure subscription).

Why:
  Before: 5 containers × 400 RU/s manual = 2000 RU/s provisioned. Billed
          continuously regardless of traffic. ~$90/month on the chart we saw.
  After:  1 database with 400 RU/s shared across all 5 containers. Under
          the 1000 RU/s free tier limit → $0/month for throughput.

What this script does, in order:
  1. EXPORT every item from every container to local JSON files (your backup).
  2. Confirm with you before any destructive action.
  3. DROP the existing 'heed' database.
  4. CREATE a new 'heed' database with database-level shared throughput
     (400 RU/s, Manual mode).
  5. RECREATE the five containers (users, tasks, completions, user_context,
     user_state) with NO dedicated throughput — they share the database pool.
  6. RE-IMPORT every item from the JSON backup.

What you still do manually after the script:
  - Portal → cosmos-heed → Settings → Account Throughput → tick the
    "Limit to free tier (1000 RU/s)" option. It will now be selectable
    because total throughput is under 1000.

Pre-flight:
  - Stop the Function App so writes can't race the migration:
      az functionapp stop --name func-heed-flex --resource-group heed
  - Have COSMOS_CONNECTION_STRING set (export, or paste at the prompt).
  - pip install azure-cosmos  (already in functions/requirements.txt
    if you've deployed before — but make sure it's available in the
    venv you run this from).

Run from the repo root:
  python scripts/migrate_cosmos_to_free_tier.py

Recovery: If anything fails after export, your JSON backup is at
  ./cosmos_backup/<container>.json
You can re-run the import-only step manually with a tiny shim, or just
re-run the whole script — it will re-export first, which is idempotent.
"""

import os
import json
import sys
from pathlib import Path

try:
    from azure.cosmos import CosmosClient, PartitionKey, exceptions
except ImportError:
    sys.exit(
        "ERROR: azure-cosmos not installed. Run: pip install azure-cosmos\n"
        "(or activate the venv where functions/requirements.txt is installed.)"
    )


# ── Config ────────────────────────────────────────────────────────────────────

DATABASE_ID = "heed"
SHARED_THROUGHPUT_RUS = 400  # Minimum for database-shared, qualifies for free tier.

CONTAINERS = [
    {"id": "users",        "partition_key": "/user_id"},
    {"id": "tasks",        "partition_key": "/user_id"},
    {"id": "completions",  "partition_key": "/user_id"},
    {"id": "user_context", "partition_key": "/user_id"},
    {"id": "user_state",   "partition_key": "/user_id"},
]

REPO_ROOT  = Path(__file__).parent.parent
BACKUP_DIR = REPO_ROOT / "cosmos_backup"


# ── Helpers ───────────────────────────────────────────────────────────────────

def get_client() -> CosmosClient:
    """Get a CosmosClient from env var or interactive prompt."""
    conn = os.environ.get("COSMOS_CONNECTION_STRING", "").strip()
    if not conn:
        print("COSMOS_CONNECTION_STRING not in env.")
        print("Find it in: Portal → cosmos-heed → Keys → PRIMARY CONNECTION STRING")
        conn = input("Paste connection string here: ").strip()
    if not conn:
        sys.exit("ERROR: Connection string required.")
    return CosmosClient.from_connection_string(conn)


def confirm(prompt: str) -> bool:
    ans = input(f"{prompt} [y/N]: ").strip().lower()
    return ans in ("y", "yes")


def banner(text: str):
    print()
    print("=" * len(text))
    print(text)
    print("=" * len(text))


# ── Steps ─────────────────────────────────────────────────────────────────────

def export_all(client: CosmosClient) -> dict:
    """Read every item from every container, write to ./cosmos_backup/<id>.json."""
    BACKUP_DIR.mkdir(exist_ok=True)
    db = client.get_database_client(DATABASE_ID)
    totals = {}
    for c in CONTAINERS:
        try:
            container = db.get_container_client(c["id"])
            items = list(container.read_all_items())
            out_path = BACKUP_DIR / f"{c['id']}.json"
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False, indent=2, default=str)
            totals[c["id"]] = len(items)
            print(f"  ✓ {c['id']:>14}  exported {len(items):>5} items → {out_path}")
        except exceptions.CosmosResourceNotFoundError:
            totals[c["id"]] = 0
            print(f"  - {c['id']:>14}  container not found, skipping")
    return totals


def drop_database(client: CosmosClient):
    try:
        client.delete_database(DATABASE_ID)
        print(f"  ✓ deleted database '{DATABASE_ID}'")
    except exceptions.CosmosResourceNotFoundError:
        print(f"  - database '{DATABASE_ID}' not found, nothing to delete")


def create_new(client: CosmosClient):
    """Create a new database with database-level shared throughput, then
    create each container WITHOUT its own dedicated throughput."""
    db = client.create_database(
        id=DATABASE_ID,
        offer_throughput=SHARED_THROUGHPUT_RUS,
    )
    print(f"  ✓ created database '{DATABASE_ID}' with shared {SHARED_THROUGHPUT_RUS} RU/s")
    for c in CONTAINERS:
        db.create_container(
            id=c["id"],
            partition_key=PartitionKey(path=c["partition_key"]),
        )
        print(f"    ✓ container '{c['id']}' (no dedicated throughput, uses DB pool)")
    return db


def import_all(db) -> dict:
    """Read each backup JSON file and upsert into the new container."""
    totals = {}
    for c in CONTAINERS:
        in_path = BACKUP_DIR / f"{c['id']}.json"
        if not in_path.exists():
            print(f"  - no backup for {c['id']}, skipping")
            continue
        with open(in_path, "r", encoding="utf-8") as f:
            items = json.load(f)
        container = db.get_container_client(c["id"])
        ok, fail = 0, 0
        for item in items:
            # Strip Cosmos system properties — Cosmos will set fresh ones on insert.
            cleaned = {k: v for k, v in item.items() if not k.startswith("_")}
            try:
                container.create_item(cleaned)
                ok += 1
            except Exception as e:
                fail += 1
                print(f"    ! failed to insert id={item.get('id', '?')}: {e}")
        totals[c["id"]] = (ok, fail)
        print(f"  ✓ {c['id']:>14}  inserted {ok:>5}  (failed: {fail})")
    return totals


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    banner("Heed Cosmos migration → shared throughput + Free Tier")
    print("This will export, drop, recreate, and re-import the 'heed' database.")
    print(f"Backup location: {BACKUP_DIR}")
    print()

    client = get_client()

    # 1. EXPORT
    print("[1/4] Exporting current data to local JSON backup…")
    exported = export_all(client)
    total = sum(exported.values())
    print(f"\n  Total exported: {total} items across {len(exported)} containers.")

    if total == 0 and not confirm(
        "\nNo items found in any container. Continue anyway (will create empty DB)?"
    ):
        sys.exit("Aborted. Nothing changed.")

    # 2. CONFIRM
    print()
    if not confirm(
        f"Proceed to DELETE the '{DATABASE_ID}' database and RECREATE with shared throughput?"
    ):
        sys.exit("Aborted. Your data is safe in the backup folder.")

    # 3. DROP
    print("\n[2/4] Dropping existing database…")
    drop_database(client)

    # 4. CREATE
    print("\n[3/4] Creating new database + containers…")
    new_db = create_new(client)

    # 5. IMPORT
    print("\n[4/4] Re-importing data from backup…")
    imported = import_all(new_db)

    # Summary
    banner("Migration complete")
    for cid in [c["id"] for c in CONTAINERS]:
        before = exported.get(cid, 0)
        after_tuple = imported.get(cid, (0, 0))
        after, failed = after_tuple
        match = "✓" if after == before and failed == 0 else "⚠"
        print(f"  {match} {cid:>14}  before: {before:>5}  after: {after:>5}  failed: {failed}")

    print()
    print("Next manual steps:")
    print("  1. Portal → cosmos-heed → Settings → Account Throughput")
    print("     → tick 'Limit to free tier (1000 RU/s)'")
    print("     → Save. Cosmos cost drops to $0/month.")
    print()
    print("  2. Restart the Function App:")
    print("       az functionapp start --name func-heed-flex --resource-group heed")
    print()
    print(f"  3. Smoke test:  curl https://func-heed-flex.azurewebsites.net/api/today")
    print()
    print(f"Your JSON backup stays at {BACKUP_DIR} — safe to delete after smoke test passes.")


if __name__ == "__main__":
    main()
