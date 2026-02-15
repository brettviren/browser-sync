def main():
    #!/usr/bin/env -S uv run --script
    # -*- python -*-
    # /// script
    # requires-python = ">=3.12"
    # dependencies = [
    #     "watchdog",
    #     "click",
    # ]
    # ///
    
    # live_preview.py
    import time
    import click
    import webbrowser
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import sys
    import os
    from urllib.parse import urlparse
    
    # --- Global State for SSE ---
    # Stores active SSE connections for the 'push' command
    sse_connections = []
    sse_lock = threading.Lock()
    
    # JavaScript content for polling (used by 'start' command)
    BROWSER_SYNC_JS_POLL = """
    (function() {
        const signalFile = '.reload_signal';
        let lastModified = 0;
    
        function checkReloadSignal() {
            fetch(signalFile, { cache: 'no-store' })
                .then(response => {
                    if (response.ok) {
                        return response.text();
                    }
                    throw new Error('Signal file not found or inaccessible');
                })
                .then(content => {
                    const currentModified = parseFloat(content.trim());
                    if (lastModified === 0) {
                        lastModified = currentModified;
                    } else if (currentModified > lastModified) {
                        console.log('Reload signal received. Refreshing...');
                        window.location.reload();
                    }
                })
                .catch(error => {
                    // console.error('Error checking reload signal:', error);
                })
                .finally(() => {
                    setTimeout(checkReloadSignal, 500); // Check every 500ms
                });
        }
    
        // Start checking after the document is fully loaded
        window.addEventListener('load', checkReloadSignal);
    })();
    """
    
    # JavaScript content for push (SSE) (used by 'push' command)
    BROWSER_SYNC_JS_PUSH = """
    (function() {
        if (window.EventSource) {
            const source = new EventSource('/events');
            source.onmessage = function(event) {
                if (event.data === 'reload') {
                    console.log('Push signal received. Refreshing...');
                    window.location.reload();
                }
            };
            source.onerror = function(error) {
                console.error('EventSource failed:', error);
                source.close();
            };
        } else {
            console.error('Server-Sent Events not supported by this browser.');
        }
    })();
    """
    
    def inject_script(html_content, script_content):
        """Injects the script content just before the closing </body> tag."""
        script_tag = f'<script>{script_content}</script>'
        
        # Try to inject before </body>
        if '</body>' in html_content:
            return html_content.replace('</body>', f'{script_tag}</body>', 1)
        
        # Fallback: inject at the end of the file
        return html_content + script_tag
    
    
    # --- Handlers for 'start' command (Polling) ---
    
    class RefreshHandler(FileSystemEventHandler):
        def on_modified(self, event):
            # We only care about HTML files triggering a refresh
            if event.src_path.endswith(".html"):
                print(f"File {event.src_path} changed, signaling refresh...")
                # We touch a hidden file to signal the browser
                with open(".reload_signal", "w") as f:
                    f.write(str(time.time()))
    
    def run_server(port):
        server = ThreadingHTTPServer(('localhost', port), SimpleHTTPRequestHandler)
        print(f"Serving at http://localhost:{port}")
        server.serve_forever()
    
    
    # --- Handlers for 'push' command (SSE) ---
    
    class PushRefreshHandler(FileSystemEventHandler):
        def __init__(self, target_file):
            super().__init__()
            self.target_file = os.path.abspath(target_file)
    
        def on_modified(self, event):
            if os.path.abspath(event.src_path) == self.target_file:
                print(f"Target file {os.path.basename(self.target_file)} changed, signaling refresh...")
                
                # Send reload signal to all connected clients
                with sse_lock:
                    for conn in sse_connections:
                        try:
                            conn.wfile.write(b"data: reload\n\n")
                            conn.wfile.flush()
                        except Exception as e:
                            # Connection likely closed
                            print(f"Error sending SSE data: {e}")
                    
                    # Filter out closed connections (we rely on exceptions above to detect closure)
                    # A more robust solution would involve tracking connection status better, 
                    # but for a simple CLI tool, this is often sufficient.
                    # We won't actively remove them here, relying on the next write attempt to fail.
    
    class PushRequestHandler(SimpleHTTPRequestHandler):
        def __init__(self, request, client_address, server, target_file, inject_js):
            self.target_file = target_file
            self.inject_js = inject_js
            super().__init__(request, client_address, server)
    
        def do_GET(self):
            parsed_path = urlparse(self.path)
            
            if parsed_path.path == '/events':
                self.handle_sse()
            elif parsed_path.path == '/' or parsed_path.path == f'/{os.path.basename(self.target_file)}':
                self.serve_target_file()
            else:
                # Fallback to default SimpleHTTPRequestHandler behavior for other files (like CSS/images)
                super().do_GET()
    
        def handle_sse(self):
            self.send_response(200)
            self.send_header('Content-type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self.end_headers()
    
            # Add connection to global list
            with sse_lock:
                sse_connections.append(self)
            
            # Keep the connection open indefinitely
            try:
                while True:
                    time.sleep(1)
            except Exception:
                pass # Connection closed by client
    
            # Remove connection from global list
            with sse_lock:
                if self in sse_connections:
                    sse_connections.remove(self)
    
        def serve_target_file(self):
            try:
                with open(self.target_file, 'r', encoding='utf-8') as f:
                    content = f.read()
                
                if self.inject_js:
                    content = inject_script(content, BROWSER_SYNC_JS_PUSH)
    
                self.send_response(200)
                self.send_header('Content-type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(content.encode('utf-8'))))
                self.end_headers()
                self.wfile.write(content.encode('utf-8'))
    
            except FileNotFoundError:
                self.send_error(404, "File Not Found: %s" % self.target_file)
            except Exception as e:
                self.send_error(500, f"Server Error: {e}")
    
    def run_push_server(port, target_file, inject_js):
        # Create a partial handler factory to pass arguments
        handler_factory = lambda *args, **kwargs: PushRequestHandler(*args, **kwargs, target_file=target_file, inject_js=inject_js)
        
        # We must change the current working directory to the directory containing the file
        # so that relative paths (like CSS/JS imports) still work, 
        # but we need to ensure the target_file path is absolute first.
        abs_target_file = os.path.abspath(target_file)
        target_dir = os.path.dirname(abs_target_file)
        
        # Temporarily change directory for the server
        original_cwd = os.getcwd()
        os.chdir(target_dir)
        
        try:
            server = ThreadingHTTPServer(('localhost', port), handler_factory)
            print(f"Serving {os.path.basename(target_file)} at http://localhost:{port}")
            server.serve_forever()
        finally:
            os.chdir(original_cwd)
    
    
    # --- CLI Commands ---
    
    @click.group()
    def cli():
        """Browser Synchronization Tool"""
        pass
    
    @cli.command()
    @click.option('-o', '--output', type=click.File('w'), default=sys.stdout, help='Output file path. Defaults to stdout.')
    @click.option('--kind', type=click.Choice(['poll', 'push'], case_sensitive=False), default='poll', help='Type of synchronization script to emit.')
    def javascript(output, kind):
        """Emits the required JavaScript code for browser synchronization."""
        if kind == 'poll':
            output.write(BROWSER_SYNC_JS_POLL)
        elif kind == 'push':
            output.write(BROWSER_SYNC_JS_PUSH)
    
    @cli.command()
    @click.option('--port', default=8000, help='Port to serve HTTP content on.', type=int)
    @click.option('--browser', is_flag=True, default=False, help='Open the server URL in the default web browser.')
    def start(port, browser):
        """Starts the browser synchronization server using file polling."""
        # Start the web server in a thread
        threading.Thread(target=run_server, args=(port,), daemon=True).start()
        
        if browser:
            url = f"http://localhost:{port}"
            print(f"Opening {url} in browser...")
            webbrowser.open(url)
        
        # Watch the directory
        event_handler = RefreshHandler()
        observer = Observer()
        # Watch the current directory for changes to HTML files
        observer.schedule(event_handler, path=".", recursive=False)
        observer.start()
        
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            observer.stop()
        observer.join()
    
    @cli.command()
    @click.argument('html_file', type=click.Path(exists=True, dir_okay=False))
    @click.option('--port', default=8000, help='Port to serve HTTP content on.', type=int)
    @click.option('--browser', is_flag=True, default=False, help='Open the server URL in the default web browser.')
    @click.option('--inject', is_flag=True, default=False, help='Inject the necessary push JavaScript into the HTML file before serving.')
    def push(html_file, port, browser, inject):
        """
        Serves a single HTML file and uses Server-Sent Events (SSE) 
        to push reload signals when the file updates.
        """
        
        # 1. Start the web server (SSE handler)
        server_thread = threading.Thread(
            target=run_push_server, 
            args=(port, html_file, inject), 
            daemon=True
        )
        server_thread.start()
        
        if browser:
            url = f"http://localhost:{port}"
            print(f"Opening {url} in browser...")
            webbrowser.open(url)
        
        # 2. Watch the specific file
        target_dir = os.path.dirname(os.path.abspath(html_file))
        event_handler = PushRefreshHandler(html_file)
        observer = Observer()
        # Watch the directory containing the file
        observer.schedule(event_handler, path=target_dir, recursive=False)
        observer.start()
        
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            observer.stop()
        observer.join()
    
    
    if __name__ == "__main__":
        cli()

if __name__ == '__main__':
    main()