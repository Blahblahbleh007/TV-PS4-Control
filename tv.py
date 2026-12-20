import os, socket, sys, time
import ipaddress, re, subprocess, shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Callable
from samsungtvws import SamsungTVWS
from samsungframetv.ipcontrol import SamsungTVIPControl

'''
- sys reads what you type after the script name
- SamsungTVWS is the class from the library that talks to the TV.
- shutil is used for finding the playactor command, and subprocess is used to run it (and 'arp')
- dataclass and partial are used by the command table near the bottom
'''

TV_IP  = "192.168.0.18"          # TV's IP address, might need to change this if you switch networks
                                 # (if the TV stops answering here, the script now looks it up by MAC address)
TV_MACS = ["70:2a:d5:f7:1e:1a", "d0:03:df:0c:b3:91"] # TV's Wireless, Wired MAC
TOKEN  = os.path.expanduser("~/.tv_token.txt")
TOKEN2  = os.path.expanduser("~/.tv_token2.txt")

# typed word -> Samsung key code. Each entry becomes a command automatically (see the command table).
KEYS = {
    "off": "KEY_POWER", "volup": "KEY_VOLUP", "voldown": "KEY_VOLDOWN",
    "mute": "KEY_MUTE", "home": "KEY_HOME", "hdmi": "KEY_HDMI",
    "up": "KEY_UP", "down": "KEY_DOWN", "left": "KEY_LEFT",
    "right": "KEY_RIGHT", "ok": "KEY_ENTER", "back": "KEY_RETURN",
    "source": "KEY_SOURCE", "menu": "KEY_MENU"
}
# typed word -> PS4 key name. Each entry becomes a command automatically too.
PS_KEY_CMDS = {
    "ps4option": "option", "ps4enter": "enter", "ps4left": "left",
    "ps4right": "right", "ps4up": "up", "ps4down": "down",
}



# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Output - every message the script shows goes through these few functions
ICONS = {"info": "·", "success": "✓", "warn": "!", "error": "✗"}

def emit(text=""):
    # The only print() in the whole script.
    # flush=True pushes the text out immediately, so it stays in order with the output of programs we start
    # (playactor), even when the script is run from a .command file.
    print(text, flush=True)

def say(msg, kind="info"):
    emit(f"{ICONS[kind]} {msg}")

def info(msg):    say(msg, "info")
def success(msg): say(msg, "success")
def warn(msg):    say(msg, "warn")
def error(msg):   say(msg, "error")

def report(worked, good_msg, bad_msg):
    # Shows the success or the failure message depending on the result, then hands the result back.
    if worked:
        success(good_msg)
    else:
        error(bad_msg)
    return worked


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Run other programs
def run(cmd, show=True, timeout=30):
    """Run an external program. Returns (worked, text).
    show=True  : the program's own output goes straight to your terminal as it happens, and text is "".
    show=False : the output is captured and returned as text so the script can read it
                 (needed for 'arp -an' and 'playactor check').
    """
    try:
        if show:
            return subprocess.run(cmd, timeout=timeout).returncode == 0, ""
        # capture_output=True collects the output instead of printing it, text=True gives strings instead of bytes
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
        # r.stdout is everything the program printed normally, r.stderr is everything it printed as errors.
    except subprocess.TimeoutExpired:   # timeout=30 kills the program if it hangs, which raises this
        error(f"{os.path.basename(cmd[0])} timed out after {timeout}s")
    except FileNotFoundError:           # the program itself doesn't exist
        error(f"Can't find {cmd[0]}")
    return False, ""


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Find the TV

def local_subnet():
    # Works out which network this computer is on (assumes a /24, like 192.168.0.0/24).
    # Connecting a UDP socket sends no data, it just makes the OS pick the right network interface.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
    except OSError:
        local_ip = TV_IP   # no route found, so fall back to the saved TV IP's network
    return ipaddress.ip_network(local_ip + "/24", strict=False)


def norm_mac(m):
    # macOS prints MACs without leading zeros (d0:3:df:c:b3:91), so pad each part to 2 digits
    return ":".join(p.zfill(2) for p in m.lower().split(":")) # .zfill(n) pads a string with zeros on the left up to length n:


def find_tv_ip():
    # Contact every address on the network so the OS learns who is who (ARP table),
    # then look for the TV's MAC address in that table.
    net = local_subnet()

    def probe(ip):
        try:
            socket.create_connection((str(ip), 8002), timeout=0.5).close() # Whether the connection succeeds doesn't matter. Any real device replies with its MAC address, and the OS stores that IP-to-MAC pair in its ARP table, even if the connection is then refused.
        except OSError:
            pass   # refused or timed out is fine, the ARP entry is still created if a device answered

    with ThreadPoolExecutor(max_workers=64) as ex: # creates a pool of up to 64 worker threads. Each thread can run one function call independently.
        list(ex.map(probe, net.hosts()))    # means "call probe(ip) for each address", with the calls spread across the threads.
                                            # list(...) forces everything to actually be collected.

    # 'arp -an' prints the table, with lines like ? (192.168.0.18) at d0:3:df:c:b3:91 on en0. The regex pulls out each (ip, mac) pair.
    # show=False because we need to read the text ourselves.
    out = run(["arp", "-an"], show=False)[1]
    wanted = {norm_mac(m) for m in TV_MACS}
    for ip, mac in re.findall(r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-fA-F:]+)", out):
        if norm_mac(mac) in wanted:
            return ip
    return None


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Connect to TV
def wake():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s: # UDP socket = SOCK_DGRAM
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        bcast = str(local_subnet().broadcast_address)   # e.g. 192.168.0.255 for whatever network you are on now

        for m in TV_MACS:
            mac = bytes.fromhex(m.replace(":", ""))
            packet = b"\xff" * 6 + mac * 16
            for addr in ("255.255.255.255", bcast):
                for port in (7, 9):
                    s.sendto(packet, (addr, port))
            # This builds the Wake-on-LAN "magic packet". It converts the MAC text into 6 raw bytes.
            # The packet is then 6 bytes of FF followed by the MAC repeated 16 times on PORT 9,
            # which is the pattern the TV's network chip watches for while in standby.

    info("Wake sent")


def tv_is_up(timeout=1):
    try:
        with socket.create_connection((TV_IP, 8002), timeout=timeout):
            return True
    except OSError:
        return False

def wait_for_tv(tries=10, delay=3, wake_each_try=False):
    global TV_IP
    for i in range(1, tries + 1):
        if tv_is_up():
            return True
        # Not answering at the saved IP, so check whether the TV has moved to a new one
        new_ip = find_tv_ip()
        if new_ip and new_ip != TV_IP:
            info(f"TV is now at {new_ip} (was {TV_IP})")
            TV_IP = new_ip
        elif new_ip and new_ip == TV_IP:
            info("TV is using existing ip")
        else:
            warn("Can't find TV IP")
            return False
        if tv_is_up():
            return True
        info(f"TV not up yet ({i}/{tries})")
        if wake_each_try:
            wake()              # resend the wake packet, since one can get lost
        time.sleep(delay)
    return tv_is_up()


def connect():
    return SamsungTVWS(host=TV_IP, port=8002, token_file=TOKEN)

def connect2():
    ipc = SamsungTVIPControl(TV_IP, token_file=TOKEN2)
    if not ipc.token:
        ipc.pair()
    return ipc


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Connect to PS4
PLAYACTOR = shutil.which("playactor") or "/Users/eng/.npm-global/bin/playactor"

def ps4(action, *rest, show=True, timeout=30): # *rest collects any extra positional arguments into a tuple, e.g. ps4("send-keys", "down", "down", "enter")
    """Run one playactor command against the PS4. Returns (worked, text). See run() for what show does."""
    return run([PLAYACTOR, action, "--ps4", *rest], show=show, timeout=timeout)

def ps4_awake():
    text = ps4("check", show=False, timeout=20)[1]    # show=False: we have to read playactor's answer
    return "200 ok" in text.lower()

def wait_for_ps4(tries=20, delay=1):
    for i in range(1, tries + 1):
        if ps4_awake():
            return True
        info(f"PS4 not up yet ({i}/{tries})")
        time.sleep(delay)
    return False

def wait_for_ps4_off(tries=15, delay=2):
    for i in range(1, tries + 1):
        if not ps4_awake():
            return True
        info(f"PS4 still awake ({i}/{tries})")
        time.sleep(delay)
    return False


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Commands
# Every command takes the list of extra words you typed after its name, and returns True (worked) or False (failed).

# --- TV ---
def start_tv(tries, delay):
    return report(wait_for_tv(tries=tries, delay=delay, wake_each_try=True),
                  "TV is on", f"TV didn't respond after {tries} tries")

def cmd_on(args):
    return start_tv(tries=10, delay=2)

def cmd_on_ps(args):
    if not start_tv(tries=10, delay=3):
        return False
    try:
        connect2().set_input_source('HDMI2')
    except Exception:
        warn("IP control failed, switching input with remote keys instead")
        t = connect()
        for key in ["KEY_SOURCE", "KEY_RIGHT", "KEY_ENTER"]:   # example only
            t.send_key(key)
            time.sleep(0.5)
    success("Signal to switch on ps transmitted")
    return True

def tv_press(key, args=()):
    connect().send_key(key)
    success(f"Sent {key}")
    return True

def cmd_apps(args):
    for app in connect().app_list():
        emit(app)
    return True

def cmd_app(args):
    connect().run_app(args[0])
    success(f"Launched app {args[0]}")
    return True

# --- PS4 ---
def cmd_ps4_on(args):
    ps4("wake")
    return report(wait_for_ps4(), "PS4 is awake", "PS4 didn't wake in time")

def cmd_ps4_sleep(args):
    worked, _ = ps4("standby")
    return report(worked, "PS4 sent to standby", "Couldn't put the PS4 in standby")

def cmd_ps4_status(args):
    awake = ps4_awake()
    if awake:
        success("PS4 awake")
    else:
        warn("PS4 in standby or unreachable")
    return awake

def cmd_ps4_keys(args):
    worked, _ = ps4("send-keys", *args)         # *args unpacks the list into separate words
    return report(worked, f"Sent PS4 keys: {' '.join(args)}", "PS4 send-keys failed")

def ps4_press(key, args=()):
    return cmd_ps4_keys([key])

def cmd_ps4_start(args):
    worked, _ = ps4("start-id", args[0])
    return report(worked, f"Started {args[0]}", f"Couldn't start {args[0]}")

def cmd_ps4_off(args):
    if not ps4_awake():
        info("PS4 isn't awake, nothing to turn off")
        return True
    info("Starting power-off sequence")
    keys = ["up"] + ["right"] * 10 + ["enter", "down", "down", "enter", "up", "down", "enter"]
    worked, _ = ps4("send-keys", *keys, timeout=60)   # *keys unpacks the list into separate words, so playactor gets them all in one go
    return report(worked, "Power-off sequence sent", "Power-off sequence failed")


def cmd_offall(args):
    worked = cmd_ps4_off(args)
    if worked:
        worked = report(wait_for_ps4_off(), "PS4 is off", "PS4 is still awake after the power-off sequence")
    if not worked:
        warn("Leaving the TV on")
        return False
    if not wait_for_tv(tries=3, delay=1):
        info("TV isn't reachable, so nothing to turn off")
        return True
    return tv_press(KEYS["off"])


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Command table - the one place that lists every command
@dataclass
class Command:
    run: Callable           # the function that does the work
    needs_tv: bool = False  # True = make sure the TV is answering before running
    min_args: int = 0       # how many extra words you must type after the command
    usage: str = ""         # what the extra words look like, shown in the help list

COMMANDS = {
    "on":        Command(cmd_on),
    "on_ps":     Command(cmd_on_ps),
    "ps_on":     Command(cmd_on_ps),
    "apps":      Command(cmd_apps, needs_tv=True),
    "app":       Command(cmd_app, needs_tv=True, min_args=1, usage="<id>"),

    "ps4on":     Command(cmd_ps4_on),
    "ps4off":    Command(cmd_ps4_off),
    "ps4sleep":  Command(cmd_ps4_sleep),
    "ps4status": Command(cmd_ps4_status),
    "ps4start":  Command(cmd_ps4_start, min_args=1, usage="<title id>"),
    "ps4keys":   Command(cmd_ps4_keys, min_args=1, usage="<key> [<key> ...]"),

    "offall": Command(cmd_offall, needs_tv=True)
}
# One command per entry in KEYS and PS_KEY_CMDS. partial(f, key) means "f with its first argument already filled in".
COMMANDS.update({name: Command(partial(tv_press, key), needs_tv=True) for name, key in KEYS.items()})
COMMANDS.update({name: Command(partial(ps4_press, key)) for name, key in PS_KEY_CMDS.items()})


def resolve(name):
    # Looks the typed word up in the table. Anything starting with KEY_ is sent to the TV as a raw key.
    if name in COMMANDS:
        return COMMANDS[name]
    if name.upper().startswith("KEY_"):
        return Command(partial(tv_press, name.upper()), needs_tv=True)
    return None


def show_usage():
    groups = {"TV": [], "PS4": []}
    for name, command in COMMANDS.items():
        groups["PS4" if name.startswith("ps4") else "TV"].append(f"{name} {command.usage}".strip())
    emit("-" * 30)
    emit("Usage: tv.py <command> [extra words]")
    for group, names in groups.items():
        emit(f"{group}: " + " | ".join(names))
    emit("Also: KEY_<anything> sends that raw key to the TV")
    emit("-" * 30)


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Main
def main(argv):
    # argv is the list of words you typed after the script name, so for python3 tv.py volup it's ["volup"].
    if not argv:
        show_usage()
        return 0

    name, args = argv[0], argv[1:]
    command = resolve(name)

    if command is None:
        error(f"Unknown command: {name}")
        info("Run tv.py with no command to see the list")
        return 1
    if len(args) < command.min_args:
        error(f"Usage: tv.py {name} {command.usage}")
        return 1
    if command.needs_tv and not wait_for_tv(tries=3, delay=1):
        error("Can't reach the TV. Is it on?")
        return 1

    try:
        return 0 if command.run(args) else 1
    except Exception as e:
        error(f"{name} failed: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: Doc/Settings

# Initialisation
'''
alias tv='"/Users/eng/Desktop/My TV/env/bin/python" "/Users/eng/Desktop/My TV/tv.py"'         # used to shorten command required to type in
cd "/Users/eng/Desktop/My TV"
source env/bin/activate
python tv.py on
'''


# USAGE
'''
python tv.py                # no command = lists every command
python tv.py on
python tv.py mute
python tv.py KEY_MENU
python tv.py KEY_SOURCE
python tv.py apps          # lists installed apps with their IDs
python tv.py app 3201606009684   # launches an app by ID (that ID is Spotify in the library's example)

python tv.py ps4on
python tv.py ps4status
python tv.py ps4keys down down enter
python tv.py ps4up         # also ps4down / ps4left / ps4right / ps4enter / ps4option
python tv.py ps4start CUSA01116     # YouTube, if that ID matches your region
python tv.py ps4off
'''

# CREATE COMMAND FILE
'''
cd "/Users/eng/Desktop/My TV"
cat > tv_on.command <<'EOF'
#!/bin/zsh
"/Users/eng/Desktop/My TV/env/bin/python" "/Users/eng/Desktop/My TV/tv.py" on
EOF
chmod +x tv_on.command
'''

# Log in to PS4
'''
brew install node            # skip if you already have Node
npm install -g playactor
playactor -h                 # lists subcommands
playactor login --ps4        # pairs with your PS4; follow the prompts <--
playactor wake --ps4         # if the ps is alseep
playactor standby --ps4      # if the ps is on
playactor check --ps4

playactor send-keys -h         # exact syntax for button presses
playactor start-id -h          # exact syntax for launching a game or app
'''