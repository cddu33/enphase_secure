# This file is part of Jeedom.
#
# Jeedom is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
# 
# Jeedom is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
# 
# You should have received a copy of the GNU General Public License
# along with Jeedom. If not, see <http://www.gnu.org/licenses/>.

# Communication avec la passerelle (token, délais, type des compteurs, mesures détaillées)
# inspirée de la bibliothèque pyenphase utilisée par Home Assistant :
# https://github.com/pyenphase/pyenphase

import logging, string, sys, os, time, datetime, traceback, re, signal, asyncio, jwt, httpx, json, argparse
from os.path import join
from json.decoder import JSONDecodeError

try:
	from jeedom.jeedom import *
except ImportError:
	print("Error: importing module jeedom.jeedom")
	sys.exit(1)

limit = 0
JEEDOM_COM = ''
inventory = False
token = ""
prochain_renouvellement = 0
prochain_detail = 0
compteurs = None
indisponibles = set()

# la passerelle accepte vite la connexion mais peut être lente à répondre
TIMEOUT = httpx.Timeout(45.0, connect=10.0)

class JetonRefuse(Exception):
	pass

def read_socket():
	global JEEDOM_SOCKET_MESSAGE
	if not JEEDOM_SOCKET_MESSAGE.empty():
		logging.debug("Message received in socket JEEDOM_SOCKET_MESSAGE")
		message = json.loads(jeedom_utils.stripped(JEEDOM_SOCKET_MESSAGE.get()))
		if message['apikey'] != _apikey:
			logging.error("Invalid apikey from socket : " + str(message))
			return
		try:
			print ('read')
		except Exception as e:
			logging.error('Send command to demon error : '+str(e))

def listen():
	global limit
	try:
		while limit < 3:
			if limit >= 1:
				logging.info("Tentative de connexion:" + str(limit))
			if  limit >= 2:
				logging.debug("Attente 120s avant reconnexion")
				time.sleep(120)
			try:
				time.sleep(int(args.delais))
			except:
				time.sleep(30)
			enphase()
	except:
		logging.exception('Erreur de connexion')
		logging.error('Erreur de connexion')
		time.sleep(5)
		shutdown()
	logging.exception('Erreur de connexion')
	logging.error('Erreur de connexion')
	time.sleep(5)
	shutdown()

# ----------------------------------------------------------------------------

def handler(signum=None, frame=None):
	logging.debug("Signal %i caught, exiting..." % int(signum))
	shutdown()

def shutdown():
	logging.debug("Shutdown")
	logging.debug("Removing PID file " + str(_pidfile))
	JEEDOM_COM.send_change_immediate('error arret')
	try:
		os.remove(_pidfile)
	except:
		pass
	try:
		jeedom_socket.close()
	except:
		pass
	try:
		jeedom_serial.close()
	except:
		pass
	logging.debug("Exit 0")
	sys.stdout.flush()
	os._exit(0)

# ----------------------------------------------------------------------------
def lire(client, chemin, essais=3):
	"""Lit une page JSON de la passerelle, avec nouvelles tentatives sur erreur réseau"""
	for essai in range(1, essais + 1):
		try:
			r = client.get("https://" + args.ip + "/" + chemin, headers={"Authorization": "Bearer " + token})
			break
		except httpx.TransportError:
			if essai == essais:
				raise
			logging.debug("Passerelle injoignable, tentative " + str(essai) + "/" + str(essais))
			time.sleep(2 * essai)
	if r.status_code == 401:
		raise JetonRefuse(chemin)
	r.raise_for_status()
	return r.json()

def lire_option(client, chemin):
	"""Lit une page facultative : son absence ne doit pas bloquer les autres mesures"""
	if chemin in indisponibles:
		return None
	try:
		return lire(client, chemin, 1)
	except (JetonRefuse, httpx.HTTPStatusError) as e:
		if isinstance(e, JetonRefuse) or e.response.status_code < 500:
			logging.info("Page non disponible sur cette passerelle : " + chemin)
			indisponibles.add(chemin)
	except (httpx.TransportError, ValueError):
		logging.debug("Page momentanément illisible : " + chemin)
	return None

# ----------------------------------------------------------------------------
def fichier_jeton():
	return join(os.path.dirname(_pidfile), 'jeton.json')

def charger_jeton():
	try:
		with open(fichier_jeton()) as f:
			data = json.load(f)
		if data['serie'] == args.serie and data['user'] == args.user:
			return data['token']
	except (OSError, ValueError, KeyError, TypeError):
		pass
	return ""

def sauver_jeton():
	try:
		fd = os.open(fichier_jeton(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
		with os.fdopen(fd, 'w') as f:
			json.dump({'serie': args.serie, 'user': args.user, 'token': token}, f)
	except OSError:
		logging.debug("Token non conservé, il sera redemandé au prochain démarrage")

def demander_jeton():
	"""Demande un nouveau token aux serveurs Enphase"""
	logging.info("Recuperation token")
	data = {'user[email]': args.user, 'user[password]': args.password}
	response = requests.post('https://enlighten.enphaseenergy.com/login/login.json?', data=data, timeout=30)
	response.raise_for_status()
	session = response.json().get('session_id')
	if not session:
		raise ValueError("pas de session Enphase, désactiver la double authentification si elle est active")
	data = {'session_id': session, 'serial_num': args.serie, 'username': args.user}
	response = requests.post('https://entrez.enphaseenergy.com/tokens', json=data, timeout=30)
	response.raise_for_status()
	nouveau = response.text.strip()
	jwt.decode(nouveau, options={"verify_signature": False, "verify_aud": False, "verify_exp": False})
	logging.debug(nouveau)
	return nouveau

def bientot_expire():
	"""30 jours avant la fin pour un token d'un an, au dernier quart pour un token de 12h"""
	try:
		infos = jwt.decode(token, options={"verify_signature": False, "verify_aud": False, "verify_exp": False})
		duree = infos['exp'] - infos.get('iat', infos['exp'] - 31536000)
		return infos['exp'] - time.time() < min(30 * 86400, duree / 4)
	except (jwt.PyJWTError, KeyError, TypeError):
		return False

def preparer_jeton():
	global token
	global prochain_renouvellement
	if args.renew != "auto":
		token = args.token
		if bientot_expire():
			logging.warning("Le token manuel expire bientôt ou a expiré, pensez à le renouveler")
		return
	if token == "":
		token = charger_jeton()
	if token == "":
		try:
			token = demander_jeton()
			sauver_jeton()
		except Exception as e:
			logging.error("Erreur de connexion aux serveurs Enphase : " + str(e))
			JEEDOM_COM.send_change_immediate('error serveur')
			time.sleep(5)
			shutdown()
	elif bientot_expire() and time.time() >= prochain_renouvellement:
		prochain_renouvellement = time.time() + 3600
		try:
			token = demander_jeton()
			sauver_jeton()
		except Exception as e:
			logging.warning("Renouvellement du token impossible, nouvel essai dans 1h : " + str(e))

# ----------------------------------------------------------------------------
def millieme(valeur):
	return None if valeur is None else valeur / 1000.0

def detail_onduleurs(data):
	"""Extrait les mesures utiles de ivp/pdm/device_data"""
	onduleurs = {}
	for appareil in data.values():
		if not isinstance(appareil, dict) or appareil.get('devName') != 'pcu' or not appareil.get('active'):
			continue
		try:
			canal = appareil['channels'][0]
			mesure = canal['lastReading']
			joules = (canal.get('lifetime') or {}).get('joulesProduced')
			onduleurs[appareil['sn']] = {
				'date': mesure['endDate'],
				'whJour': (canal.get('wattHours') or {}).get('today'),
				'whMES': None if joules is None else round(joules / 3600),
				'temperature': mesure.get('channelTemp'),
				'tensionDC': millieme(mesure.get('dcVoltageINmV')),
				'courantDC': millieme(mesure.get('dcCurrentINmA')),
				'tensionAC': millieme(mesure.get('acVoltageINmV')),
			}
		except (KeyError, IndexError, TypeError):
			logging.debug("Mesures détaillées incomplètes pour un onduleur")
	return onduleurs

def detail_batteries(inventaire, puissances):
	"""Regroupe l'inventaire et la puissance de chaque batterie"""
	batteries = {}
	puissance = {}
	if isinstance(puissances, dict):
		# la clé contient bien ":" sur la passerelle
		for p in puissances.get('devices:', []):
			puissance[p.get('serial_num')] = millieme(p.get('real_power_mw'))
	for groupe in inventaire if isinstance(inventaire, list) else []:
		if groupe.get('type') != 'ENCHARGE':
			continue
		for b in groupe.get('devices', []):
			batteries[b['serial_num']] = {
				'pourcent': b.get('percentFull'),
				'temperature': b.get('temperature'),
				'capacite': b.get('encharge_capacity'),
				'communique': 1 if b.get('communicating') else 0,
				'puissance': puissance.get(b['serial_num']),
			}
	return batteries

# ----------------------------------------------------------------------------
def mesures(client):
	global inventory
	global compteurs
	global prochain_detail
	logging.info("Test Token")
	r = client.get("https://" + args.ip + "/auth/check_jwt", headers={"Authorization": "Bearer " + token})
	if r.status_code == 401:
		raise JetonRefuse("auth/check_jwt")

	if inventory == False:
		logging.debug("Recuperation Inventaire")
		JEEDOM_COM.send_change_immediate(lire(client, "inventory.json"))
		inventory = True
		logging.debug("Attente de 5s")
		time.sleep(5)

	#type de chaque compteur installé (production, net-consumption, total-consumption...)
	if compteurs is None:
		r = lire_option(client, "ivp/meters")
		if isinstance(r, list):
			compteurs = {c.get('eid'): c.get('measurementType') for c in r if c.get('state') == 'enabled'}

	logging.info("Recuperation mesures")
	r = lire(client, "production.json?details=1")
	if compteurs is not None:
		r['ctProduction'] = 'production' in compteurs.values()
	JEEDOM_COM.send_change_immediate(r)
	time.sleep(1)

	logging.debug("Recuperation mesures onduleurs")
	r = lire_option(client, "api/v1/production/inverters")
	if r:
		JEEDOM_COM.send_change_immediate(r)

	logging.debug("Recuperation index")
	r = lire_option(client, "ivp/meters/readings")
	if r:
		if compteurs is not None and isinstance(r, list):
			for c in r:
				c['type'] = compteurs.get(c.get('eid'))
		JEEDOM_COM.send_change_immediate(r)

	#les onduleurs ne sont actualisés que toutes les 15min environ
	if time.time() >= prochain_detail:
		prochain_detail = time.time() + 300
		r = lire_option(client, "ivp/pdm/device_data")
		onduleurs = detail_onduleurs(r) if isinstance(r, dict) else {}
		if onduleurs:
			JEEDOM_COM.send_change_immediate({'onduleurs': onduleurs})

	if args.batt == "oui":
		logging.debug("Recuperation Batteries 3T")
		r = lire_option(client, "ivp/ensemble/status")
		if r:
			JEEDOM_COM.send_change_immediate(r)
		batteries = detail_batteries(lire_option(client, "ivp/ensemble/inventory"), lire_option(client, "ivp/ensemble/power"))
		if batteries:
			JEEDOM_COM.send_change_immediate({'batteries': batteries})

def enphase():
	global limit
	global token
	try:
		with httpx.Client(verify=False, timeout=TIMEOUT) as client:
			preparer_jeton()
			try:
				mesures(client)
			except JetonRefuse:
				if args.renew != "auto":
					raise
				#token expiré ou firmware mis à jour : on en redemande un tout de suite
				logging.info("Token refusé par la passerelle, renouvellement du token")
				JEEDOM_COM.send_change_immediate('error check bis')
				token = demander_jeton()
				sauver_jeton()
				mesures(client)
		limit = 0
	except JetonRefuse:
		limit = limit + 1
		logging.error("Token refusé par la passerelle, attente de 60s pour recommencer")
		JEEDOM_COM.send_change_immediate('error check')
		time.sleep(60)
	except Exception as e:
		limit = limit + 1
		logging.error("Erreur lors de la récupération des mesures, attente de 10s pour recommencer : " + type(e).__name__ + " " + str(e))
		time.sleep(10)

#Demon

_log_level = "error"
_socket_port = 55060
_socket_host = 'localhost'
_device = 'auto'
_pidfile = '/tmp/demond.pid'
_apikey = ''
_callback = ''
_cycle = 0.5
_3t = "non"

parser = argparse.ArgumentParser(
    description='Daemon for Enphase Secure')
parser.add_argument("--renew", help="Auto Manu", type=str)
parser.add_argument("--device", help="Device", type=str)
parser.add_argument("--loglevel", help="Log Level for the daemon", type=str)
parser.add_argument("--callback", help="Callback", type=str)
parser.add_argument("--apikey", help="Apikey", type=str)
parser.add_argument("--cycle", help="Cycle to send event", type=str)
parser.add_argument("--pid", help="Pid file", type=str)
parser.add_argument("--socketport", help="Port for Enphase Server", type=str)
parser.add_argument("--user", help="User for Enphase Server", type=str)
parser.add_argument("--password", help="Password for Enphase Server", type=str)
parser.add_argument("--serie", help="Serie for Enphase Server", type=str)
parser.add_argument("--token", help="Token Enphase Server", type=str)
parser.add_argument("--ip", help="Adresse IP passrelle", type=str)
parser.add_argument("--delais", help="Delais actualisation", type=str)
parser.add_argument("--batt", help="3t battery", type=str)
args = parser.parse_args()

if args.device:
	_device = args.device
if args.loglevel:
    _log_level = args.loglevel
if args.callback:
    _callback = args.callback
if args.apikey:
    _apikey = args.apikey
if args.pid:
    _pidfile = args.pid
if args.cycle:
    _cycle = float(args.cycle)
if args.socketport:
	_socket_port = int(args.socketport)
if args.batt:
	_batt = args.batt

jeedom_utils.set_log_level(_log_level)

logging.info('Start demond')

logging.info('Log level : '+str(_log_level))
logging.debug('Socket port : '+str(_socket_port))
logging.debug('Socket host : '+str(_socket_host))
logging.debug('PID file : '+str(_pidfile))
logging.debug('Apikey : '+str(_apikey))
logging.debug('Device : '+str(_device))
logging.debug('Callback : '+str(_callback))
logging.debug('Delais actualisation : '+str(args.delais))
logging.debug('Batterie? : '+str(args.batt))
logging.info('Adresse IP Passerelle : '+str(args.ip))
if args.renew == "auto":
	logging.debug('User : '+str(args.user))
	logging.debug('Password : '+str(args.password))
	logging.debug('Numero de serie : '+str(args.serie))
else:
	logging.debug('Token: '+str(args.token))

signal.signal(signal.SIGINT, handler)
signal.signal(signal.SIGTERM, handler)	

try:
	jeedom_utils.write_pid(str(_pidfile))
	JEEDOM_COM = jeedom_com(apikey=_apikey, url=_callback, cycle=_cycle)
	if not JEEDOM_COM.test():
		logging.error('Network communication issues. Please fixe your Jeedom network configuration.')
		shutdown()
	listen()
except Exception as e:
	logging.exception('Fatal error : '+str(e))
	logging.info(traceback.format_exc())
	shutdown()
