"""
Trích xuất bản đồ nền địa hình AutoCAD (.dxf) + ảnh vệ tinh Google Maps
cho khu vực cục bộ theo khung A3 nằm ngang (420x297 mm, viewport 398x277 mm)
Hệ tọa độ: VN-2000 TP. Đà Nẵng (Kinh tuyến trục 107°45', múi 3°, k0 = 0.9999).
Tối ưu bộ nhớ (RAM < 512 MB) cho máy chủ Render Free.
"""

import gc
import math
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import overturemaps
import requests
from PIL import Image
from pyproj import CRS, Transformer
from shapely import wkb
from shapely.geometry import LineString, Polygon, MultiPolygon
from shapely.ops import unary_union
import ezdxf

CENTER_LAT = float(sys.argv[1].strip(",")) if len(sys.argv) > 1 else 16.005529
CENTER_LON = float(sys.argv[2].strip(",")) if len(sys.argv) > 2 else 108.136684
SCALE = int(sys.argv[3]) if len(sys.argv) > 3 else 1000

PAPER_W_MM, PAPER_H_MM = 420.0, 297.0
VIEW_W_MM, VIEW_H_MM = 398.0, 277.0
MARGIN_LEFT_MM, MARGIN_BOTTOM_MM = 12.0, 10.0

VIEW_W_M = VIEW_W_MM * SCALE / 1000.0
VIEW_H_M = VIEW_H_MM * SCALE / 1000.0

GRID_COLS = 3
GRID_ROWS = 3
MODEL_W_M = VIEW_W_M * GRID_COLS
MODEL_H_M = VIEW_H_M * GRID_ROWS

ZOOM_LEVEL = 18
SAT_SOURCE = "google"
IMG_OFFSET_X = 0.0
IMG_OFFSET_Y = 0.0
USE_DANANG_GIS = True
USE_OVERTURE = True
DANANG_ARCGIS_SERVICES = [
    ("https://thongtinquyhoachxaydung.danang.gov.vn/arcgis/rest/services/SoXayDung/DiaChinh/MapServer", "BN_GIAI_THUA"),
    ("https://thongtinquyhoachxaydung.danang.gov.vn/arcgis/rest/services/SoXayDung/MatBangPolygon_HienTrang/MapServer", "BN_HIEN_TRANG_DN"),
    ("https://thongtinquyhoachxaydung.danang.gov.vn/arcgis/rest/services/SoXayDung/QuyHoachDoThi/MapServer", "BN_QUY_HOACH_DN"),
    ("https://thongtinquyhoachxaydung.danang.gov.vn/arcgis/rest/services/SoXayDung/RanhGioiQHCT/MapServer", "BN_RANH_QHCT_DN"),
]
BLDG_OFFSET_X = 0.0
BLDG_OFFSET_Y = 0.0
ROAD_HALF_WIDTHS = {
    "motorway": 7.5,
    "trunk": 6.5,
    "primary": 6.0,
    "secondary": 5.0,
    "tertiary": 4.0,
    "residential": 3.5,
    "living_street": 2.5,
    "unclassified": 3.0,
    "service": 2.2,
    "track": 1.8,
}
DEFAULT_ROAD_HALF_WIDTH = 3.0
MAX_TILES = 80  # Tự hạ mức zoom nếu vùng khoanh quá rộng để tránh tràn 512MB RAM

CRS_WGS84 = CRS.from_epsg(4326)
CRS_VN2000_DANANG = CRS.from_proj4(
    "+proj=tmerc +lat_0=0 +lon_0=107.75 +k=0.9999 "
    "+x_0=500000 +y_0=0 +ellps=WGS84 "
    "+towgs84=-191.90441429,-39.30318279,-111.45032835,"
    "0.00928836,-0.01975479,0.00427372,0.252906278 "
    "+units=m +no_defs"
)

to_vn2000 = Transformer.from_crs(CRS_WGS84, CRS_VN2000_DANANG, always_xy=True)
to_wgs84 = Transformer.from_crs(CRS_VN2000_DANANG, CRS_WGS84, always_xy=True)


def deg2num(lat_deg: float, lon_deg: float, zoom: int):
    lat_rad = math.radians(lat_deg)
    n = 2.0 ** zoom
    xtile = (lon_deg + 180.0) / 360.0 * n
    ytile = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    return xtile, ytile


def fetch_satellite_tiles(min_lat, min_lon, max_lat, max_lon, zoom, out_jpg, source="google", log_fn=print):
    # Tự giảm zoom nếu tổng số mảnh vượt quá MAX_TILES để không bị tràn RAM trên Render Free
    eff_zoom = zoom
    while eff_zoom > 14:
        x_min_f, y_max_f = deg2num(min_lat, min_lon, eff_zoom)
        x_max_f, y_min_f = deg2num(max_lat, max_lon, eff_zoom)
        nx = int(math.floor(x_max_f)) - int(math.floor(x_min_f)) + 1
        ny = int(math.floor(y_max_f)) - int(math.floor(y_min_f)) + 1
        if nx * ny <= MAX_TILES:
            break
        eff_zoom -= 1
    if eff_zoom != zoom:
        log_fn(f"Vùng chọn rộng, tự điều chỉnh độ nét ảnh về Zoom {eff_zoom} để tối ưu bộ nhớ.")

    x_min_f, y_max_f = deg2num(min_lat, min_lon, eff_zoom)
    x_max_f, y_min_f = deg2num(max_lat, max_lon, eff_zoom)

    x0, x1 = int(math.floor(x_min_f)), int(math.floor(x_max_f))
    y0, y1 = int(math.floor(y_min_f)), int(math.floor(y_max_f))

    tile_size = 256
    canvas = Image.new("RGB", ((x1 - x0 + 1) * tile_size, (y1 - y0 + 1) * tile_size))
    headers = {"User-Agent": "Mozilla/5.0"}
    coords = [(tx, ty) for tx in range(x0, x1 + 1) for ty in range(y0, y1 + 1)]

    def download_one(item):
        tx, ty = item
        if source == "esri":
            url = f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{eff_zoom}/{ty}/{tx}"
        else:
            url = f"https://mt1.google.com/vt/lyrs=s&x={tx}&y={ty}&z={eff_zoom}"
        resp = requests.get(url, headers=headers, timeout=12)
        resp.raise_for_status()
        return tx, ty, resp.content

    with ThreadPoolExecutor(max_workers=4) as pool:
        for tx, ty, content in pool.map(download_one, coords):
            with Image.open(BytesIO(content)) as tile:
                canvas.paste(tile.convert("RGB"), ((tx - x0) * tile_size, (ty - y0) * tile_size))

    px_left = int(round((x_min_f - x0) * tile_size))
    px_right = int(round((x_max_f - x0) * tile_size))
    px_top = int(round((y_min_f - y0) * tile_size))
    px_bottom = int(round((y_max_f - y0) * tile_size))

    cropped = canvas.crop((px_left, px_top, px_right, px_bottom))
    size = cropped.size
    cropped.save(out_jpg, quality=90)
    cropped.close()
    canvas.close()
    del cropped, canvas
    gc.collect()
    return size


def setup_layers(doc):
    layers = [
        ("BN_KHUNG_A3", 7),
        ("BN_VIEWPORT_A3", 3),
        ("BN_GIAI_THUA", 96),
        ("BN_HIEN_TRANG_DN", 8),
        ("BN_QUY_HOACH_DN", 252),
        ("BN_RANH_QHCT_DN", 6),
        ("BN_MEP_DUONG", 8),
        ("BN_TIM_DUONG", 251),
        ("BN_NHA_CUA", 9),
        ("BN_THUY_HE", 140),
        ("BN_LUOI_DIEN", 1),
        ("BN_ANH_VE_TINH", 252),
    ]
    for name, color in layers:
        if name not in doc.layers:
            doc.layers.add(name, color=color)


def _arcgis_get_json(url, params, timeout=6):
    headers = {"User-Agent": "BanDoNenAutoCAD/1.0"}
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except requests.exceptions.SSLError:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        resp = requests.get(url, params=params, headers=headers, timeout=timeout, verify=False)
        resp.raise_for_status()
        return resp.json()


def fetch_danang_gis_to_dxf(msp, min_lon, min_lat, max_lon, max_lat, log_fn=print):
    envelope = f"{min_lon},{min_lat},{max_lon},{max_lat}"
    summary = {}
    for service_url, layer_name in DANANG_ARCGIS_SERVICES:
        count = 0
        try:
            meta = _arcgis_get_json(service_url, {"f": "json"}, timeout=5)
            if "error" in meta:
                summary[layer_name] = 0
                continue
            for lyr in meta.get("layers", []):
                if lyr.get("subLayerIds"):
                    continue
                lid = lyr["id"]
                q_params = {
                    "f": "json",
                    "geometry": envelope,
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                    "outSR": "4326",
                    "returnGeometry": "true",
                    "outFields": "",
                    "resultRecordCount": 1500,
                }
                data = _arcgis_get_json(f"{service_url}/{lid}/query", q_params, timeout=8)
                if "error" in data:
                    continue
                for feat in data.get("features", []):
                    geom = feat.get("geometry") or {}
                    for ring in geom.get("rings", []):
                        pts = [to_vn2000.transform(x, y) for x, y in ring]
                        if len(pts) >= 2:
                            msp.add_lwpolyline(pts, close=True, dxfattribs={"layer": layer_name})
                            count += 1
                    for path in geom.get("paths", []):
                        pts = [to_vn2000.transform(x, y) for x, y in path]
                        if len(pts) >= 2:
                            msp.add_lwpolyline(pts, close=False, dxfattribs={"layer": layer_name})
                            count += 1
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            log_fn(f"Cổng ArcGIS REST không phản hồi kịp ({exc}), bỏ qua nhanh để tiếp tục Overture.")
            break
        except Exception as exc:
            log_fn(f"Cảnh báo ArcGIS ({layer_name}): {exc}")
        summary[layer_name] = count
    log_fn(f"Thống kê ArcGIS REST: {summary}")
    gc.collect()


def geom_to_vn2000_rings(geom):
    if geom is None or geom.is_empty:
        return []
    gtype = geom.geom_type
    results = []
    if gtype == "Polygon":
        pts = [to_vn2000.transform(x, y) for x, y in geom.exterior.coords]
        if len(pts) >= 2:
            results.append((pts, True))
    elif gtype == "MultiPolygon":
        for poly in geom.geoms:
            pts = [to_vn2000.transform(x, y) for x, y in poly.exterior.coords]
            if len(pts) >= 2:
                results.append((pts, True))
    elif gtype == "LineString":
        pts = [to_vn2000.transform(x, y) for x, y in geom.coords]
        if len(pts) >= 2:
            results.append((pts, False))
    elif gtype == "MultiLineString":
        for line in geom.geoms:
            pts = [to_vn2000.transform(x, y) for x, y in line.coords]
            if len(pts) >= 2:
                results.append((pts, False))
    return results


def export_polygon_boundaries(msp, geom, layer):
    count = 0
    if geom is None or geom.is_empty:
        return 0
    polys = [geom] if isinstance(geom, Polygon) else (list(geom.geoms) if isinstance(geom, MultiPolygon) else [])
    for poly in polys:
        ext_pts = list(poly.exterior.coords)
        if len(ext_pts) >= 2:
            msp.add_lwpolyline(ext_pts, close=True, dxfattribs={"layer": layer})
            count += 1
        for interior in poly.interiors:
            int_pts = list(interior.coords)
            if len(int_pts) >= 2:
                msp.add_lwpolyline(int_pts, close=True, dxfattribs={"layer": layer})
                count += 1
    return count


def fetch_overture_to_dxf(msp, min_lon, min_lat, max_lon, max_lat, log_fn=print):
    """Đọc Overture theo từng batch để tiết kiệm tối đa RAM (< 512 MB trên Render Free)."""
    bbox = (min_lon, min_lat, max_lon, max_lat)
    counts = {"BN_NHA_CUA": 0, "BN_TIM_DUONG": 0, "BN_MEP_DUONG": 0, "BN_THUY_HE": 0}

    for otype, layer in [("building", "BN_NHA_CUA"), ("water", "BN_THUY_HE")]:
        try:
            reader = overturemaps.record_batch_reader(otype, bbox=bbox)
            ox = BLDG_OFFSET_X if layer == "BN_NHA_CUA" else 0.0
            oy = BLDG_OFFSET_Y if layer == "BN_NHA_CUA" else 0.0
            for batch in reader:
                if "geometry" not in batch.schema.names:
                    continue
                for geom_wkb in batch.column("geometry").to_pylist():
                    if not geom_wkb:
                        continue
                    geom = wkb.loads(geom_wkb)
                    for pts, closed in geom_to_vn2000_rings(geom):
                        shifted = [(x + ox, y + oy) for x, y in pts] if (ox or oy) else pts
                        msp.add_lwpolyline(shifted, close=closed, dxfattribs={"layer": layer})
                        counts[layer] += 1
                del batch
        except Exception as exc:
            log_fn(f"Cảnh báo Overture ({otype}): {exc}")
        gc.collect()

    road_buffers = []
    try:
        reader = overturemaps.record_batch_reader("segment", bbox=bbox)
        for batch in reader:
            names = batch.schema.names
            if "geometry" not in names:
                continue
            geoms = batch.column("geometry").to_pylist()
            classes = batch.column("class").to_pylist() if "class" in names else [None] * len(geoms)
            for geom_wkb, rclass in zip(geoms, classes):
                if not geom_wkb:
                    continue
                if rclass in ("footway", "path", "steps", "cycleway", "pedestrian"):
                    continue
                geom = wkb.loads(geom_wkb)
                half_w = ROAD_HALF_WIDTHS.get(rclass, DEFAULT_ROAD_HALF_WIDTH)
                for pts, _ in geom_to_vn2000_rings(geom):
                    if len(pts) < 2:
                        continue
                    msp.add_lwpolyline(pts, close=False, dxfattribs={"layer": "BN_TIM_DUONG"})
                    counts["BN_TIM_DUONG"] += 1
                    road_buffers.append(LineString(pts).buffer(half_w, cap_style="flat", join_style="round"))
            del batch
    except Exception as exc:
        log_fn(f"Cảnh báo Overture (segment): {exc}")

    if road_buffers:
        merged_roads = unary_union(road_buffers)
        counts["BN_MEP_DUONG"] = export_polygon_boundaries(msp, merged_roads, "BN_MEP_DUONG")
        del road_buffers, merged_roads
    gc.collect()

    log_fn(f"Thống kê Overture Maps: {counts}")


def setup_a3_layout(doc, cx, cy, scale=SCALE):
    view_h_m = VIEW_H_MM * scale / 1000.0
    if "Layout1" in doc.layouts:
        doc.layouts.rename("Layout1", "A3_Ngang")
    psp = doc.layouts.get("A3_Ngang")
    psp.page_setup(size=(PAPER_W_MM, PAPER_H_MM), margins=(0, 0, 0, 0), units="mm")

    psp.add_lwpolyline(
        [(0, 0), (PAPER_W_MM, 0), (PAPER_W_MM, PAPER_H_MM), (0, PAPER_H_MM)],
        close=True,
        dxfattribs={"layer": "BN_KHUNG_A3"},
    )

    x0, y0 = MARGIN_LEFT_MM, MARGIN_BOTTOM_MM
    x1, y1 = x0 + VIEW_W_MM, y0 + VIEW_H_MM
    psp.add_lwpolyline(
        [(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
        close=True,
        dxfattribs={"layer": "BN_VIEWPORT_A3"},
    )

    vp = psp.add_viewport(
        center=(x0 + VIEW_W_MM / 2.0, y0 + VIEW_H_MM / 2.0),
        size=(VIEW_W_MM, VIEW_H_MM),
        view_center_point=(cx, cy),
        view_height=view_h_m,
        dxfattribs={"layer": "BN_VIEWPORT_A3"},
    )
    vp.dxf.status = 1


def export_ban_do_nen(
    center_lat=CENTER_LAT,
    center_lon=CENTER_LON,
    scale=SCALE,
    grid_cols=GRID_COLS,
    grid_rows=GRID_ROWS,
    bbox_wgs84=None,
    zoom_level=ZOOM_LEVEL,
    sat_source=SAT_SOURCE,
    use_satellite=True,
    use_danang_gis=USE_DANANG_GIS,
    use_overture=USE_OVERTURE,
    base_out_dir=".",
    log_fn=print,
):
    if bbox_wgs84 is not None:
        lat1, lon1, lat2, lon2 = bbox_wgs84
        lat_min_in, lat_max_in = min(lat1, lat2), max(lat1, lat2)
        lon_min_in, lon_max_in = min(lon1, lon2), max(lon1, lon2)
        mx_min, my_min = to_vn2000.transform(lon_min_in, lat_min_in)
        mx_max, my_max = to_vn2000.transform(lon_max_in, lat_max_in)
        cx, cy = (mx_min + mx_max) / 2.0, (my_min + my_max) / 2.0
        center_lon, center_lat = to_wgs84.transform(cx, cy)
        model_w_m, model_h_m = mx_max - mx_min, my_max - my_min
    else:
        view_w_m = VIEW_W_MM * scale / 1000.0
        view_h_m = VIEW_H_MM * scale / 1000.0
        model_w_m = view_w_m * grid_cols
        model_h_m = view_h_m * grid_rows
        cx, cy = to_vn2000.transform(center_lon, center_lat)
        mx_min, mx_max = cx - model_w_m / 2.0, cx + model_w_m / 2.0
        my_min, my_max = cy - model_h_m / 2.0, cy + model_h_m / 2.0

    coord_tag = f"{center_lat:.6f}_{center_lon:.6f}"
    out_dir = os.path.join(base_out_dir, f"output_{coord_tag}")
    os.makedirs(out_dir, exist_ok=True)

    lon_min, lat_min = to_wgs84.transform(mx_min, my_min)
    lon_max, lat_max = to_wgs84.transform(mx_max, my_max)

    log_fn(f"Tâm VN-2000 (X=Đông, Y=Bắc): {cx:.3f}, {cy:.3f}")
    log_fn(f"Phạm vi Model ({model_w_m:.0f} x {model_h_m:.0f} m)")

    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.M
    setup_layers(doc)
    msp = doc.modelspace()

    if use_satellite:
        img_name = f"nen_ve_tinh_{coord_tag}.jpg"
        img_path = os.path.join(out_dir, img_name)
        log_fn(f"Đang tải ảnh vệ tinh ({sat_source}, zoom {zoom_level})...")
        img_w, img_h = fetch_satellite_tiles(lat_min, lon_min, lat_max, lon_max, zoom_level, img_path, sat_source, log_fn=log_fn)
        log_fn(f"Đã tải ảnh vệ tinh: {img_name} ({img_w}x{img_h} px)")
        img_def = doc.add_image_def(filename=img_name, size_in_pixel=(img_w, img_h))
        msp.add_image(
            insert=(mx_min + IMG_OFFSET_X, my_min + IMG_OFFSET_Y),
            size_in_units=(model_w_m, model_h_m),
            image_def=img_def,
            dxfattribs={"layer": "BN_ANH_VE_TINH"},
        )

    msp.add_lwpolyline(
        [(mx_min, my_min), (mx_max, my_min), (mx_max, my_max), (mx_min, my_max)],
        close=True,
        dxfattribs={"layer": "BN_KHUNG_A3"},
    )

    setup_a3_layout(doc, cx, cy, scale=scale)

    if use_danang_gis:
        log_fn("Đang truy vấn ArcGIS REST...")
        fetch_danang_gis_to_dxf(msp, lon_min, lat_min, lon_max, lat_max, log_fn=log_fn)

    if use_overture:
        log_fn("Đang kéo dữ liệu Overture Maps...")
        fetch_overture_to_dxf(msp, lon_min, lat_min, lon_max, lat_max, log_fn=log_fn)

    dxf_path = os.path.join(out_dir, f"ban_do_nen_{coord_tag}_1_{scale}.dxf")
    doc.saveas(dxf_path)
    del doc
    gc.collect()
    log_fn(f"Hoàn tất! Đã xuất DXF: {dxf_path}")
    return os.path.abspath(dxf_path), os.path.abspath(out_dir)


def main():
    export_ban_do_nen(
        center_lat=CENTER_LAT,
        center_lon=CENTER_LON,
        scale=SCALE,
        grid_cols=GRID_COLS,
        grid_rows=GRID_ROWS,
        zoom_level=ZOOM_LEVEL,
        sat_source=SAT_SOURCE,
        use_satellite=True,
        use_danang_gis=USE_DANANG_GIS,
        use_overture=USE_OVERTURE,
    )


if __name__ == "__main__":
    main()
