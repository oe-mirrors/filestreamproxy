#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-only
"""DVB-C transcoding for the GigaBlue UHD UE 4K, with a loopback test mode."""

import argparse
from contextlib import closing, contextmanager, suppress
import errno
import fcntl
import http.client
import http.server
import itertools
import os
import pathlib
import re
import select
import socket
import threading
import time

PACKET_SIZE = 188
BLOCK = PACKET_SIZE * 128
SERVICE_REF_PATTERN = re.compile(r"1:0:[0-9a-fA-F]+(?::[0-9a-fA-F]+){7}:")
VIDEO_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24, 0xEA}
AUDIO_TYPES = {0x03, 0x04, 0x06, 0x0F, 0x11, 0x81, 0x8A}
MAX_DISCOVERY_PACKETS = 32768
STARTUP_RETRY_DELAY_MS = 200
TRANSIENT_STARTUP_ERRNOS = {
    errno.EAGAIN,
    errno.EBUSY,
    errno.ECONNABORTED,
    errno.ECONNREFUSED,
    errno.ECONNRESET,
    errno.EINTR,
    errno.ETIMEDOUT,
}
STOCK_PROXY = "/usr/bin/transtreamproxy"
ENCODER_LOCK = "/var/run/gigablue-pmt-proxy.lock"
PROTECTED_SETTINGS = {
    "config.openwebif.auth",
    "config.openwebif.auth_for_streaming",
    "config.streaming.authentication",
    "config.parentalcontrol.configured",
    "config.parentalcontrol.servicepinactive",
}

class RetryableStartupError(RuntimeError):
    pass


def retryable_startup(error):
    return (isinstance(error, (RetryableStartupError, TimeoutError,
                               http.client.IncompleteRead, http.client.RemoteDisconnected))
            or isinstance(error, OSError) and error.errno in TRANSIENT_STARTUP_ERRNOS)


def watch_disconnect(connection):
    poll = select.poll()
    flags = select.POLLHUP | select.POLLERR | getattr(select, "POLLRDHUP", 0)
    poll.register(connection, flags)
    return poll


@contextmanager
def open_upstream(service_ref):
    with closing(http.client.HTTPConnection("127.0.0.1", 8001, timeout=4)) as connection:
        connection.request("GET", "/" + service_ref, headers={"Connection": "close"})
        # Retain the socket so cleanup can interrupt a blocked feeder read.
        sock = connection.sock
        with connection.getresponse() as upstream:
            if upstream.status != 200:
                message = f"Upstream returned HTTP {upstream.status}"
                if upstream.status in (408, 429, 500, 502, 503, 504):
                    raise RetryableStartupError(message)
                raise RuntimeError(message)
            yield upstream, sock


def packet_pid(packet):
    return ((packet[1] & 31) << 8) | packet[2]

def mpeg_crc(section):
    crc = 0xFFFFFFFF
    for byte in section:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    return crc

def section_payload(packet):
    if not packet[3] & 0x10:
        return b""
    offset = 5 + packet[4] if packet[3] & 0x20 else 4
    return packet[offset:]

class SectionReader:
    """Reassemble PSI sections on one PID, including pointer-field continuations."""

    def __init__(self):
        self.pending = bytearray()
        self.counter = None

    def feed(self, packet):
        payload = section_payload(packet)
        if not payload:
            return
        counter = packet[3] & 15
        if self.counter is not None:
            if counter == self.counter:
                return
            if counter != (self.counter + 1) & 15:
                self.pending.clear()
        self.counter = counter
        if packet[1] & 0x40:
            pointer = payload[0]
            if pointer >= len(payload):
                self.pending.clear()
                return
            if self.pending:
                self.pending.extend(payload[1:1 + pointer])
                yield from self.completed()
            self.pending = bytearray(payload[1 + pointer:])
        elif self.pending:
            self.pending.extend(payload)
        yield from self.completed()

    def completed(self):
        while len(self.pending) >= 3:
            if self.pending[0] == 0xFF:
                self.pending.clear()
                return
            length = 3 + (((self.pending[1] & 15) << 8) | self.pending[2])
            if not 8 <= length <= 1024:
                self.pending.clear()
                return
            if len(self.pending) < length:
                return
            section = bytes(self.pending[:length])
            del self.pending[:length]
            if section[5] & 1 and mpeg_crc(section) == 0:
                yield section

def discover_service(incoming, service_id):
    pat_reader = SectionReader()
    pmt_reader = SectionReader()
    pmt_pid = None
    prefix = []
    for packet in itertools.islice(incoming, MAX_DISCOVERY_PACKETS):
        prefix.append(packet)
        pid = packet_pid(packet)
        if pid == 0:
            for section in pat_reader.feed(packet):
                if section[0] != 0:
                    continue
                for offset in range(8, len(section) - 7, 4):
                    if int.from_bytes(section[offset:offset + 2], "big") == service_id:
                        candidate = int.from_bytes(section[offset + 2:offset + 4], "big") & 0x1FFF
                        if candidate != pmt_pid:
                            pmt_pid = candidate
                            pmt_reader = SectionReader()
                        break
        elif pid == pmt_pid:
            for section in pmt_reader.feed(packet):
                if len(section) >= 16 and section[0] == 2 and int.from_bytes(section[3:5], "big") == service_id:
                    return prefix, pmt_pid, section
    raise ValueError(f"No valid PMT found for service {service_id:#06x}")

def describes_selected_program(packet, service_id):
    if not packet[1] & 0x40:
        return False
    payload = section_payload(packet)
    if not payload:
        return False
    offset = 1 + payload[0]
    return (len(payload) >= offset + 5 and payload[offset] == 2
            and int.from_bytes(payload[offset + 3:offset + 5], "big") == service_id)

def make_pmt(section):
    result = bytearray(section[:12])
    result[5:8] = bytes([0xC1, 0, 0])
    result[10:12] = bytes([0xF0, 0])
    offset = 12 + (((section[10] & 15) << 8) | section[11])
    video = audio = None
    while offset + 5 <= len(section) - 4:
        size = ((section[offset + 3] & 15) << 8) | section[offset + 4]
        entry = bytearray(section[offset:offset + 5 + size])
        if len(entry) != 5 + size:
            raise ValueError("Invalid elementary-stream descriptor length")
        offset += len(entry)
        if video is None and entry[0] in VIDEO_TYPES:
            video = entry
        elif audio is None and entry[0] in AUDIO_TYPES:
            # DVB private data is audio only when its descriptors identify AC-3 or DTS.
            if entry[0] == 0x06:
                descriptor = 5
                while descriptor + 2 <= len(entry):
                    if entry[descriptor] in (0x6A, 0x7B):
                        break
                    descriptor += 2 + entry[descriptor + 1]
                else:
                    continue
            if entry[0] == 4:
                entry[0] = 3
            audio = entry
    if video is None or audio is None:
        raise ValueError("PMT has no supported video and audio pair")
    result.extend(video)
    result.extend(audio)
    if len(result) > 179:
        raise ValueError("Selected audio and video must fit in one PMT packet")
    section_length = len(result) + 1
    result[1] = (result[1] & 0xF0) | (section_length >> 8)
    result[2] = section_length & 255
    return (bytes(result) + mpeg_crc(result).to_bytes(4, "big"),
            int.from_bytes(video[1:3], "big") & 0x1FFF,
            int.from_bytes(audio[1:3], "big") & 0x1FFF,
            int.from_bytes(section[8:10], "big") & 0x1FFF)

def packets(upstream):
    while True:
        chunk = upstream.read(BLOCK)
        if not chunk:
            return
        if len(chunk) % PACKET_SIZE:
            raise ValueError("Upstream ended in a partial TS packet")
        for offset in range(0, len(chunk), PACKET_SIZE):
            packet = chunk[offset:offset + PACKET_SIZE]
            if packet[0] != 0x47:
                raise ValueError("Lost TS sync")
            yield packet

def encode_attempt(handler, service_ref, rewrite, start_mode, seconds, startup_timeout):
    service_id = int(service_ref.split(":")[3], 16)
    with open_upstream(service_ref) as (upstream, upstream_socket):
        incoming = packets(upstream)
        prefix, pmt_pid, section = discover_service(incoming, service_id)
        replacement, video_pid, audio_pid, pcr_pid = make_pmt(section)
        input_pids = {0, pmt_pid, video_pid, audio_pid, pcr_pid} - {0x1FFF}
        print(f"service {service_id:#x}: PMT {pmt_pid:#x}, video {video_pid:#x}, "
              f"audio {audio_pid:#x}, PCR {pcr_pid:#x}", flush=True)
        stats = {"input": 0, "output": 0, "pmt_rewrites": 0, "input_tei": 0,
                 "input_scrambled": 0, "input_av_counter_gaps": 0}
        stop = threading.Event()
        pumping = threading.Event()
        feed_finished = threading.Event()
        errors = []
        start_entering = threading.Event()
        start_caller = threading.get_native_id()
        wait_channel = pathlib.Path(f"/proc/self/task/{start_caller}/wchan")
        first_write = []
        fd = os.open("/dev/bcm_enc0", os.O_RDWR | os.O_NONBLOCK)

        def feed():
            poll = select.poll()
            poll.register(fd, select.POLLOUT)
            pending = bytearray()
            pmt_counter = 0
            av_counters = {}
            try:
                if start_mode == "gated":
                    if not start_entering.wait(2) or stop.wait(0.10):
                        return
                    print("input gate release; start caller wait channel", wait_channel.read_text().strip(),
                          flush=True)
                for packet in itertools.chain(prefix, incoming):
                    if stop.is_set():
                        return
                    pid = packet_pid(packet)
                    if pid not in input_pids:
                        continue
                    if pid in (video_pid, audio_pid):
                        stats["input_tei"] += bool(packet[1] & 0x80)
                        stats["input_scrambled"] += bool(packet[3] & 0xC0)
                        if packet[3] & 0x10:
                            counter = packet[3] & 15
                            previous = av_counters.get(pid)
                            discontinuity = (packet[3] & 0x20 and packet[4] and packet[5] & 0x80)
                            if previous is not None and not discontinuity and counter not in (previous, (previous + 1) & 15):
                                stats["input_av_counter_gaps"] += 1
                            av_counters[pid] = counter
                    if rewrite and pid == pmt_pid:
                        if rewrite == "selected" and not describes_selected_program(packet, service_id):
                            continue
                        packet = bytes([0x47, 0x40 | (pmt_pid >> 8), pmt_pid & 255,
                                        0x10 | pmt_counter, 0]) + replacement + b"\xff" * (183 - len(replacement))
                        pmt_counter = (pmt_counter + 1) & 15
                        stats["pmt_rewrites"] += 1
                    pending.extend(packet)
                    if len(pending) < BLOCK:
                        continue
                    while pending and not stop.is_set():
                        if not any(events & select.POLLOUT for _, events in poll.poll(100)):
                            continue
                        try:
                            written = os.write(fd, pending)
                        except BlockingIOError:
                            continue
                        if written % PACKET_SIZE:
                            raise RuntimeError(f"Driver accepted a partial packet ({written} bytes)")
                        del pending[:written]
                        stats["input"] += written
                        if written and not first_write:
                            first_write.append(time.monotonic())
                            pumping.set()
            except Exception as error:
                if not stop.is_set():
                    errors.append(error)
            finally:
                feed_finished.set()
                pumping.set()

        worker = threading.Thread(target=feed)
        started = False
        try:
            for cmd, val in ((11, video_pid), (12, audio_pid), (13, pmt_pid)):
                fcntl.ioctl(fd, cmd, val)
            if start_mode != "before":
                worker.start()
                if start_mode == "prefill":
                    if not pumping.wait(5):
                        raise RetryableStartupError("Encoder input did not begin")
                    if errors:
                        raise errors[0]
                    if not first_write:
                        return False
            start = time.monotonic()
            start_entering.set()
            result = fcntl.ioctl(fd, 100, 0)
            started = True
            if start_mode == "before":
                worker.start()
            print("start ioctl", result, "duration", round(time.monotonic() - start, 3),
                  "PMT bytes", len(section), "to", len(replacement) if rewrite else len(section), flush=True)
            reader = select.poll()
            reader.register(fd, select.POLLIN)
            client = watch_disconnect(handler.connection)
            deadline = time.monotonic() + startup_timeout
            while (time.monotonic() < deadline and (seconds != 14 or stats["output"] < 188 * 4096)
                   and not feed_finished.is_set()):
                if client.poll(0):
                    break
                for _, flags in reader.poll(80):
                    if flags & select.POLLIN:
                        try:
                            data = os.read(fd, BLOCK)
                        except BlockingIOError:
                            continue
                        if data:
                            if not stats["output"]:
                                if len(data) < 188 or data[0] != 0x47:
                                    raise RetryableStartupError("Encoder output did not begin with a TS packet")
                                handler.stream_started = True
                                handler.send_response(200)
                                handler.send_header("Content-Type", "video/MP2T")
                                handler.send_header("Connection", "close")
                                handler.end_headers()
                                deadline = time.monotonic() + seconds if seconds else float("inf")
                            handler.wfile.write(data)
                            stats["output"] += len(data)
            if errors:
                raise errors[0]
            return bool(stats["output"])
        finally:
            stop.set()
            try:
                if worker.ident is not None:
                    with suppress(OSError):
                        upstream_socket.shutdown(socket.SHUT_RDWR)
                    worker.join()
                if started:
                    fcntl.ioctl(fd, 200, 0)
            finally:
                os.close(fd)
            first = (round(first_write[0] - start, 3) if first_write and "start" in locals() else None)
            print("rewrite", rewrite, "start", start_mode, stats, "first write from start", first,
                  "errors", errors, flush=True)

def is_cable_service(service_ref):
    fields = service_ref.split(":")
    target = tuple(int(fields[i], 16) for i in (6, 4, 5))
    with open("/etc/enigma2/lamedb", encoding="utf-8", errors="replace") as records:
        in_transponders = False
        for line in records:
            line = line.strip()
            if line == "transponders":
                in_transponders = True
                continue
            if line == "end" and in_transponders:
                break
            if not in_transponders or not re.fullmatch(r"[0-9a-fA-F]+(?::[0-9a-fA-F]+){2}", line):
                continue
            if tuple(int(part, 16) for part in line.split(":")) == target:
                return next(records, "").lstrip().startswith("c ")
    return False

def streaming_is_protected():
    with open("/etc/enigma2/settings", encoding="utf-8", errors="replace") as settings:
        for line in settings:
            key, _, value = line.strip().lower().partition("=")
            if key in PROTECTED_SETTINGS and value not in ("false", "0", "off", "no"):
                return True
    return False

def acquire_encoder(lock, connection, timeout=8):
    """Allow the previous stream time to finish releasing the encoder."""
    disconnect = watch_disconnect(connection)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if disconnect.poll(min(100, max(1, int(remaining * 1000)))):
                return None

def make_handler(rewrite, start_mode, seconds, attempts, startup_timeout, inetd=False):
    class Handler(http.server.BaseHTTPRequestHandler):
        stream_started = False

        def do_GET(self):
            service_ref = self.path.removeprefix("/")
            if not self.path.startswith("/") or not SERVICE_REF_PATTERN.fullmatch(service_ref):
                self.send_error(404)
                return
            if inetd:
                try:
                    if streaming_is_protected():
                        self.send_error(403, "Protected streaming is unavailable on this endpoint")
                        return
                    if not is_cable_service(service_ref):
                        self.send_error(501, "Only live DVB-C services are supported")
                        return
                except (OSError, ValueError):
                    self.send_error(503, "Receiver service settings are unavailable")
                    return
            with open(ENCODER_LOCK, "a") as lock:
                acquired = acquire_encoder(lock, self.connection)
                if acquired is None:
                    return
                if not acquired:
                    self.send_error(503, "Transcoding encoder is already in use")
                    return
                disconnect = watch_disconnect(self.connection)
                for attempt in range(1, attempts + 1):
                    if disconnect.poll(0):
                        return
                    print("encoder attempt", attempt, flush=True)
                    try:
                        if encode_attempt(self, service_ref, rewrite, start_mode, seconds, startup_timeout):
                            return
                    except (OSError, http.client.HTTPException, RuntimeError, ValueError) as error:
                        self.log_error("Transcoding setup failed: %s", error)
                        if self.stream_started or disconnect.poll(0):
                            return
                        if not retryable_startup(error):
                            self.send_error(503, "Transcoding setup failed")
                            return
                    if attempt < attempts and disconnect.poll(STARTUP_RETRY_DELAY_MS):
                        return
                if disconnect.poll(0):
                    return
            self.send_error(503, "Encoder produced no transport stream")
    return Handler

def should_use_stock(connection):
    # Inspect the request without consuming input that the stock proxy may need.
    connection.settimeout(5)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        request = connection.recv(16384, socket.MSG_PEEK)
        if b"\r\n\r\n" in request or b"\n\n" in request:
            break
        if not request or len(request) >= 16384:
            return True
        time.sleep(0.02)
    else:
        return True
    headers = request.splitlines()
    result = re.fullmatch(rb"GET /([^ ]+) HTTP/1\.[01]", headers[0])
    if not result or any(line.lower().startswith(b"authorization:") for line in headers[1:]):
        return True
    ref = result[1].decode("ascii", errors="replace")
    return (not SERVICE_REF_PATTERN.fullmatch(ref)
            or streaming_is_protected()
            or not is_cable_service(ref))

def serve_inetd(handler):
    with socket.socket(fileno=os.dup(0)) as connection:
        try:
            fallback = should_use_stock(connection)
        except (OSError, ValueError):
            fallback = True
        connection.setblocking(True)
        if fallback:
            os.execv(STOCK_PROXY, [STOCK_PROXY])
        # inetd attaches both stdout and stderr to the client socket.
        with open(os.devnull, "wb") as quiet:
            os.dup2(quiet.fileno(), 1)
            os.dup2(quiet.fileno(), 2)
        connection.settimeout(10)
        handler(connection, connection.getpeername(), None)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--inetd", action="store_true", help="Serve one connection handed off by inetd")
    parser.add_argument("--rewrite", choices=("all", "selected", "none"), default="selected")
    parser.add_argument("--start", choices=("prefill", "concurrent", "before", "gated"), default="concurrent")
    parser.add_argument("--seconds", type=int, metavar="5–300", default=None,
                        help="Test duration. With inetd, omit for continuous streaming.")
    parser.add_argument("--attempts", type=int, choices=range(1, 9), default=6)
    parser.add_argument("--startup-timeout", type=int, choices=range(1, 16), default=4)
    args = parser.parse_args()
    if args.seconds is not None and not 5 <= args.seconds <= 300:
        parser.error("--seconds must be between 5 and 300")
    seconds = args.seconds if args.seconds is not None else (0 if args.inetd else 14)
    handler = make_handler(None if args.rewrite == "none" else args.rewrite, args.start,
                           seconds, args.attempts, args.startup_timeout, inetd=args.inetd)
    if args.inetd:
        serve_inetd(handler)
        return
    with http.server.HTTPServer(("127.0.0.1", 0), handler) as server:
        server.timeout = 20
        print(server.server_port, flush=True)
        server.handle_request()

if __name__ == "__main__":
    main()
