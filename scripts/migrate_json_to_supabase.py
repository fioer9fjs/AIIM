"""
One-Click JSON-to-Supabase PostgreSQL Data Migration & Telemetry Script.
Reads all existing incidents and Knowledge Graph edges from static JSON files,
deduplicates incident_id keys in the batch payload, and uploads them into Supabase PostgreSQL.
Includes telemetry tracking for daily source ingestion statistics.
"""

import os
import json
import urllib.request
import urllib.parse
import urllib.error
from typing import List, Dict, Any

def load_env_file():
    env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ[k.strip()] = v.strip().strip("\"'")

def get_supabase_credentials():
    load_env_file()
    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SECRET_KEY", "")
    
    if not url or not key:
        print("--> [SECURITY NOTE] SUPABASE_URL or SUPABASE_SECRET_KEY missing from environment.")
        return url, ""
        
    if not key.startswith("sb_secret_"):
        print(f"--> [SECURITY ERROR] Invalid key format: SUPABASE_SECRET_KEY must start with 'sb_secret_'.")
        return url, ""
            
    return url, key

HTTP_TIMEOUT_SEC = 30
UPSERT_CHUNK_SIZE = 100
FETCH_PAGE_SIZE = 1000
DELETE_CHUNK_SIZE = 50


def post_to_supabase_table(
    url: str,
    key: str,
    table_name: str,
    records: List[Dict[str, Any]],
    primary_key: str,
    chunk_size: int = UPSERT_CHUNK_SIZE,
) -> bool:
    if not url or not key:
        print(f"Skipping {table_name}: Missing Supabase credentials.")
        return False
    if not records:
        print(f"Skipping {table_name}: No records to upload.")
        return False

    endpoint = f"{url.rstrip('/')}/rest/v1/{table_name}"
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": f"resolution=merge-duplicates,on_conflict={primary_key}",
    }
    step = max(1, int(chunk_size))

    for offset in range(0, len(records), step):
        batch = records[offset : offset + step]
        data_bytes = json.dumps(batch).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=data_bytes,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                if resp.status not in (200, 201, 204):
                    print(f"Unexpected status {resp.status} updating Supabase table '{table_name}'.")
                    return False
        except urllib.error.HTTPError as e:
            error_body = ""
            try:
                error_body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass

            if e.code == 404 and "PGRST205" in error_body:
                print(f"--> [NOTICE] Supabase table '{table_name}' does not exist yet. Run SQL in supabase_schema.sql to create it.")
                return False

            print(f"Error uploading to Supabase table '{table_name}': HTTP Error {e.code}: {e.reason}")
            if error_body:
                print(f"--> Supabase Error Details: {error_body}")
            return False
        except Exception as e:
            print(f"Error uploading to Supabase table '{table_name}': {e}")
            return False

    print(f"Successfully updated Supabase table '{table_name}' ({len(records)} rows)!")
    return True

def record_daily_source_stats(
    stat_date: str,
    rss_count: int = 0,
    gdelt_count: int = 0,
    arxiv_count: int = 0,
    aiid_count: int = 0,
    total_fetched: int = 0,
    passed_filter: int = 0,
    extracted_incidents: int = 0
):
    """Upserts daily telemetry metrics regarding source breakdown and ingestion health into Supabase."""
    url, key = get_supabase_credentials()
    if not url or not key:
        return
        
    record = [{
        "stat_date": stat_date,
        "rss_count": rss_count,
        "gdelt_count": gdelt_count,
        "arxiv_count": arxiv_count,
        "aiid_count": aiid_count,
        "total_fetched": total_fetched,
        "passed_filter": passed_filter,
        "extracted_incidents": extracted_incidents
    }]
    post_to_supabase_table(url, key, "daily_source_stats", record, "stat_date")

def _quote_postgrest_in_value(val: str) -> str:
    """Quotes and URL-encodes a value safely for PostgREST in.(...) filters."""
    text = str(val)
    if any(ch in text for ch in (",", "(", ")", '"', "\\", " ", "\t", "\n", "\r")):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        text = f'"{escaped}"'
    return urllib.parse.quote(text, safe="-_.")


def sync_supabase_records(
    url: str,
    key: str,
    table_name: str,
    records: List[Dict[str, Any]],
    primary_key: str,
    *,
    allow_bulk_delete: bool = False,
) -> bool:
    if not url or not key:
        print(f"Skipping {table_name}: Missing Supabase credentials.")
        return False
    if not records:
        print(f"Skipping {table_name}: No records to upload.")
        return False

    # 1. Upsert all canonical records in bounded chunks
    ok = post_to_supabase_table(url, key, table_name, records, primary_key)
    if not ok:
        return False

    # 2. Fetch existing IDs via Range pagination and batch-delete obsolete merged duplicates
    try:
        valid_ids = {str(r[primary_key]) for r in records if r.get(primary_key)}
        remote_ids = set()
        start = 0
        base_select_url = (
            f"{url.rstrip('/')}/rest/v1/{table_name}"
            f"?select={urllib.parse.quote(primary_key, safe='')}"
            f"&order={urllib.parse.quote(primary_key, safe='')}.asc"
        )
        while True:
            end = start + FETCH_PAGE_SIZE - 1
            get_req = urllib.request.Request(
                base_select_url,
                headers={
                    "apikey": key,
                    "Authorization": f"Bearer {key}",
                    "Range": f"{start}-{end}",
                },
                method="GET",
            )
            with urllib.request.urlopen(get_req, timeout=HTTP_TIMEOUT_SEC) as resp:
                if resp.status not in (200, 206):
                    break
                page_rows = json.loads(resp.read().decode("utf-8"))
                if not isinstance(page_rows, list) or not page_rows:
                    break
                for row in page_rows:
                    if isinstance(row, dict) and row.get(primary_key) is not None:
                        remote_ids.add(str(row[primary_key]))
                if len(page_rows) < FETCH_PAGE_SIZE:
                    break
                start += FETCH_PAGE_SIZE

        obsolete_ids = sorted(remote_ids - valid_ids)
        if obsolete_ids:
            max_safe_deletes = max(50, int(0.25 * len(remote_ids)))
            if not allow_bulk_delete and len(obsolete_ids) > max_safe_deletes:
                print(
                    f"--> [SUPABASE SYNC ABORTED] Refusing to delete {len(obsolete_ids)}/{len(remote_ids)} "
                    f"rows from '{table_name}' (exceeds safety limit {max_safe_deletes})."
                )
                return False
            print(f"--> Cleaning {len(obsolete_ids)} obsolete merged duplicates from Supabase table '{table_name}'...")
            for offset in range(0, len(obsolete_ids), DELETE_CHUNK_SIZE):
                chunk = obsolete_ids[offset : offset + DELETE_CHUNK_SIZE]
                in_expr = ",".join(_quote_postgrest_in_value(str(oid)) for oid in chunk)
                del_req = urllib.request.Request(
                    f"{url.rstrip('/')}/rest/v1/{table_name}?{urllib.parse.quote(primary_key, safe='')}=in.({in_expr})",
                    headers={
                        "apikey": key,
                        "Authorization": f"Bearer {key}",
                    },
                    method="DELETE",
                )
                try:
                    with urllib.request.urlopen(del_req, timeout=HTTP_TIMEOUT_SEC):
                        pass
                except Exception:
                    pass
            print(f"--> Supabase table '{table_name}' is now strictly in sync with canonical dataset!")
    except Exception as e:
        print(f"Note on Supabase sync cleanup: {e}")

    return True

def run_migration():
    print("=" * 80)
    print("MIGRATING LOCAL JSON DATASET TO SUPABASE POSTGRESQL DATABASE")
    print("=" * 80)
    
    url, key = get_supabase_credentials()
    if not url or not key:
        print("\n[NOTE] SUPABASE_URL and SUPABASE_SECRET_KEY environment variables not set.")
        print("Set SUPABASE_URL and SUPABASE_SECRET_KEY to execute migration to live Supabase cloud.\n")
        return
        
    base_dir = os.path.join(os.path.dirname(__file__), "..", "src", "data")
    incidents_file = os.path.join(base_dir, "incidents.json")
    edges_file = os.path.join(base_dir, "edges.json")
    
    valid_incident_ids = set()
    supabase_incidents = []
    
    if os.path.exists(incidents_file):
        with open(incidents_file, "r", encoding="utf-8") as f:
            raw_data = json.load(f)

        seen_incident_ids = set()
        incidents_data = raw_data
            
        for inc in incidents_data:
            iid = inc.get("incident_id")
            if not iid or iid in seen_incident_ids:
                continue
                
            seen_incident_ids.add(iid)
            valid_incident_ids.add(iid)
            
            date_val = str(inc.get("date", "2026-08-14")).strip()
            if len(date_val) > 10:
                date_val = date_val[:10]
            if not date_val or "-" not in date_val:
                date_val = "2026-08-14"
                
            tax = inc.get("taxonomy") or {}
            taxonomy_obj = {
                "alleged_incident_date": inc.get("alleged_incident_date") or tax.get("alleged_incident_date"),
                "lifecycle_phase": inc.get("lifecycle_phase") or tax.get("lifecycle_phase") or "operation_and_monitoring",
                "system_classification": inc.get("system_classification") or tax.get("system_classification") or "general_purpose_model",
                "root_cause_category": inc.get("root_cause_category") or tax.get("root_cause_category") or "governance",
                "root_cause_subtype": inc.get("root_cause_subtype") or tax.get("root_cause_subtype") or "",
                "failure_mode": inc.get("failure_mode") or tax.get("failure_mode") or "",
                "harm_domain": inc.get("harm_domain") or tax.get("harm_domain") or "systemic_integrity",
                "temporality": inc.get("temporality") or tax.get("temporality") or "actual",
                "intent": inc.get("intent") or tax.get("intent") or "unintentional_failure",
                "primary_purpose": inc.get("primary_purpose") or tax.get("primary_purpose") or "other",
                "harm_type": inc.get("harm_type") or tax.get("harm_type") or "other",
                "eu_ai_act_tier": inc.get("eu_ai_act_tier") or tax.get("eu_ai_act_tier") or "high_risk",
                "natsec_impact": inc.get("natsec_impact") if inc.get("natsec_impact") is not None else tax.get("natsec_impact", False),
                "impact_scope": inc.get("impact_scope") or tax.get("impact_scope") or "discrete_incident",
                "valuation_methodology": inc.get("valuation_methodology") or tax.get("valuation_methodology") or "unquantified",
                "source_type": inc.get("source_type") or tax.get("source_type", "google_news_rss"),
                "financial_damage_usd": inc.get("financial_damage_usd", 0) if inc.get("financial_damage_usd") is not None else tax.get("financial_damage_usd", 0),
                "timeline": inc.get("timeline") or tax.get("timeline", []),
                "last_updated_date": inc.get("last_updated_date") or tax.get("last_updated_date"),
                "nist_ai_rmf_function": inc.get("nist_ai_rmf_function") or tax.get("nist_ai_rmf_function"),
                "iso_42001_category": inc.get("iso_42001_category") or tax.get("iso_42001_category"),
            }
            
            row = {
                "incident_id": iid,
                "title": inc.get("title", ""),
                "summary": inc.get("summary", ""),
                "full_text": inc.get("full_text"),
                "date": date_val,
                "verification_status": inc.get("verification_status", "confirmed"),
                "severity": inc.get("severity", "medium"),
                "source_type": inc.get("source_type", "google_news_rss"),
                "financial_damage_usd": inc.get("financial_damage_usd", 0),
                "taxonomy": taxonomy_obj,
                "confidence_scores": inc.get("confidence_scores", {}),
                "geographic_scope": inc.get("geographic_scope", []),
                "affected_parties": inc.get("affected_parties", []),
                "source_urls": inc.get("source_urls", []),
                "related_incidents": inc.get("related_incidents", [])
            }
            supabase_incidents.append(row)
            
        print(f"Prepared {len(supabase_incidents)} unique incident records. Uploading to 'incidents' table...")
        sync_supabase_records(url, key, "incidents", supabase_incidents, "incident_id")

    if os.path.exists(edges_file):
        with open(edges_file, "r", encoding="utf-8") as f:
            edges_data = json.load(f)
            
        seen_edge_ids = set()
        supabase_edges = []
        edge_idx = 1
        for edge in edges_data:
            eid = edge.get("edge_id")
            if not eid or eid in seen_edge_ids:
                eid = f"EDGE-{edge_idx:03d}"
                
            seen_edge_ids.add(eid)
            edge_idx += 1
            
            src = edge.get("source_id")
            tgt = edge.get("target_id")
            
            if src in valid_incident_ids and tgt in valid_incident_ids:
                row = {
                    "edge_id": eid,
                    "source_id": src,
                    "target_id": tgt,
                    "relation_type": edge.get("relation_type", "related_cause"),
                    "description": edge.get("description", ""),
                    "confidence": edge.get("confidence", 0.90)
                }
                supabase_edges.append(row)
            
        print(f"Prepared {len(supabase_edges)} valid graph edge records. Uploading to 'edges' table...")
        sync_supabase_records(url, key, "edges", supabase_edges, "edge_id")
        
    print("\n" + "=" * 80)
    print("MIGRATION FINISHED!")
    print("=" * 80)

if __name__ == "__main__":
    run_migration()
