"""
Web App nội bộ Xuất Bản Đồ Nền AutoCAD (VN-2000 Đà Nẵng)
Không cần cài thêm framework web — dùng sẵn http.server của Python.
Hỗ trợ cả máy cá nhân (localhost:8080) và chia sẻ cho đồng nghiệp trong mạng LAN.
"""

import json
import os
import shutil
import socket
import tempfile
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tao_ban_do_nen_a3 as core

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_HTML = os.path.join(BASE_DIR, "index.html")
PORT = int(os.environ.get("PORT", "8080"))


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class WebHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(INDEX_HTML, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_error(404, "Not Found")

    def do_POST(self):
        if self.path != "/api/export":
            self.send_error(404, "Not Found")
            return

        tmp_dir = tempfile.mkdtemp(prefix="bando_web_")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))

            bbox = payload.get("bbox") if payload.get("mode") == "draw" else None
            dxf_path, out_dir = core.export_ban_do_nen(
                center_lat=float(payload.get("center_lat", 16.005529)),
                center_lon=float(payload.get("center_lon", 108.136684)),
                scale=int(payload.get("scale", 1000)),
                grid_cols=int(payload.get("grid_cols", 3)),
                grid_rows=int(payload.get("grid_rows", 3)),
                bbox_wgs84=tuple(bbox) if bbox else None,
                zoom_level=int(payload.get("zoom_level", 18)),
                sat_source=str(payload.get("sat_source", "google")),
                use_satellite=bool(payload.get("use_satellite", True)),
                use_danang_gis=bool(payload.get("use_danang_gis", True)),
                use_overture=bool(payload.get("use_overture", True)),
                base_out_dir=tmp_dir,
                log_fn=print,
            )

            zip_name = os.path.basename(dxf_path).replace(".dxf", ".zip")
            zip_path = os.path.join(tmp_dir, zip_name)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for fname in os.listdir(out_dir):
                    zf.write(os.path.join(out_dir, fname), arcname=fname)

            with open(zip_path, "rb") as f:
                zip_bytes = f.read()

            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{zip_name}"')
            self.send_header("Content-Length", str(len(zip_bytes)))
            self.end_headers()
            self.wfile.write(zip_bytes)
        except Exception as exc:
            err = str(exc).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def log_message(self, fmt, *args):
        print(f"[WEB] {self.address_string()} - {fmt % args}")


def main():
    lan_ip = get_lan_ip()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), WebHandler)
    print("=" * 64)
    print("  WEB APP XUẤT BẢN ĐỒ NỀN AUTOCAD (VN-2000 ĐÀ NẴNG)")
    print(f"  - Mở trên máy bạn:             http://localhost:{PORT}")
    print(f"  - Chia sẻ cho đồng nghiệp LAN: http://{lan_ip}:{PORT}")
    print("  (Giữ cửa sổ này mở khi đang dùng; bấm Ctrl+C để tắt)")
    print("=" * 64)
    if not os.environ.get("SPACE_ID") and not os.environ.get("HEADLESS"):
        webbrowser.open(f"http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã tắt Web App.")
        server.server_close()


if __name__ == "__main__":
    main()
