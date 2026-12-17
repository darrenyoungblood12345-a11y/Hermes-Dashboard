"""Who a Board card can be sent to, from the device that asks.

Hermes on this machine (the local agent) always; a mirror's Hermes on another
machine when its agents.json entry opts in with "send"; and Claude Code or
Codex on the device whose browser pressed Send, when a "tools" entry lists
that device's address. Nothing new in agents.json means the local agent only:
remote sending is off until the owner turns it on.

app/agents.py reads the same file and ignores the keys this module reads
("send" on a mirror, "tools", "board_url"), so this module reads them itself,
at call time (tests point agents.AGENTS_FILE at a file of their own), and
again whenever the file changes.

Who is sending is the request's TCP peer, never a header or a form field:
the dashboard is bound straight to the machine's Tailscale address, so the
peer is the sending device's own address. Names are never resolved.
"""
import hashlib
import ipaddress
import json
import logging
import re
from dataclasses import asdict, dataclass

from app import agents
from app.agent_context import Agent
from app.deps import http_url

logger = logging.getLogger(__name__)

KINDS = ("hermes-local", "hermes-ssh", "tool-ssh")
TOOL_AGENTS = ("claude", "codex")
# How the Board names them (board.FIXED_PEOPLE); a device's own label wins
# once it is the one sending.
TOOL_NAMES = {"claude": "Claude Code", "codex": "Codex"}
# What each tool runs with unless its entry says otherwise. Claude Code
# backgrounds itself (`--bg` prints the session's id) and says whether it is
# signed in as JSON. Codex has no background mode: `codex exec -` reads the
# whole prompt from stdin, and `codex login status` exits 0 when signed in.
TOOL_DEFAULTS = {
    "claude": {"args": ("--bg",), "prompt_via": "argv", "background": "tool", "name_arg": "--name",
               "probe_args": ("auth", "status", "--json")},
    "codex": {"args": ("exec", "-"), "prompt_via": "stdin", "background": "launcher", "name_arg": "",
              "probe_args": ("login", "status")},
}
PROMPT_VIA = ("argv", "stdin", "file")
BACKGROUNDS = ("tool", "launcher")
DEFAULT_PYTHON = "/usr/bin/python3"
PATH_CHARS = 1024
ARG_CHARS = 1024
MAX_ARGS = 64
# Arguments that ask an agent to skip its permission checks. A target set up
# with one stays listed and can't be sent to; nothing overrides that. Matched
# without regard to case, a flag also by the start argparse would take for it
# ("--yo" for "--yolo"), and a value alone, after "=" or in quotes.
# "danger-full-access" is Codex's sandbox that checks nothing.
REFUSED_ARGS = {
    "flags": ("--yolo", "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--full-auto"),
    "flag_prefixes": ("--dangerously",),
    "values": ("bypassPermissions", "danger-full-access"),
}
# "-o HostKeyAlias=<ip>": the address a host's key is known by, so the
# device's own address even when it is reached by another one.
_HOST_KEY_ALIAS = re.compile(r"\s*hostkeyalias\s*(?:=|\s)\s*(\S+)\s*", re.IGNORECASE)
# A request that came through a proxy: its peer is the proxy, not the device.
_PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")

# (file, mtime_ns, size) the settings were last read at, and what was read.
_loaded: dict = {"key": None, "config": None}


@dataclass(frozen=True)
class Remote:
    """How a target on another machine is reached and started."""
    hosts: tuple[tuple[str, tuple[str, ...]], ...] = ()
    remote_python: str = DEFAULT_PYTHON
    command: str = ""
    args: tuple[str, ...] = ()
    prompt_via: str = "argv"       # "argv" | "stdin" | "file"
    background: str = "launcher"   # "tool" | "launcher"
    name_arg: str = ""
    probe_args: tuple[str, ...] = ()
    cwd: str = ""
    repos: tuple[tuple[str, str], ...] = ()
    hermes_home: str = ""

    def cwd_for(self, repo: str) -> str:
        """Where to start work on a card for *repo* ("owner/name"): its own
        folder when one is listed (in any case), else cwd, else ""."""
        wanted = repo.strip().lower() if isinstance(repo, str) else ""
        listed = next((path for name, path in self.repos if wanted and name.lower() == wanted), "")
        return listed or self.cwd


@dataclass(frozen=True)
class Device:
    """A device Claude Code or Codex runs on: a "tools" entry."""
    id: str
    agent: str
    label: str
    place: str
    addresses: tuple[str, ...]
    remote: Remote


@dataclass(frozen=True)
class SendTarget:
    id: str
    board_id: str
    label: str
    place: str
    kind: str
    available: bool = True
    why_not: str = ""
    agent: Agent | None = None      # the Hermes agent (local or mirror) for hermes-* kinds
    device: Device | None = None    # the matched device for tool-ssh
    remote: Remote | None = None    # None for hermes-local


@dataclass(frozen=True)
class _Config:
    devices: tuple[Device, ...] = ()
    # The "send" settings of each mirror agents.py accepted, by its id: a
    # Remote's own settings, or the reason it can't be used.
    sends: tuple[tuple[str, dict], ...] = ()
    board_url: str = ""


class UnknownTarget(ValueError):
    """A send named a target nothing lists for this device."""


# ---------- addresses ----------

def _ip(text) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An address as one value, however it is written: no brackets, no
    "%zone", and an IPv4 address the IPv6 way (::ffff:100.x) as IPv4. Never
    a name: nothing is resolved."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        address = ipaddress.ip_address(text.partition("%")[0])
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _option_values(options: tuple[str, ...]) -> list[str]:
    """The values of a host's -o options, as "-o", "Key=value" or "-oKey=value"."""
    values, pending = [], False
    for option in options:
        if pending:
            values.append(option)
            pending = False
        elif option == "-o":
            pending = True
        elif option.startswith("-o"):
            values.append(option[2:])
    return values


def _host_addresses(hosts: tuple[tuple[str, tuple[str, ...]], ...]) -> list[str]:
    """The addresses written in the hosts themselves: each IP-literal host
    (after "user@") and each HostKeyAlias that is an address."""
    found = []
    for host, options in hosts:
        found.append(_ip(host.rpartition("@")[2]))
        for value in _option_values(options):
            match = _HOST_KEY_ALIAS.fullmatch(value)
            found.append(_ip(match.group(1).strip("\"'")) if match else None)
    return [str(address) for address in found if address is not None]


def _unique(values) -> tuple:
    return tuple(dict.fromkeys(values))


def peer_of(request) -> str:
    """The address of the device that sent *request*: its TCP peer, "" when
    that is unknown. A request through a proxy (any forwarding header) is
    unknown: its peer is the proxy. So is one from this machine itself
    (loopback), which is what every request through a local proxy or tunnel
    looks like."""
    headers = getattr(request, "headers", None) or {}
    if any(name in headers for name in _PROXY_HEADERS):
        return ""
    client = getattr(request, "client", None)
    address = _ip(getattr(client, "host", None))
    if address is None or address.is_loopback or address.is_unspecified:
        return ""
    return str(address)


# ---------- reading agents.json ----------

def _path(value, what: str) -> str:
    """A path the other machine can use as given: from "/" or from its home
    folder ("~/", which the launcher expands)."""
    path = value.strip() if isinstance(value, str) else ""
    if not path.startswith(("/", "~/")) or len(path) > PATH_CHARS or not path.isprintable():
        raise ValueError(f"{what} must be a path that starts with / or ~/")
    return path


def _words(value, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_ARGS:
        raise ValueError(f"{what} must be a list of at most {MAX_ARGS} words")
    if not all(isinstance(word, str) and len(word) <= ARG_CHARS and word.isprintable() for word in value):
        raise ValueError(f"{what} must be a list of words")
    return tuple(value)


def _repos(value) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict):
        raise ValueError('repos must be an object of "owner/name": path')
    repos = []
    for name, path in value.items():
        if not name.strip() or not name.isprintable():
            raise ValueError(f"repos has a name that isn't one: {name[:60]!r}")
        repos.append((name.strip(), _path(path, f"repos[{name[:60]!r}]")))
    return tuple(repos)


def _choice(entry: dict, key: str, choices: tuple[str, ...], default: str) -> str:
    value = entry.get(key, default)
    if value not in choices:
        raise ValueError(f"{key} must be one of {', '.join(choices)}")
    return value


def _addresses(entry: dict, hosts) -> tuple[str, ...]:
    if "addresses" not in entry:
        return _unique(_host_addresses(hosts))
    listed = entry["addresses"]
    if not isinstance(listed, list):
        raise ValueError("addresses must be a list of IP addresses")
    parsed = [_ip(address) for address in listed]
    if None in parsed:
        raise ValueError("addresses must be IP addresses (names are never looked up)")
    return _unique(str(address) for address in parsed)


def _named(entry: dict, key: str, limit: int, default: str) -> str:
    if key not in entry:
        return default
    text = agents._text(entry[key], limit)
    if not text:
        raise ValueError(f"{key} must be some text, {limit} characters at most")
    return text


def _device(entry, taken: set[str]) -> Device:
    """A "tools" entry as a Device; ValueError says why one can't be used."""
    if not isinstance(entry, dict):
        raise ValueError("it isn't an object")
    device_id, agent = entry.get("id"), entry.get("agent")
    if not isinstance(device_id, str) or not agents.AGENT_ID.fullmatch(device_id):
        raise ValueError("id must be lowercase letters, digits and dashes, starting with a letter")
    if device_id in taken:
        raise ValueError(f"another tool already has the id {device_id!r}")
    if agent not in TOOL_AGENTS:
        raise ValueError(f"agent must be one of {', '.join(TOOL_AGENTS)}")
    hosts = entry.get("hosts")
    parsed = [agents._host(host) for host in hosts] if isinstance(hosts, list) else []
    if not parsed or None in parsed:
        raise ValueError("hosts must list at least one ssh host, none that could be read as an option")
    # The first word of the command ssh runs: never one that starts like an option.
    remote_python = agents._text(entry.get("remote_python"), PATH_CHARS) or DEFAULT_PYTHON
    if remote_python.startswith("-"):
        raise ValueError("remote_python can't start with -")
    if "command" not in entry:
        raise ValueError("command is missing")
    defaults = TOOL_DEFAULTS[agent]
    # The option a run's name follows ("--name"), or none.
    name_arg = entry.get("name_arg", defaults["name_arg"])
    if not isinstance(name_arg, str) or len(name_arg) > ARG_CHARS or not name_arg.isprintable() \
            or (name_arg and not name_arg.startswith("-")):
        raise ValueError('name_arg must be an option ("--name") or ""')
    remote = Remote(
        hosts=tuple(parsed),
        remote_python=remote_python,
        command=_path(entry["command"], "command"),
        args=_words(entry["args"], "args") if "args" in entry else defaults["args"],
        prompt_via=_choice(entry, "prompt_via", PROMPT_VIA, defaults["prompt_via"]),
        background=_choice(entry, "background", BACKGROUNDS, defaults["background"]),
        name_arg=name_arg,
        probe_args=_words(entry["probe_args"], "probe_args") if "probe_args" in entry else defaults["probe_args"],
        cwd=_path(entry["cwd"], "cwd") if "cwd" in entry else "",
        repos=_repos(entry["repos"]) if "repos" in entry else (),
    )
    return Device(
        id=device_id, agent=agent,
        label=_named(entry, "label", agents.LABEL_CHARS, TOOL_NAMES[agent]),
        place=_named(entry, "place", agents.PLACE_CHARS, ""),
        addresses=_addresses(entry, remote.hosts),
        remote=remote,
    )


def _send(value) -> dict:
    """A mirror's "send" settings (an object, or true for none); ValueError
    says why they can't be used."""
    if value is True:
        return {"cwd": "", "repos": (), "args": ()}
    return {
        "cwd": _path(value["cwd"], "send.cwd") if "cwd" in value else "",
        "repos": _repos(value["repos"]) if "repos" in value else (),
        "args": _words(value["args"], "send.args") if "args" in value else (),
    }


def _mirror_sends(path, data: dict) -> tuple[tuple[str, dict], ...]:
    """The "send" of each mirror that opts in, paired by id with the entry
    agents.py accepted (the first valid one with that id), so a mirror it
    skips is never a target."""
    entries = data.get("mirrors") if isinstance(data.get("mirrors"), list) else []
    sends, taken = [], {agents.local_agent().id}
    for entry in entries:
        mirror = agents._mirror(entry, taken)
        if mirror is None:
            continue
        taken.add(mirror.id)
        value = entry.get("send")
        if value is not True and not isinstance(value, dict):
            continue
        try:
            sends.append((mirror.id, _send(value)))
        except ValueError as error:
            logger.warning("%s: mirror %r can't be sent to: %s", path, mirror.id, error)
    return tuple(sends)


def _devices(path, data: dict) -> tuple[Device, ...]:
    entries = data.get("tools")
    if entries is None:
        return ()
    if not isinstance(entries, list):
        logger.warning("%s: tools isn't a list: no Claude Code or Codex to send to", path)
        return ()
    found, taken = [], set()
    for entry in entries:
        name = entry.get("id") if isinstance(entry, dict) else entry
        try:
            device = _device(entry, taken)
        except ValueError as error:
            logger.warning("%s: skipping tool %r: %s", path, name, error)
            continue
        if not device.addresses:
            logger.warning("%s: tool %r lists no address, so no device is known as it", path, device.id)
        taken.add(device.id)
        found.append(device)
    return tuple(found)


def _board_url(path, value) -> str:
    if value is None:
        return ""
    url = http_url(value) if isinstance(value, str) and value.strip().isprintable() else ""
    if not url or " " in url.strip() or "?" in url or "#" in url:
        logger.warning("%s: board_url isn't an http(s) address: the Board's own address is used", path)
        return ""
    return url.strip().rstrip("/")


def _read(path) -> _Config:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # agents.py says why it can't read the file.
        return _Config()
    if not isinstance(data, dict):
        return _Config()
    config = _Config(devices=_devices(path, data), sends=_mirror_sends(path, data),
                     board_url=_board_url(path, data.get("board_url")))
    hermes_ids = {agents.local_agent().id, *(mirror.id for mirror in agents.mirror_agents())}
    for agent in sorted(hermes_ids & {device.agent for device in config.devices}):
        logger.warning("%s: a Hermes agent has the id %r, so it takes that tool's place", path, agent)
    return config


def _config() -> _Config:
    """What agents.json says about sending, read again whenever it changes."""
    path = agents.AGENTS_FILE
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        key = (str(path), None, None)
    if _loaded["key"] != key:
        _loaded["config"], _loaded["key"] = _read(path), key
    return _loaded["config"]


# ---------- targets ----------

def devices() -> tuple[Device, ...]:
    return _config().devices


def device_for(peer: str, agent: str) -> Device | None:
    """The first *agent* device that lists *peer* among its addresses."""
    address = _ip(peer)
    if address is None:
        return None
    return next((device for device in devices()
                 if device.agent == agent and address in {_ip(listed) for listed in device.addresses}), None)


def refused_arg(args) -> str:
    """The first argument that asks an agent to skip its permission checks,
    "" when there is none (REFUSED_ARGS)."""
    flags = tuple(flag.lower() for flag in REFUSED_ARGS["flags"])
    prefixes = tuple(prefix.lower() for prefix in REFUSED_ARGS["flag_prefixes"])
    values = {value.lower() for value in REFUSED_ARGS["values"]}
    for arg in args:
        name, _, value = arg.partition("=")
        name = name.strip().lower()
        if name in flags or name.startswith(prefixes):
            return arg
        if name.startswith("--") and len(name) > 2 and any(flag.startswith(name) for flag in flags + prefixes):
            return arg
        if any(part.strip().strip("\"'").lower() in values for part in (arg, value)):
            return arg
    return ""


def _refused(label: str, remote: Remote) -> str:
    arg = refused_arg((*remote.args, remote.name_arg, *remote.probe_args))
    if not arg:
        return ""
    return f"{label} is set up to skip its permission checks ({arg[:60]}): take that out of agents.json to send to it."


def _local_target(local: Agent) -> SendTarget:
    return SendTarget(id=local.id, board_id=local.id, label=local.label, place=local.place,
                      kind="hermes-local", agent=local)


def _mirror_target(mirror: Agent, send: dict) -> SendTarget:
    remote = Remote(
        hosts=mirror.hosts, remote_python=mirror.remote_python, command=mirror.remote_hermes,
        args=send["args"], prompt_via="file", background="launcher",
        cwd=send["cwd"], repos=send["repos"], hermes_home=mirror.remote_home,
    )
    why_not = ""
    if not mirror.remote_hermes:
        why_not = f"No Hermes path is set for {mirror.place}: add remote_hermes to agents.json."
    elif not mirror.remote_hermes.startswith(("/", "~/")):
        why_not = f"The Hermes path for {mirror.place} must start with / or ~/: fix remote_hermes in agents.json."
    elif not mirror.hosts:
        why_not = f"No ssh host is set for {mirror.place}: add hosts to agents.json."
    else:
        why_not = _refused(mirror.label, remote)
    return SendTarget(id=mirror.id, board_id=mirror.id, label=mirror.label, place=mirror.place,
                      kind="hermes-ssh", available=not why_not, why_not=why_not, agent=mirror, remote=remote)


def _tool_target(agent: str, peer: str) -> SendTarget:
    device = device_for(peer, agent)
    name = TOOL_NAMES[agent]
    if device is None:
        this = f"This device ({peer})" if peer else "This device"
        return SendTarget(id=agent, board_id=agent, label=name, place="", kind="tool-ssh", available=False,
                          why_not=f"{name} runs on the computer you send from. {this} isn't set up for it.")
    why_not = _refused(device.label, device.remote)
    return SendTarget(id=agent, board_id=agent, label=device.label, place=device.place, kind="tool-ssh",
                      available=not why_not, why_not=why_not, device=device, remote=device.remote)


def targets(peer: str) -> tuple[SendTarget, ...]:
    """Everyone a card can be sent to from *peer*: the local agent first, then
    the mirrors that opt in (in the file's order), then Claude Code and
    Codex, each once, as the sending device has it set up. A Hermes agent
    with a tool's id takes its place, as on the Board."""
    local, mirrors, config = agents.local_agent(), agents.mirror_agents(), _config()
    sends = dict(config.sends)
    found = [_local_target(local)]
    found += [_mirror_target(mirror, sends[mirror.id]) for mirror in mirrors if mirror.id in sends]
    hermes_ids = {local.id, *(mirror.id for mirror in mirrors)}
    listed = {device.agent for device in config.devices}
    found += [_tool_target(agent, peer) for agent in TOOL_AGENTS if agent in listed and agent not in hermes_ids]
    return tuple(found)


def get_target(target_id: str, peer: str) -> SendTarget:
    for target in targets(peer):
        if target.id == target_id:
            return target
    name = target_id[:40] if isinstance(target_id, str) else ""
    raise UnknownTarget(f"There is no agent {name!r} to send to.")


def fingerprint(target: SendTarget) -> str:
    """What *target* resolves to, in 16 hex digits: who it is (its id, kind
    and Board id, its Hermes agent's or its device's id) and every setting
    of where and how it is started (its Remote). agents.json is read again
    whenever it changes, and the same id can then mean another machine (a
    mirror given a tool's id takes its place, hosts change, "tools" entries
    are reordered): the Send form carries one of these for each choice it
    offered, and a send whose choice resolves to another is refused
    (card_send._prepared). Not a secret: a forged one can only equal what
    the file says now. Its label, place and availability are left out: they
    change nothing about where the card goes, and availability is checked
    again at the send."""
    who = [target.id, target.kind, target.board_id, target.agent.id if target.agent else "",
           [target.device.id, target.device.agent] if target.device else None,
           asdict(target.remote) if target.remote else None]
    return hashlib.sha256(json.dumps(who, sort_keys=True).encode()).hexdigest()[:16]


def default_target_id(card: dict, peer: str) -> str:
    """The agent the card is for, when it can be sent to from *peer*; the
    local agent otherwise (a card for anyone, for you, or for an id nothing
    lists)."""
    wanted = card.get("for_agent") if isinstance(card, dict) else None
    listed = targets(peer)
    if any(target.id == wanted and target.available for target in listed):
        return wanted
    return listed[0].id


def board_url() -> str:
    """The Board's address for agents on other machines (agents.json
    "board_url"), "" when none is set."""
    return _config().board_url
