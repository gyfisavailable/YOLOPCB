"""Serve the bundled interface without relying on a console (pythonw.exe)."""
import logging
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


class InterfaceRequestHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        # The stdlib handler writes to sys.stderr, which is None under pythonw.
        # Logging happens before response headers, so that exception aborts every request.
        logging.getLogger(__name__).info('UI HTTP %s - %s', self.address_string(), format % args)


class InterfaceServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        logging.getLogger(__name__).exception('UI HTTP request failed: %s', client_address)


def create_ui_server(directory):
    return InterfaceServer(('127.0.0.1', 0), partial(InterfaceRequestHandler, directory=str(directory)))
