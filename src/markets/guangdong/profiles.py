"""Guangdong customer attributes come from published settlement snapshots."""

from . import store, weather_weights


def directory(connection, source, cutoff):
    revision = source["revision"]
    release = store.published_profile_release(connection, cutoff, revision)
    rows = connection.execute("""
        SELECT n.user_code, n.company_name, p.city, p.city_basis, p.city_confidence, p.district,
               p.industry, p.industry_basis, p.credit_code, p.credit_code_status, p.credit_code_basis
        FROM settlement_user_names n LEFT JOIN profile_entries p
          ON p.electricity_user_code = n.user_code AND p.release_id = %s
        WHERE n.snapshot_id = %s ORDER BY n.user_code COLLATE "C"
    """, (release["release_id"] if release else None, source["snapshot_id"])).fetchall()
    return release, rows


def model_directory(connection, source, cutoff, roster):
    release, rows = directory(connection, source, cutoff)
    city_ids = {name: code for code, name in weather_weights.CITY_NAMES.items()}
    return (release or {}).get("release_id"), {
        r["user_code"]: (r["company_name"], r["city"], city_ids.get(r["city"])) for r in rows
    }
