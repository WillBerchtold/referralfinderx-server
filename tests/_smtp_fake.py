"""A tiny SMTP server on 127.0.0.1 for the mail tests -- no network beyond
this machine. It speaks just enough SMTP for `smtplib`: EHLO, AUTH PLAIN,
MAIL, RCPT, DATA and QUIT, and it can refuse a recipient or the login. It
does not offer STARTTLS, so the tests can prove a client that requires
encryption stops there."""
import base64
import socketserver
import threading


class _Handler(socketserver.StreamRequestHandler):
    def reply(self, line):
        self.wfile.write(line.encode() + b"\r\n")
        self.wfile.flush()

    def handle(self):
        server = self.server
        session = {"commands": [], "data": None, "auth": None, "mail_from": None, "rcpt": []}
        server.sessions.append(session)
        self.reply("220 fake.example ESMTP")
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            verb = line.split(" ", 1)[0].upper()
            session["commands"].append(verb)
            if verb == "EHLO":
                self.reply("250-fake.example")
                if server.offer_auth:
                    self.reply("250-AUTH PLAIN")
                self.reply("250 8BITMIME")
            elif verb == "AUTH":
                parts = line.split()
                token = parts[2] if len(parts) > 2 else ""
                _, user, password = base64.b64decode(token).decode().split("\0")
                session["auth"] = (user, password)
                if server.refuse_login:
                    self.reply("535 5.7.8 Authentication failed")
                else:
                    self.reply("235 2.7.0 Accepted")
            elif verb == "MAIL":
                session["mail_from"] = line
                self.reply("250 OK")
            elif verb == "RCPT":
                session["rcpt"].append(line)
                if server.refuse_recipient:
                    self.reply("550 5.1.1 No such user")
                else:
                    self.reply("250 OK")
            elif verb == "DATA":
                self.reply("354 End data with <CR><LF>.<CR><LF>")
                chunks = []
                while True:
                    row = self.rfile.readline()
                    if row in (b".\r\n", b""):
                        break
                    chunks.append(row[1:] if row.startswith(b"..") else row)
                session["data"] = b"".join(chunks).decode("utf-8", "replace")
                self.reply("250 OK queued")
            elif verb == "QUIT":
                self.reply("221 Bye")
                return
            else:
                self.reply("250 OK")


class FakeSmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, *, offer_auth=True, refuse_login=False, refuse_recipient=False):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.offer_auth, self.refuse_login, self.refuse_recipient = offer_auth, refuse_login, refuse_recipient
        self.sessions = []
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def port(self):
        return self.server_address[1]

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5)
        return False

    @property
    def delivered(self):
        return [s for s in self.sessions if s["data"] is not None]
