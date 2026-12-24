#!/usr/bin/env python3
from http.server import HTTPServer, BaseHTTPRequestHandler
import subprocess

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/shutdown':
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'Shutting down...')
            subprocess.Popen(['shutdown', '-h', 'now'])
        elif self.path == '/reboot':
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'Rebooting...')
            subprocess.Popen(['reboot'])
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # suppress logs

HTTPServer(('0.0.0.0', 9999), Handler).serve_forever()
