"""The local keys that a profile's transport gives its records (#854, #577)."""

import hashlib
from dataclasses import dataclass, replace

_PERSONAL = "personal Server in "


@dataclass(frozen=True)
class ServerAddress:
    """The address that credentials belong to."""

    key: str  # The records' key, the same as in earlier Clients.
    label: str
    server: str  # What the Client's settings say about which Server this is.
    spellings: tuple[str, ...] = ()  # Other keys that these settings can have had.


@dataclass(frozen=True)
class WorkspaceScope:
    """The keys a Workspace had before its connection was changed (#577)."""

    address: str  # The one address, by its own key, that uses the keys below.
    state: str
    rooms: str
    server: str
    spellings: tuple[str, ...] = ()


def transport_address(config) -> ServerAddress:
    """What the transport in use says by itself, whatever the profile has frozen."""
    url, server_socket = config.server_url, getattr(config, "server_socket", None)
    ssh = getattr(config, "managed_ssh", None)
    if (directory := getattr(config, "personal_server", None)) is not None:
        key = hashlib.sha256(f"personal\0{directory}".encode()).hexdigest()
        return ServerAddress(key, _PERSONAL + str(directory), key)
    if server_socket is None:
        return ServerAddress(url, url, url)
    if ssh is None:
        key = hashlib.sha256(f"{url}\0{server_socket}".encode()).hexdigest()
        return ServerAddress(key, f"{url} via {server_socket}", key)

    def spelled(identity_file, port, private):
        settings = replace(ssh, ssh_port=port, identity_file=identity_file)
        return replace(config, secure_private=private, managed_ssh=settings).remember_scope

    # The key depends on the identity file, on port 22 written out and on secure_private,
    # and none of them says which Server this is.
    default = ssh.ssh_port in (None, 22)
    ports = (None, 22) if default else (ssh.ssh_port,)
    label = f"SSH {ssh.host.rpartition('@')[2]}" + ("" if default else f":{ssh.ssh_port}")
    return ServerAddress(
        config.remember_scope,
        f"{label}, Server port {ssh.remote_port}, via {server_socket}",
        spelled(None, ports[0], True),
        tuple(
            key for identity_file in dict.fromkeys((ssh.identity_file, None))
            for port in ports for private in (True, False)
            if (key := spelled(identity_file, port, private)) != config.remember_scope
        ),
    )


def names_personal(label: str | None) -> bool:
    """Whether an address with this label is a personal Server's (#574)."""
    return label is not None and label.startswith(_PERSONAL)


def frozen_scope(config) -> WorkspaceScope | None:
    """The frozen keys, if they cover the address in use. An edited address has its own."""
    scope = getattr(config, "workspace_scope", None)
    if scope is not None and scope.address == transport_address(config).key:
        return scope
    return None


def server_address(config) -> ServerAddress:
    own, scope = transport_address(config), frozen_scope(config)
    if scope is None:
        return own
    previous = getattr(config, "previous", None)
    label = own.label
    if previous is not None:
        label += f" (moved from {transport_address(previous).label})"
    return ServerAddress(scope.state, label, scope.server, scope.spellings)


def rooms_profile(config) -> str:
    """The key of this profile's rows in the room store."""
    scope = frozen_scope(config)
    if scope is not None:
        return scope.rooms
    if getattr(config, "personal_server", None) is not None:
        return transport_address(config).key  # Never that of a forwarded socket at the same path.
    if getattr(config, "managed_ssh", None) is not None:
        return config.remember_scope
    socket = getattr(config, "server_socket", None) or ""
    return hashlib.sha256(f"{config.server_url}\0{socket}".encode()).hexdigest()


def frozen_at(config, address: str) -> WorkspaceScope:
    """The keys in use now, for a profile that will be at ``address``."""
    current = server_address(config)
    return WorkspaceScope(
        address, current.key, rooms_profile(config), current.server, current.spellings
    )
