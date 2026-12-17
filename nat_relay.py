"""NAT relay for Windows (also works on Linux).

Listens on one interface (IP + port) and relays UDP and TCP traffic to a
target address through another local interface. The source IP seen by the
target is the egress interface IP, and replies from the target are relayed
back to the original client.
"""

import argparse
import json
import logging
import os
import socket
import selectors
import sys
import threading
import time

LOG = logging.getLogger("nat_relay")

DEFAULT_UDP_IDLE_TIMEOUT = 120.0
BUFFER_SIZE = 65535


class RelayError(Exception):
    pass


def open_listen_socket(proto, ip, port):
    sock_type = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
    sock = socket.socket(socket.AF_INET, sock_type)
    if proto == "tcp":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((ip, port))
    except OSError as exc:
        sock.close()
        raise RelayError(
            f"impossible d'ecouter sur {ip}:{port} ({proto.upper()}) : {exc}. "
            "Verifiez que cette IP appartient bien a une interface locale."
        ) from exc
    if proto == "tcp":
        sock.listen(128)
    return sock


def open_egress_socket(proto, egress_ip):
    sock_type = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
    sock = socket.socket(socket.AF_INET, sock_type)
    try:
        sock.bind((egress_ip, 0))
    except OSError as exc:
        sock.close()
        raise RelayError(
            f"impossible de sortir via {egress_ip} : {exc}. "
            "L'IP de sortie doit etre celle d'une interface locale."
        ) from exc
    return sock


class UdpRelay:
    """Relays UDP datagrams, keeping one upstream socket per client so
    replies from the target are sent back to the right client."""

    def __init__(self, listen_ip, listen_port, egress_ip, target, stop_event,
                 idle_timeout=DEFAULT_UDP_IDLE_TIMEOUT):
        self.egress_ip = egress_ip
        self.target = target
        self.stop_event = stop_event
        self.idle_timeout = idle_timeout
        self.listen_sock = open_listen_socket("udp", listen_ip, listen_port)
        self.listen_sock.settimeout(0.5)
        self.sel = selectors.DefaultSelector()
        self.lock = threading.Lock()
        self.flows = {}
        self.threads = [
            threading.Thread(target=self._listen_loop, name="udp-listen", daemon=True),
            threading.Thread(target=self._reply_loop, name="udp-reply", daemon=True),
            threading.Thread(target=self._reap_loop, name="udp-reap", daemon=True),
        ]

    def start(self):
        for thread in self.threads:
            thread.start()

    def _listen_loop(self):
        while not self.stop_event.is_set():
            try:
                data, client = self.listen_sock.recvfrom(BUFFER_SIZE)
            except socket.timeout:
                continue
            except OSError:
                if self.stop_event.is_set():
                    return
                LOG.exception("erreur sur le socket d'ecoute UDP")
                continue
            try:
                self._forward(data, client)
            except RelayError as exc:
                LOG.error("%s", exc)
            except OSError:
                LOG.exception("echec d'envoi vers la cible %s", self.target)

    def _forward(self, data, client):
        upstream = self._get_flow(client)
        upstream.sendto(data, self.target)

    def _get_flow(self, client):
        now = time.monotonic()
        with self.lock:
            entry = self.flows.get(client)
            if entry is not None:
                entry[1] = now
                return entry[0]
        sock = open_egress_socket("udp", self.egress_ip)
        sock.setblocking(False)
        with self.lock:
            self.flows[client] = [sock, now]
        self.sel.register(sock, selectors.EVENT_READ, data=client)
        LOG.info("nouveau flux UDP %s -> %s (sortie %s)", client, self.target, self.egress_ip)
        return sock

    def _reply_loop(self):
        while not self.stop_event.is_set():
            try:
                events = self.sel.select(timeout=0.5)
            except OSError:
                if self.stop_event.is_set():
                    return
                continue
            for key, _ in events:
                data, _addr = key.fileobj.recvfrom(BUFFER_SIZE)
                client = key.data
                try:
                    self.listen_sock.sendto(data, client)
                except OSError:
                    LOG.debug("client %s injoignable pour la reponse", client)

    def _reap_loop(self):
        while not self.stop_event.is_set():
            self.stop_event.wait(10)
            if self.stop_event.is_set():
                return
            now = time.monotonic()
            expired = []
            with self.lock:
                for client, (sock, last_seen) in list(self.flows.items()):
                    if now - last_seen > self.idle_timeout:
                        expired.append((client, sock))
                        del self.flows[client]
            for client, sock in expired:
                try:
                    self.sel.unregister(sock)
                except (KeyError, ValueError, OSError):
                    pass
                sock.close()
                LOG.info("flux UDP %s expire", client)

    def shutdown(self):
        with self.lock:
            sockets = [entry[0] for entry in self.flows.values()]
            self.flows.clear()
        for sock in sockets:
            try:
                self.sel.unregister(sock)
            except (KeyError, ValueError, OSError):
                pass
            try:
                sock.close()
            except OSError:
                pass
        self.sel.close()
        try:
            self.listen_sock.close()
        except OSError:
            pass


class TcpRelay:
    """Relays TCP connections: accepts a client on the listen interface and
    opens the upstream connection bound to the egress interface IP."""

    CONNECT_TIMEOUT = 10.0

    def __init__(self, listen_ip, listen_port, egress_ip, target, stop_event):
        self.egress_ip = egress_ip
        self.target = target
        self.stop_event = stop_event
        self.listen_sock = open_listen_socket("tcp", listen_ip, listen_port)
        self.listen_sock.settimeout(0.5)
        self.threads = [
            threading.Thread(target=self._accept_loop, name="tcp-accept", daemon=True)
        ]

    def start(self):
        for thread in self.threads:
            thread.start()

    def _accept_loop(self):
        while not self.stop_event.is_set():
            try:
                client, client_addr = self.listen_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stop_event.is_set():
                    return
                LOG.exception("erreur sur le socket d'ecoute TCP")
                continue
            LOG.info("connexion TCP %s -> %s (sortie %s)",
                     client_addr, self.target, self.egress_ip)
            threading.Thread(
                target=self._handle_client, args=(client,), daemon=True
            ).start()

    def _handle_client(self, client):
        upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            upstream.bind((self.egress_ip, 0))
            upstream.settimeout(self.CONNECT_TIMEOUT)
            upstream.connect(self.target)
            upstream.settimeout(None)
        except OSError as exc:
            LOG.error("echec de connexion vers %s via %s : %s",
                      self.target, self.egress_ip, exc)
            client.close()
            upstream.close()
            return
        to_target = threading.Thread(
            target=self._pump, args=(client, upstream), daemon=True)
        to_client = threading.Thread(
            target=self._pump, args=(upstream, client), daemon=True)
        to_target.start()
        to_client.start()
        to_target.join()
        to_client.join()
        for sock in (client, upstream):
            try:
                sock.close()
            except OSError:
                pass

    @staticmethod
    def _pump(src, dst):
        try:
            while True:
                data = src.recv(BUFFER_SIZE)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def shutdown(self):
        try:
            self.listen_sock.close()
        except OSError:
            pass


def load_config(path=None):
    if path is None:
        env_path = os.environ.get("NAT_RELAY_CONFIG")
        if env_path:
            path = env_path
        else:
            candidate = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "nat_relay.json")
            path = candidate if os.path.exists(candidate) else None
    if path is None:
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Relais NAT UDP/TCP : ecoute sur une interface/port et "
                    "retransmet via une interface de sortie (IP source reecrite).")
    parser.add_argument("--config", help="fichier de configuration JSON")
    parser.add_argument("--listen-ip", help="IP locale d'ecoute")
    parser.add_argument("--listen-port", type=int, help="port d'ecoute")
    parser.add_argument("--egress-ip", help="IP de l'interface de sortie")
    parser.add_argument("--target-ip", help="IP de destination")
    parser.add_argument("--target-port", type=int, help="port de destination")
    parser.add_argument("--protocols", default="udp,tcp",
                        help="protocoles a relayer : udp, tcp ou udp,tcp")
    parser.add_argument("--udp-idle-timeout", type=float,
                        default=DEFAULT_UDP_IDLE_TIMEOUT,
                        help="duree (s) d'inactivite avant fermeture d'un flux UDP")
    parser.add_argument("--log-file", help="fichier de log (en plus de la console)")
    parser.add_argument("--verbose", action="store_true", help="logs DEBUG")
    return parser


def resolve_config(args):
    config = load_config(args.config)
    overrides = {
        "listen_ip": args.listen_ip,
        "listen_port": args.listen_port,
        "egress_ip": args.egress_ip,
        "target_ip": args.target_ip,
        "target_port": args.target_port,
        "protocols": args.protocols,
        "udp_idle_timeout": args.udp_idle_timeout,
        "log_file": args.log_file,
        "verbose": args.verbose,
    }
    for key, value in overrides.items():
        if value is not None:
            config[key] = value
    required = ["listen_ip", "listen_port", "egress_ip", "target_ip", "target_port"]
    missing = [key for key in required if not config.get(key)]
    if missing:
        raise RelayError(
            "parametres manquants : " + ", ".join(missing)
            + " (via --config ou options en ligne de commande)")
    protocols = [p.strip().lower() for p in str(config["protocols"]).split(",")]
    unknown = [p for p in protocols if p not in ("udp", "tcp")]
    if unknown:
        raise RelayError("protocoles inconnus : " + ", ".join(unknown))
    config["protocol_list"] = protocols
    return config


def setup_logging(config):
    handlers = [logging.StreamHandler(sys.stderr)]
    if config.get("log_file"):
        handlers.append(logging.FileHandler(config["log_file"], encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if config.get("verbose") else logging.INFO,
        format="%(asctime)s %(levelname)s %(threadName)s %(message)s",
        handlers=handlers)


def create_relays(config, stop_event):
    relays = []
    common = (config["listen_ip"], config["listen_port"], config["egress_ip"],
              (config["target_ip"], config["target_port"]), stop_event)
    for proto in config["protocol_list"]:
        if proto == "udp":
            relays.append(UdpRelay(*common,
                                   idle_timeout=config.get(
                                       "udp_idle_timeout",
                                       DEFAULT_UDP_IDLE_TIMEOUT)))
        else:
            relays.append(TcpRelay(*common))
    return relays


def run_until_stop(config, stop_event):
    """Starts the relays and blocks until stop_event is set (or Ctrl+C)."""
    setup_logging(config)
    relays = create_relays(config, stop_event)
    for relay in relays:
        relay.start()
    LOG.info("relais actif : %s:%s [%s] -> %s:%s via %s",
             config["listen_ip"], config["listen_port"],
             "/".join(config["protocol_list"]).upper(),
             config["target_ip"], config["target_port"], config["egress_ip"])
    try:
        while not stop_event.is_set():
            stop_event.wait(1)
    except KeyboardInterrupt:
        pass
    finally:
        LOG.info("arret du relais")
        for relay in relays:
            relay.shutdown()


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    try:
        config = resolve_config(args)
    except RelayError as exc:
        print(f"Erreur de configuration : {exc}", file=sys.stderr)
        return 2
    stop_event = threading.Event()
    try:
        run_until_stop(config, stop_event)
    except RelayError as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
