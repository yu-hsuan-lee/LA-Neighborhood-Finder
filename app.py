# app.py — Neighborhood Finder (LA-first + communities + Google hint + Multi-ZIP, light-blue style)
import os, re, json, io, zipfile, pathlib, requests
import streamlit as st
from streamlit_folium import st_folium
import folium
import geopandas as gpd
from shapely.geometry import Point, mapping
import pgeocode
import pandas as pd
from io import StringIO

st.set_page_config(page_title="Neighborhood Finder", layout="wide")

# ---------------- Config / secrets ----------------
GOOGLE_API_KEY = 'AIzaSyAFCf4oqLi7_AyF08Gf_lc66yqEOmM3O74'

# Leaflet default-ish light blue polygon style
LIGHT_BLUE = "#3388ff"
FILL_OPACITY = 0.22
BORDER_WEIGHT = 2

# ---------------- Helpers ----------------
def arcgis_query_url(layer_url: str) -> str:
    layer_url = layer_url.rstrip("/")
    if layer_url.endswith(("/FeatureServer", "/MapServer")):
        layer_url = layer_url + "/0"
    return layer_url + "/query"

def arcgis_layer_to_geojson(layer_url: str, out_path: pathlib.Path, where="1=1", batch_size=2000):
    url = arcgis_query_url(layer_url)
    params = {"where": where, "outFields": "*", "returnGeometry": "true",
              "f": "geojson", "outSR": "4326", "resultRecordCount": batch_size, "resultOffset": 0}
    features = []; fc_template = None
    while True:
        r = requests.get(url, params=params, timeout=60); r.raise_for_status()
        chunk = r.json()
        if fc_template is None:
            fc_template = {k: v for k, v in chunk.items() if k != "features"}
        feats = chunk.get("features", [])
        features.extend(feats)
        if len(feats) < batch_size: break
        params["resultOffset"] += batch_size
    fc = {"type": "FeatureCollection", **(fc_template or {}), "features": features}
    out_path.write_text(json.dumps(fc))
    return out_path

def normalize_zip_any(s) -> str | None:
    if s is None: return None
    m = re.search(r'(\d{5})', str(s))
    return m.group(1) if m else None

# ---------------- Data bootstrap ----------------
DATA_DIR = pathlib.Path("data"); DATA_DIR.mkdir(exist_ok=True)

# City of LA neighborhoods (Mapping L.A.)
LA_TIMES_FS = "https://services5.arcgis.com/7nsPwEMP38bSkCjy/arcgis/rest/services/LA_Times_Neighborhoods/FeatureServer/0"
la_times_path = DATA_DIR / "la_times_neighborhoods.geojson"
if not la_times_path.exists():
    arcgis_layer_to_geojson(LA_TIMES_FS, la_times_path)
la_nbhd = gpd.read_file(la_times_path).to_crs(4326)

# Census places (cities) – California
CA_PLACES_ZIP = DATA_DIR / "tl_2024_06_place.zip"
CA_PLACES_DIR = DATA_DIR / "tl_2024_06_place"
CA_PLACES_GPKG = DATA_DIR / "ca_places.gpkg"
if not CA_PLACES_GPKG.exists():
    if not CA_PLACES_ZIP.exists():
        url = "https://www2.census.gov/geo/tiger/TIGER2024/PLACE/tl_2024_06_place.zip"
        r = requests.get(url, timeout=120); r.raise_for_status()
        CA_PLACES_ZIP.write_bytes(r.content)
    if not CA_PLACES_DIR.exists():
        CA_PLACES_DIR.mkdir(exist_ok=True)
        with zipfile.ZipFile(CA_PLACES_ZIP, "r") as zf:
            zf.extractall(CA_PLACES_DIR)
    ca_places = gpd.read_file(str(CA_PLACES_DIR)).to_crs(4326)[["GEOID","NAME","geometry"]]
    ca_places.to_file(CA_PLACES_GPKG, layer="places", driver="GPKG")
la_cities = gpd.read_file(CA_PLACES_GPKG, layer="places").to_crs(4326)

# Optional LA County “communities” layer
COMMUNITIES_PATH = DATA_DIR / "la_county_communities.geojson"
communities = None
if COMMUNITIES_PATH.exists():
    try:
        tmp = gpd.read_file(COMMUNITIES_PATH).to_crs(4326)
        keep = [c for c in ["NAME","COMMUNITY","COMM_NAME","LABEL","geometry"] if c in tmp.columns]
        if "geometry" not in keep: keep.append("geometry")
        communities = tmp[keep]
    except Exception as e:
        communities = None
        st.sidebar.warning(f"Couldn't read {COMMUNITIES_PATH.name}: {e}")

# ---------------- Core polygon lookup ----------------
def find_feature(lat: float, lng: float):
    """Returns ('mapping_la'|'community'|'city', row) or (None, None)."""
    pt = gpd.GeoDataFrame(index=[0], geometry=[Point(lng, lat)], crs=4326)

    hit_nbhd = gpd.sjoin(pt, la_nbhd, how="left", predicate="within")
    if hit_nbhd.index_right.notna().any():
        row = la_nbhd.iloc[int(hit_nbhd.index_right.dropna().iloc[0])]
        return ("mapping_la", row)

    if communities is not None:
        hit_comm = gpd.sjoin(pt, communities, how="left", predicate="within")
        if hit_comm.index_right.notna().any():
            row = communities.iloc[int(hit_comm.index_right.dropna().iloc[0])]
            return ("community", row)

    hit_city = gpd.sjoin(pt, la_cities, how="left", predicate="within")
    if hit_city.index_right.notna().any():
        row = la_cities.iloc[int(hit_city.index_right.dropna().iloc[0])]
        return ("city", row)

    return (None, None)

# ---------------- Geocoding helpers ----------------
zipgeo = pgeocode.Nominatim('us')

def latlng_from_zip(zipish):
    z5 = normalize_zip_any(zipish)
    if not z5: return (None, None)
    rec = zipgeo.query_postal_code(z5)
    if pd.isna(rec.latitude) or pd.isna(rec.longitude): return (None, None)
    return (float(rec.latitude), float(rec.longitude))

def address_to_latlng(address: str):
    if not GOOGLE_API_KEY: return (None, None)
    url = "https://maps.googleapis.com/maps/api/geocode/json"
    r = requests.get(url, params={"address": address, "key": GOOGLE_API_KEY}, timeout=30)
    js = r.json()
    if js.get("status") == "OK" and js.get("results"):
        loc = js["results"][0]["geometry"]["location"]
        return float(loc["lat"]), float(loc["lng"])
    return (None, None)

def reverse_geocode_neighborhood(lat: float, lng: float):
    if not GOOGLE_API_KEY: return {}
    url = "https://maps.googleapis.com/maps/api/geocode/json"
    params = {"latlng": f"{lat},{lng}", "key": GOOGLE_API_KEY, "result_type": "neighborhood|sublocality|political"}
    r = requests.get(url, params=params, timeout=30)
    js = r.json()
    if js.get("status") != "OK" or not js.get("results"): return {}
    best = {"neighborhood": None, "sublocality": None, "locality": None}
    for res in js["results"]:
        for comp in res.get("address_components", []):
            t = set(comp.get("types", [])); name = comp.get("long_name")
            if not best["neighborhood"] and ("neighborhood" in t or "sublocality_level_1" in t): best["neighborhood"] = name
            if not best["sublocality"] and ("sublocality" in t or "sublocality_level_1" in t): best["sublocality"] = name
            if not best["locality"] and ("locality" in t or "postal_town" in t): best["locality"] = name
    return best

# ---------------- Multi-ZIP helpers ----------------
def parse_zip_list(text: str) -> list[str]:
    if not text: return []
    raw = re.split(r'[,\n\r\t ]+', text.strip())
    zips = []
    for token in raw:
        m = re.search(r'(\d{5})', token)
        if m: zips.append(m.group(1))
    seen = set(); out = []
    for z in zips:
        if z not in seen:
            seen.add(z); out.append(z)
    return out

def lookup_zip_record(z: str, include_google_hint: bool):
    lat, lng = latlng_from_zip(z)
    if lat is None:
        return {"zip": z, "lat": None, "lng": None, "label_type": None, "label_name": None, "google_hint": None}
    layer, feat = find_feature(lat, lng)
    if layer == "mapping_la":
        label = feat.get("name") or feat.get("NAME") or "Unknown Neighborhood"
    elif layer == "community":
        label = feat.get("NAME") or feat.get("COMMUNITY") or feat.get("COMM_NAME") or "Unknown Community"
    elif layer == "city":
        label = feat.get("NAME", "Unknown City")
    else:
        label = None
    g_hint = None
    if include_google_hint and GOOGLE_API_KEY:
        g = reverse_geocode_neighborhood(lat, lng)
        g_hint = g.get("neighborhood") or g.get("sublocality") or g.get("locality")
    return {"zip": z, "lat": lat, "lng": lng, "label_type": layer, "label_name": label, "google_hint": g_hint}

# ---------------- Export helpers (LA County ZIP DB) ----------------
@st.cache_data(show_spinner=False)
def get_la_county_zip_rows():
    df = zipgeo._data.copy()
    df = df[(df["country_code"]=="US") & (df["state_code"]=="CA")
            & (df["county_name"].fillna("").str.lower()=="los angeles")
            & (df["postal_code"].str.len()==5)
            & df["latitude"].notna() & df["longitude"].notna()].copy()
    df = df[["postal_code","place_name","state_code","county_name","latitude","longitude"]]
    df = df.rename(columns={"postal_code":"zip","place_name":"place_name","state_code":"state",
                            "county_name":"county","latitude":"lat","longitude":"lng"})
    df["lat"] = df["lat"].astype(float); df["lng"] = df["lng"].astype(float)
    return df.reset_index(drop=True)

def best_label_for_point(lat, lng):
    layer, feat = find_feature(lat, lng)
    if layer == "mapping_la":
        label = feat.get("name") or feat.get("NAME") or "Unknown Neighborhood"
    elif layer == "community":
        label = feat.get("NAME") or feat.get("COMMUNITY") or feat.get("COMM_NAME") or "Unknown Community"
    elif layer == "city":
        label = feat.get("NAME", "Unknown City")
    else:
        label = None
    return layer, label

def build_la_zip_dataset(include_google_hint: bool):
    base = get_la_county_zip_rows()
    out_rows = []
    prog = st.progress(0, text="Building LA County ZIP database…")
    total = len(base)
    for i, row in base.iterrows():
        lat = float(row["lat"]); lng = float(row["lng"])
        layer, label = best_label_for_point(lat, lng)
        g_hint = None
        if include_google_hint and GOOGLE_API_KEY:
            g = reverse_geocode_neighborhood(lat, lng)
            g_hint = g.get("neighborhood") or g.get("sublocality") or g.get("locality")
        out_rows.append({"zip": row["zip"], "lat": lat, "lng": lng,
                         "label_type": layer, "label_name": label, "google_hint": g_hint})
        if (i+1) % 5 == 0 or i == total-1:
            prog.progress((i+1)/total)
    prog.empty()
    return pd.DataFrame(out_rows).sort_values("zip").reset_index(drop=True)

# ============================= UI =============================
st.title("Neighborhood Finder (LA-first)")

tab_single, tab_ziplist, tab_export = st.tabs(["Single Search", "ZIP List", "Export"])

# ---- Single Search ----
with tab_single:
    c1, c2 = st.columns([1,3], gap="large")
    with c1:
        mode = st.radio("Search by:", ["ZIP Code", "Address", "Lat/Lng"], index=0)
        lat = lng = None
        if mode == "ZIP Code":
            z = st.text_input("ZIP Code (5 or ZIP+4)", value="90026")
            if z:
                lat, lng = latlng_from_zip(z)
                if lat is None: st.warning("Enter a valid 5-digit ZIP or ZIP+4 (e.g., 90004-3878).")
        elif mode == "Address":
            addr = st.text_input("Address", placeholder="1632 Bellevue Ave, Los Angeles, CA 90026")
            if addr:
                lat, lng = address_to_latlng(addr)
                if lat is None: st.info("Set GOOGLE_API_KEY to enable address geocoding.")
        else:
            lat = st.number_input("Latitude", value=34.0901, format="%.7f")
            lng = st.number_input("Longitude", value=-118.2606, format="%.7f")
        show_google_hint = st.checkbox("Show Google 'neighborhood' hint", value=True)
        zoom = st.slider("Map zoom", 8, 18, 13)

    with c2:
        # OpenStreetMap tiles for the classic look
        m = folium.Map(location=[34.05, -118.24], zoom_start=zoom, control_scale=True, tiles="OpenStreetMap")
        info_box = st.empty()

        if lat is not None and lng is not None:
            layer, feat = find_feature(lat, lng)
            folium.Marker([lat, lng], tooltip="Query point").add_to(m)

            if layer and feat is not None and feat.geometry is not None:
                gj = folium.GeoJson(
                    data=mapping(feat.geometry),
                    name="Match",
                    style_function=lambda _s: {"color": LIGHT_BLUE, "fillColor": LIGHT_BLUE,
                                               "fillOpacity": FILL_OPACITY, "weight": BORDER_WEIGHT},
                    tooltip=f"{'Neighborhood' if layer=='mapping_la' else ('Community' if layer=='community' else 'City')}: "
                            f"{feat.get('name', feat.get('NAME', feat.get('COMMUNITY','Unknown')))}"
                ); gj.add_to(m)
                try: m.fit_bounds(gj.get_bounds(), padding=(30, 30))
                except Exception: pass

            lines = []
            if layer == "mapping_la":
                name = feat.get("name") or feat.get("NAME") or "Unknown Neighborhood"
                lines.append(f"**Neighborhood (Mapping L.A.):** {name}")
            elif layer == "community":
                nm = feat.get("NAME") or feat.get("COMMUNITY") or feat.get("COMM_NAME") or "Unknown Community"
                lines.append(f"**Community (County):** {nm}")
            elif layer == "city":
                city_name = feat.get("NAME", "Unknown City")
                lines.append(f"**City (Census ‘place’):** {city_name}")
            else:
                lines.append("**No neighborhood/city match found.**")

            if show_google_hint and GOOGLE_API_KEY:
                g = reverse_geocode_neighborhood(lat, lng)
                g_label = g.get("neighborhood") or g.get("sublocality") or g.get("locality")
                lines.append(f"*Google neighborhood hint:* {g_label or '(none)'}")

            (info_box.success if layer=="mapping_la" else info_box.info if layer in {"community","city"} else info_box.warning)(
                "  \n".join(lines)
            )

        folium.LayerControl(collapsed=False).add_to(m)
        st_folium(m, use_container_width=True)

# ---- ZIP List ----
with tab_ziplist:
    c1, c2 = st.columns([1,3], gap="large")

    with c1:
        zlist_text = st.text_area(
            "Enter ZIPs or ZIP+4 (comma/newline separated)",
            value="90012, 90007, 90018",
            height=140,
        )
        include_google_multi = st.checkbox("Include Google hint for each ZIP (uses API quota)", value=False)
        show_markers = st.checkbox("Show centroid markers", value=False)
        run_multi = st.button("Lookup ZIPs", type="primary")

    with c2:
        m2 = folium.Map(location=[34.05, -118.24], zoom_start=11, control_scale=True, tiles="OpenStreetMap")

        if run_multi:
            zips = parse_zip_list(zlist_text)
            if not zips:
                st.warning("No valid ZIPs found. Add 5-digit ZIPs or ZIP+4.")
            else:
                with st.spinner(f"Looking up {len(zips)} ZIPs…"):
                    rows = [lookup_zip_record(z, include_google_multi) for z in zips]
                    df_multi = pd.DataFrame(rows)
                st.session_state["df_multi"] = df_multi

        df_multi = st.session_state.get("df_multi")
        if isinstance(df_multi, pd.DataFrame) and not df_multi.empty:
            # Download + table
            buf = StringIO(); df_multi.to_csv(buf, index=False)
            st.download_button("Download ZIP results CSV",
                               data=buf.getvalue().encode("utf-8"),
                               file_name="zip_results.csv", mime="text/csv",
                               key="ziplist_download_top")
            st.dataframe(df_multi, use_container_width=True, height=260)

            # Draw ALL polygons in the same light-blue style
            fg_polys = folium.FeatureGroup(name="Neighborhood polygons", show=True)
            all_bounds = []
            for _, r in df_multi.dropna(subset=["lat", "lng"]).iterrows():
                layer, feat = find_feature(float(r["lat"]), float(r["lng"]))
                if not (layer and feat is not None and feat.geometry is not None):
                    continue
                nm = feat.get("name", feat.get("NAME", feat.get("COMMUNITY", "Unknown")))
                gj = folium.GeoJson(
                    mapping(feat.geometry),
                    name=f"{r['zip']} — {nm}",
                    style_function=lambda _s: {"color": LIGHT_BLUE, "fillColor": LIGHT_BLUE,
                                               "fillOpacity": FILL_OPACITY, "weight": BORDER_WEIGHT},
                    tooltip=f"{r['zip']} — {('Neighborhood' if layer=='mapping_la' else ('Community' if layer=='community' else 'City'))}: {nm}",
                )
                gj.add_to(fg_polys)
                try:
                    b = gj.get_bounds(); all_bounds.extend(b)
                except Exception:
                    pass
            fg_polys.add_to(m2)

            # Optional centroid markers
            if show_markers:
                pts = df_multi[["lat","lng","zip","label_name","label_type","google_hint"]].dropna()
                fg_pts = folium.FeatureGroup(name="ZIP markers", show=True)
                for _, r in pts.iterrows():
                    pop = (
                        f"<b>ZIP {r['zip']}</b><br>"
                        f"{(r['label_type'] or '').title()}: {r['label_name'] or ''}<br>"
                        f"{'Google: ' + str(r['google_hint']) if pd.notna(r['google_hint']) and r['google_hint'] else ''}"
                    )
                    folium.CircleMarker([r["lat"], r["lng"]], radius=5, tooltip=pop, popup=pop).add_to(fg_pts)
                fg_pts.add_to(m2)

            # Focus ZIP (emphasize outline only)
            options = list(df_multi["zip"].astype(str))
            focus_zip = st.selectbox("Focus ZIP (emphasize outline):", options, index=0)
            f_lat, f_lng = latlng_from_zip(focus_zip)
            if f_lat is not None:
                layer_f, feat_f = find_feature(f_lat, f_lng)
                if layer_f and feat_f is not None and feat_f.geometry is not None:
                    nm_f = feat_f.get("name", feat_f.get("NAME", feat_f.get("COMMUNITY", "Unknown")))
                    folium.GeoJson(
                        mapping(feat_f.geometry),
                        name=f"Selected {focus_zip}",
                        style_function=lambda _s: {"color": "#111", "fillOpacity": 0, "weight": 4},
                        tooltip=f"{('Neighborhood' if layer_f=='mapping_la' else ('Community' if layer_f=='community' else 'City'))}: {nm_f}",
                    ).add_to(m2)

            if all_bounds:
                try: m2.fit_bounds(all_bounds, padding=(20, 20))
                except Exception: pass

        folium.LayerControl(collapsed=False).add_to(m2)
        st_folium(m2, use_container_width=True)

    st.markdown("### 📂 Upload CSV for ZIP + ZIP4 Lookup")
    uploaded_csv = st.file_uploader("Upload CSV with 'contact_zip_code' and optional 'contact_zip4_code' columns", type=["csv"])

    if uploaded_csv is not None:
        df_in = pd.read_csv(uploaded_csv, dtype=str)

        # Ensure required column exists
        if "contact_zip_code" not in df_in.columns:
            st.error("CSV must have a column named 'contact_zip_code'.")
        else:
            rows_out = []
            for _, row in df_in.iterrows():
                z = str(row["contact_zip_code"]).strip()

                if "contact_zip4_code" in df_in.columns and pd.notna(row["contact_zip4_code"]):
                    # Normalize ZIP+4: e.g. 90012 + 1234 -> 90012-1234
                    z_full = f"{z[:5]}-{str(row['contact_zip4_code']).zfill(4)}"
                else:
                    z_full = z

                lat, lng = latlng_from_zip(z_full)
                layer, feat = find_feature(lat, lng) if lat is not None else (None, None)

                neighborhood = None
                source = None
                if layer and feat is not None:
                    if layer == "mapping_la":
                        neighborhood = feat.get("name") or feat.get("NAME")
                        source = "mapping_la"
                    elif layer == "community":
                        neighborhood = feat.get("NAME") or feat.get("COMMUNITY") or feat.get("COMM_NAME")
                        source = "community"
                    elif layer == "city":
                        neighborhood = feat.get("NAME")
                        source = "city"
                else:
                    # fallback: Google neighborhood hint
                    g = reverse_geocode_neighborhood(lat, lng) if (lat and lng) else {}
                    neighborhood = g.get("neighborhood") or g.get("sublocality") or g.get("locality")
                    source = "google_hint" if neighborhood else None

                rows_out.append({
                    **row.to_dict(),
                    "neighborhood_suggested": neighborhood,
                    "source": source
                })

            df_out = pd.DataFrame(rows_out)

            st.dataframe(df_out, use_container_width=True, height=300)

            # Download enriched CSV
            out_buf = StringIO(); df_out.to_csv(out_buf, index=False)
            st.download_button("⬇️ Download Enriched CSV",
                               data=out_buf.getvalue().encode("utf-8"),
                               file_name="neighborhood_enriched.csv",
                               mime="text/csv")

# ---- Export ----
with tab_export:
    st.write("Build a table of every LA County ZIP with centroid lat/lng, your best label (Mapping LA → Community → City), and an optional Google hint.")
    inc_google = st.checkbox("Include Google neighborhood hint (uses API quota)", value=False, key="exp_google")
    if st.button("Build ZIP database", type="primary", key="exp_build"):
        with st.spinner("Crunching ZIPs…"):
            df_export = build_la_zip_dataset(include_google_hint=inc_google)
        st.session_state["df_export"] = df_export
        st.success(f"Built {len(df_export)} ZIP rows.")
    if "df_export" in st.session_state:
        st.dataframe(st.session_state["df_export"].head(20), use_container_width=True)
        csv_buf = StringIO(); st.session_state["df_export"].to_csv(csv_buf, index=False)
        st.download_button("Download CSV", data=csv_buf.getvalue().encode("utf-8"),
                           file_name="la_county_zip_neighborhoods.csv", mime="text/csv", key="exp_download")
