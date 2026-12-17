# NAT-Application

Service NAT : relais UDP/TCP entre deux interfaces (Windows)

Service Python qui écoute sur une interface locale (IP + port), et
retransmet le trafic UDP et TCP vers une destination en passant par une
autre interface locale. L'IP source vue par la destination est celle de
l'interface de sortie (NAT transparent) : les réponses sont relayées
automatiquement vers le client d'origine.

Fonctionne en Python standard uniquement (aucune dépendance pour le
relais lui-même). Le wrapper de service Windows nécessite `pywin32`.

## Architecture

```
Client ----> [listen_ip:port] NatRelay [egress_ip:port aléatoire] ----> [target_ip:port]
Client <---- [listen_ip:port] NatRelay <------------------------------ [target_ip:port]
```

- **UDP** : un socket amont par client (table de flux avec expiration
  après `udp_idle_timeout` secondes d'inactivité) ; les réponses de la
  cible sont renvoyées au bon client depuis `listen_ip:listen_port`.
- **TCP** : chaque connexion cliente est associée à une connexion amont
  liée à `egress_ip` ; le flux est relayé dans les deux sens.

## Prérequis

- Windows 10/11 ou Windows Server, Python 3.9+
- `listen_ip` et `egress_ip` doivent être des IP configurées sur des
  interfaces locales de la machine (`ipconfig` pour les lister)

## Utilisation en console

```bat
python nat_relay.py --listen-ip 192.168.1.50 --listen-port 5000 ^
                    --egress-ip 10.0.0.50 ^
                    --target-ip 10.0.0.100 --target-port 5000 ^
                    --protocols udp,tcp --log-file nat_relay.log
```

Ou avec le fichier de configuration `nat_relay.json` (modifiable) :

```bat
python nat_relay.py --config nat_relay.json
```

Options principales :

| Option | Rôle |
|---|---|
| `--listen-ip` / `--listen-port` | interface et port d'écoute |
| `--egress-ip` | IP de l'interface de sortie (devient l'IP source) |
| `--target-ip` / `--target-port` | destination du trafic relayé |
| `--protocols` | `udp`, `tcp` ou `udp,tcp` (défaut) |
| `--udp-idle-timeout` | expiration des flux UDP inactifs (défaut 120 s) |
| `--log-file` / `--verbose` | fichier de log / logs détaillés |

Le service s'arrête proprement avec `Ctrl+C`.

## Installation comme service Windows

```bat
pip install pywin32
python winservice.py --startup auto install
python winservice.py start
```

Le service lit sa configuration depuis la variable d'environnement
`NAT_RELAY_CONFIG` (chemin d'un fichier JSON), ou à défaut depuis
`nat_relay.json` situé à côté du script.

```bat
setx /M NAT_RELAY_CONFIG "C:\nat-relay\nat_relay.json"
```

Autres commandes : `python winservice.py stop`, `python winservice.py
remove`, `python winservice.py debug` (exécution en console pour le
débogage). Les erreurs de configuration sont visibles dans l'Observateur
d'événements Windows (journal Application).

## Pare-feu Windows

Autoriser le port d'écoute en entrée et le trafic sortant :

```bat
netsh advfirewall firewall add rule name="NatRelay in" dir=in action=allow protocol=UDP localport=5000
netsh advfirewall firewall add rule name="NatRelay in TCP" dir=in action=allow protocol=TCP localport=5000
```

## Limites connues

- NAT au niveau application (sockets), pas au niveau paquet : les champs
  au-delà de IP/UDP-TCP (checksums, options IP brutes) sont régénérés par
  la pile, ce qui est le comportement attendu et fiable sur Windows.
- Pour du spoofing d'IP arbitraire (non-NAT), il faudrait Scapy + Npcap
  avec des droits administrateur, et les réponses ne reviendraient pas :
  hors périmètre de ce service.
- Un seul couple (port d'écoute / cible) par instance ; lancez plusieurs
  services avec des noms différents pour plusieurs règles.
