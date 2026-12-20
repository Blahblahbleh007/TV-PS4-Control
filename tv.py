import time
import os, socket, sys
import ipaddress, re, subprocess, shutil
from concurrent.futures import ThreadPoolExecutor
from samsungtvws import SamsungTVWS
from samsungframetv.ipcontrol import SamsungTVIPControl

'''
- sys reads what you type after the script name
- SamsungTVWS is the class from the library that talks to the TV.
- shutil is used for finding the playactor command, and the PS4 helper code also needs subprocess and time
'''

TV_IP  = "192.168.0.18"          # TV's IP address, might need to change this if you switch networks
                                 # (if the TV stops answering here, the script now looks it up by MAC address)
TV_MACS = ["70:2a:d5:f7:1e:1a", "d0:03:df:0c:b3:91"] # TV's Wireless, Wired MAC
TOKEN  = os.path.expanduser("~/.tv_token.txt")
TOKEN2  = os.path.expanduser("~/.tv_token2.txt")



KEYS = {
    "off": "KEY_POWER", "volup": "KEY_VOLUP", "voldown": "KEY_VOLDOWN",
    "mute": "KEY_MUTE", "home": "KEY_HOME", "hdmi": "KEY_HDMI",
    "up": "KEY_UP", "down": "KEY_DOWN", "left": "KEY_LEFT",
    "right": "KEY_RIGHT", "ok": "KEY_ENTER", "back": "KEY_RETURN",
    "source": "KEY_SOURCE", "menu": "KEY_MENU"
}
PS_KEY_CMDS = {
    "ps4option": "option", "ps4enter": "enter", "ps4left": "left",
    "ps4right": "right", "ps4up": "up", "ps4down": "down",
}
PS_KEYS = ["ps4on", "ps4off", "ps4sleep", "ps4status",
           "ps4start <title id>", "ps4keys <key ...>"] + list(PS_KEY_CMDS)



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

    out = subprocess.run(["arp", "-an"], capture_output=True, text=True).stdout # 'arp -an' prints the table, with lines like ? (192.168.0.18) at d0:3:df:c:b3:91 on en0. The regex pulls out each (ip, mac) pair.
        # r.stdout is a string with everything the program printed normally.
        # r.stderr is a string with everything it printed as errors.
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

    print('Wake sent')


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
            print(f"TV is now at {new_ip} (was {TV_IP})")
            TV_IP = new_ip
        elif new_ip and new_ip == TV_IP: 
            print(f"TV is using existing ip")
        else:
            print("!! Can't find TV IP")
            return False
        if tv_is_up():
            return True
        print(f"TV not up yet ({i}/{tries})")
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

def ps4(action, *rest, timeout=30): # *rest collects any extra positional arguments into a tuple, e.g. ps4("send-keys", "down", "down", "enter")
    """Run one playactor command against the PS4. Returns (ok, output)."""
    try:
        r = subprocess.run([PLAYACTOR, action, "--ps4", *rest],
                           capture_output=True, text=True, timeout=timeout) 
        # subprocess is the standard module for running other programs from inside Python. Your script uses it twice: to run playactor (a Node.js tool) and to run arp -an.
        # capture_output=True collects the program's output instead of printing it to your terminal.
        # text=True gives you strings instead of raw bytes.
        # timeout=60 kills the program if it hangs, which raises TimeoutExpired. Your code catches that.
    except subprocess.TimeoutExpired:
        return False, "timed out"
    return r.returncode == 0, (r.stdout + r.stderr).strip()

def ps4_awake():
    return "200 ok" in ps4("check", timeout=20)[1].lower()

def wait_for_ps4(tries=20, delay=1):
    for i in range(tries):
        if ps4_awake():
            print("PS4 is up")
            return True
        time.sleep(delay)
        print(f"PS4 not up yet ({i+1}/{tries})")
    return False


# ----------------------------------------------------------------------------------------------------------------------------
# MARK: On/Off PS4
def on_ps():
    if wait_for_tv(tries=10, delay=3, wake_each_try=True):
        print("TV is on")
        try: 
            t2 = connect2()
            t2.set_input_source('HDMI2')
        except:
            t = connect()
            for key in ["KEY_SOURCE", "KEY_RIGHT", "KEY_ENTER"]:   # example only
                t.send_key(key)
                time.sleep(0.5)
        print("Signal to switch on ps transmitted!")

    else:
        print("TV not responding")


def off_ps():
    if not ps4_awake():
        print("PS4 isn't awake, nothing to turn off")
        return
    print("Starting power-off sequence")
    keys = ["up"] + ["right"] * 10 + ["enter", "down"]
    for key in keys:
        print(f"Sending key: {key} ...")
        ok, out = ps4("send-keys", key)
        if not ok:
            print(f"send-keys {key} failed: {out}")
            return
        time.sleep(1)
    print("Power-off sequence sent")

# ----------------------------------------------------------------------------------------------------------------------------
# MARK: CMD

cmd = sys.argv[1] if len(sys.argv) > 1 else ""
# sys.argv is the list of words you typed, so for python3 tv.py volup it's ["tv.py", "volup"]. This line takes the second item, or an empty string if you typed nothing.
if cmd == "on":
    if wait_for_tv(tries=10, delay=2, wake_each_try=True):
        print("TV is on")
    else:
        print("TV didn't respond after 10 tries")

elif cmd == "on_ps" or cmd == "ps_on":
    on_ps()

elif not cmd:
    print("-"*30)
    print("Usage: tv.py on | apps | app <id> | KEY_<anything> | " + " | ".join(KEYS))
    print("More: ps4keys <id, id, id ...> | " + " | ".join(PS_KEYS))
    print("-"*30)


elif cmd == "ps4on":
    print(ps4("wake")[1])
    print("PS4 is awake" if wait_for_ps4() else "PS4 didn't wake in time")

elif cmd == "ps4sleep":
    print(ps4("standby")[1])

elif cmd == "ps4off":
    off_ps()

elif cmd in PS_KEY_CMDS:
    print(ps4("send-keys", PS_KEY_CMDS[cmd])[1])
    
elif cmd == "ps4status":
    print("PS4 awake" if ps4_awake() else "PS4 in standby or unreachable")

elif cmd == "ps4keys" and len(sys.argv) > 2:
    print(ps4("send-keys", *sys.argv[2:])[1])
    # sys.argv[2:] is ["down", "down", "enter"]
    # so this is the same as ps4("send-keys", "down", "down", "enter")

elif cmd == "ps4start" and len(sys.argv) > 2:
    print(ps4("start-id", sys.argv[2])[1])



elif not wait_for_tv(tries=3, delay=1):
    print("Can't reach the TV. Is it on?")
    sys.exit(1)

elif cmd == "apps":
    for app in connect().app_list():
        print(app)
elif cmd == "app" and len(sys.argv) > 2:
    connect().run_app(sys.argv[2])
elif cmd in KEYS:
    connect().send_key(KEYS[cmd])
elif cmd.upper().startswith("KEY_"):
    connect().send_key(cmd.upper())

else:
    print("Unknown command:", cmd)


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
python tv.py on
python tv.py mute
python tv.py KEY_MENU
python tv.py KEY_SOURCE
python tv.py apps          # lists installed apps with their IDs
python tv.py app 3201606009684   # launches an app by ID (that ID is Spotify in the library's example)

python tv.py ps4on
python tv.py ps4keys down down enter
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